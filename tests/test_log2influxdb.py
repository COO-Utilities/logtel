"""Unit tests for log2influxdb.

The InfluxDB client is replaced with a fake that records every point written,
and the hardware controller is a fake module injected into ``sys.modules``.
``time.sleep`` is patched so that the otherwise endless logging loop is stopped
with a ``KeyboardInterrupt`` after a chosen number of cycles.
"""
import json
import logging
import sys
import types

import pytest
from urllib3.exceptions import ReadTimeoutError

import log2influxdb

FAKE_MODULE = "fake_controller_module"


class FakeWriteApi:
    """Records every write call."""

    def __init__(self, writes):
        self.writes = writes

    def write(self, bucket, org, record):
        self.writes.append({"bucket": bucket, "org": org,
                            "line": record.to_line_protocol()})


class FakeInfluxDBClient:
    """Stand-in for influxdb_client.InfluxDBClient."""

    instances = []
    writes = []
    init_error = None

    def __init__(self, url, token, org):
        if FakeInfluxDBClient.init_error is not None:
            err = FakeInfluxDBClient.init_error
            FakeInfluxDBClient.init_error = None  # fail only once
            raise err
        self.url, self.token, self.org = url, token, org
        self.closed = False
        FakeInfluxDBClient.instances.append(self)

    def write_api(self, write_options=None):  # pylint: disable=unused-argument
        return FakeWriteApi(FakeInfluxDBClient.writes)

    def close(self):
        self.closed = True


class Device:
    """Shared, per-test behaviour for every FakeController instance."""

    def __init__(self):
        self.values = {}          # item -> value, or list of values (one per call)
        self.connect_results = []  # successive is_connected() results after reconnect
        self.instances = []


def make_controller_class(device, with_initialize=True):
    """Build a controller class bound to a Device description."""

    class FakeController:  # pylint: disable=too-few-public-methods
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.connect_calls = []
            self.disconnect_calls = 0
            self.initialize_calls = 0
            self.connected = False
            device.instances.append(self)

        def connect(self, host, port, **kwargs):
            self.connect_calls.append((host, port, kwargs))
            if device.connect_results:
                self.connected = device.connect_results.pop(0)
            else:
                self.connected = True

        def disconnect(self):
            self.disconnect_calls += 1
            self.connected = False

        def is_connected(self):
            return self.connected

        def get_atomic_value(self, item):
            value = device.values[item]
            if isinstance(value, Exception):
                raise value
            if callable(value):
                return value()
            return value

    if with_initialize:
        def initialize(self):
            self.initialize_calls += 1
        FakeController.initialize = initialize

    return FakeController


@pytest.fixture(autouse=True)
def fake_influx(monkeypatch):
    FakeInfluxDBClient.instances = []
    FakeInfluxDBClient.writes = []
    FakeInfluxDBClient.init_error = None
    monkeypatch.setattr(log2influxdb, "InfluxDBClient", FakeInfluxDBClient)
    return FakeInfluxDBClient


@pytest.fixture(autouse=True)
def clean_loggers():
    """main() adds handlers to a named logger on every call; remove them."""
    def snapshot():
        names = list(logging.root.manager.loggerDict) + [""]
        return {name: list(logging.getLogger(name).handlers) for name in names}

    before = snapshot()
    yield
    for name, handlers in snapshot().items():
        logger = logging.getLogger(name)
        for handler in handlers:
            if handler not in before.get(name, []):
                logger.removeHandler(handler)
                handler.close()


@pytest.fixture
def device(monkeypatch):
    """Install a fake controller module and return its Device description."""
    dev = Device()
    module = types.ModuleType(FAKE_MODULE)
    module.FakeController = make_controller_class(dev)
    module.NoInitController = make_controller_class(dev, with_initialize=False)
    monkeypatch.setitem(sys.modules, FAKE_MODULE, module)
    return dev


def base_config(**overrides):
    cfg = {
        "db_url": "localhost:8086",
        "db_token": "token",
        "db_org": "org",
        "db_bucket": "bucket",
        "db_channel": "chan",
        "log_items": {
            "2A": {"field": "temperature", "value_type": "float", "units": "degC"},
        },
        "controller_module": FAKE_MODULE,
        "controller_class": "FakeController",
        "controller_kwargs": "",
        "device": "dev",
        "device_host": "host",
        "device_port": 23,
        "interval_secs": 30,
        "verbose": 0,
        "logfile": None,
    }
    cfg.update(overrides)
    return cfg


@pytest.fixture
def run_main(tmp_path, monkeypatch):
    """Run main() with a config for a given number of logging cycles."""

    def _run(cfg, cycles=1):
        path = tmp_path / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        sleeps = []

        def fake_sleep(secs):
            sleeps.append(secs)
            if secs == cfg["interval_secs"] and \
                    sleeps.count(cfg["interval_secs"]) >= cycles:
                raise KeyboardInterrupt

        monkeypatch.setattr(log2influxdb.time, "sleep", fake_sleep)
        log2influxdb.main(str(path))
        return sleeps

    monkeypatch.chdir(tmp_path)
    return _run


# --------------------------------------------------------------------------
# Writing points
# --------------------------------------------------------------------------

def test_single_value_is_written(device, run_main, fake_influx):
    device.values = {"2A": 21.5}
    run_main(base_config())

    assert fake_influx.writes == [{
        "bucket": "bucket", "org": "org",
        "line": "dev,channel=chan,units=degC temperature=21.5",
    }]
    client = fake_influx.instances[0]
    assert (client.url, client.token, client.org) == ("localhost:8086", "token", "org")
    assert client.closed


def test_multiple_items_are_written(device, run_main, fake_influx):
    device.values = {"2A": 21.5, "Out 1": 0.25}
    cfg = base_config(log_items={
        "2A": {"field": "temperature", "value_type": "float", "units": "degC"},
        "Out 1": {"field": "output", "value_type": "float", "units": "Amps"},
    })
    run_main(cfg)

    lines = [w["line"] for w in fake_influx.writes]
    assert lines == [
        "dev,channel=chan,units=degC temperature=21.5",
        "dev,channel=chan,units=Amps output=0.25",
    ]


def test_list_value_without_locations(device, run_main, fake_influx):
    device.values = {"2A": [1.0, 2.5]}
    run_main(base_config())

    lines = [w["line"] for w in fake_influx.writes]
    assert lines == [
        "dev,channel=chan,units=degC temperature1=1",
        "dev,channel=chan,units=degC temperature2=2.5",
    ]


def test_list_value_with_locations(device, run_main, fake_influx):
    device.values = {"2A": [1.5, 2.5, 3.5]}
    cfg = base_config(log_locations={"1": "top", "2": "bottom"})
    run_main(cfg)

    lines = [w["line"] for w in fake_influx.writes]
    assert lines == [
        "dev,channel=chan,location=top,units=degC temperature1=1.5",
        "dev,channel=chan,location=bottom,units=degC temperature2=2.5",
        "dev,channel=chan,location=Unknown,units=degC temperature3=3.5",
    ]


def test_int_value_type(device, run_main, fake_influx):
    device.values = {"2A": 7}
    cfg = base_config(log_items={
        "2A": {"field": "count", "value_type": "int", "units": "n"}})
    run_main(cfg)

    assert [w["line"] for w in fake_influx.writes] == ["dev,channel=chan,units=n count=7i"]


def test_each_cycle_writes_again(device, run_main, fake_influx):
    readings = iter([1.0, 2.0, 3.0])
    device.values = {"2A": lambda: next(readings)}
    sleeps = run_main(base_config(), cycles=3)

    assert [w["line"] for w in fake_influx.writes] == [
        "dev,channel=chan,units=degC temperature=1",
        "dev,channel=chan,units=degC temperature=2",
        "dev,channel=chan,units=degC temperature=3",
    ]
    assert sleeps == [30, 30, 30]
    assert len(fake_influx.instances) == 3
    assert all(c.closed for c in fake_influx.instances)


# --------------------------------------------------------------------------
# Type checking
# --------------------------------------------------------------------------

def test_single_value_wrong_type_is_not_written(device, run_main, fake_influx, caplog):
    device.values = {"2A": "not a float"}
    run_main(base_config())

    assert not fake_influx.writes
    assert "Type error, expected <class 'float'>, got <class 'str'>" in caplog.text
    # wrong type (but not None) does not trigger a reconnect
    assert len(device.instances) == 1


def test_list_value_wrong_type_is_not_written(device, run_main, fake_influx, caplog):
    device.values = {"2A": [1.0, "bad"]}
    run_main(base_config())

    assert not fake_influx.writes
    assert "Type error, expected <class 'float'>, got <class 'float'>" in caplog.text


def test_none_value_triggers_reconnect(device, run_main, fake_influx, caplog):
    device.values = {"2A": None}
    sleeps = run_main(base_config(), cycles=2)

    assert not fake_influx.writes
    assert "NoneType received, will reconnect" in caplog.text
    assert sleeps == [30, 2.0, 30]
    first, second = device.instances[0], device.instances[1]
    assert first.disconnect_calls == 1
    assert second.connect_calls == [("host", 23, {})]
    assert second.initialize_calls == 1
    assert "Reconnected" in caplog.text


# --------------------------------------------------------------------------
# Controller setup
# --------------------------------------------------------------------------

def test_controller_initialized_and_connected(device, run_main):
    device.values = {"2A": 1.0}
    run_main(base_config())

    ctrl = device.instances[0]
    assert ctrl.kwargs == {}
    assert ctrl.connect_calls == [("host", 23, {})]
    assert ctrl.initialize_calls == 1
    # disconnected on shutdown (KeyboardInterrupt)
    assert ctrl.disconnect_calls == 1


def test_controller_without_initialize(device, run_main, fake_influx):
    device.values = {"2A": 1.0}
    run_main(base_config(controller_class="NoInitController"))

    assert not hasattr(device.instances[0], "initialize_calls") or \
        device.instances[0].initialize_calls == 0
    assert len(fake_influx.writes) == 1


def test_controller_kwargs_are_passed(device, run_main):
    device.values = {"2A": 1.0}
    run_main(base_config(controller_kwargs={"timeout": 5, "debug": True}))

    assert device.instances[0].kwargs == {"timeout": 5, "debug": True}


def test_username_and_password_are_passed(device, run_main):
    device.values = {"2A": 1.0}
    run_main(base_config(username="user", password="pw"))

    assert device.instances[0].connect_calls == [
        ("host", 23, {"username": "user", "password": "pw"})]


@pytest.mark.parametrize("override", [{"device_host": ""}, {"device_port": None}])
def test_missing_connection_info_exits(device, run_main, override):
    with pytest.raises(SystemExit) as exc:
        run_main(base_config(**override))
    assert exc.value.code == 1
    assert device.instances[0].connect_calls == []


# --------------------------------------------------------------------------
# Disconnect / reconnect behaviour
# --------------------------------------------------------------------------

def test_disconnect_option_reconnects_each_cycle(device, run_main, fake_influx):
    device.values = {"2A": 1.0}
    run_main(base_config(disconnect=1), cycles=2)

    assert len(fake_influx.writes) == 2
    # original controller plus one re-instantiation after cycle 1
    # (cycle 2 is interrupted during its sleep, before re-instantiating)
    assert len(device.instances) == 2
    first, second = device.instances
    # disconnect() in loop plus disconnect() before re-instantiation
    assert first.disconnect_calls == 2
    # disconnect() in loop plus disconnect() on shutdown
    assert second.disconnect_calls == 2


def test_disconnect_option_off(device, run_main):
    device.values = {"2A": 1.0}
    run_main(base_config(disconnect=0), cycles=2)

    assert len(device.instances) == 1


def test_reconnect_with_credentials(device, run_main, caplog):
    device.values = {"2A": None}
    run_main(base_config(username="user", password="pw"), cycles=2)

    assert device.instances[1].connect_calls == [
        ("host", 23, {"username": "user", "password": "pw"})]
    assert "with username and password" in caplog.text


def test_failed_reconnect_keeps_retrying(device, run_main, caplog):
    device.values = {"2A": None}
    # initial connect ok, then reconnects fail
    device.connect_results = [True, False, False]
    sleeps = run_main(base_config(), cycles=3)

    assert "Failed to connect to device" in caplog.text
    assert "Reconnected" not in caplog.text
    assert sleeps == [30, 2.0, 30, 2.0, 30]
    assert len(device.instances) == 3
    assert device.instances[1].initialize_calls == 0


def test_read_timeout_triggers_reconnect(device, run_main, fake_influx, caplog):
    device.values = {"2A": 1.0}
    fake_influx.init_error = ReadTimeoutError(None, None, "timed out")
    run_main(base_config(), cycles=2)

    assert "ReadTimeoutError" in caplog.text
    assert len(device.instances) == 2
    # second cycle succeeds
    assert len(fake_influx.writes) == 1


def test_unexpected_error_triggers_reconnect(device, run_main, fake_influx, caplog):
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return 5.0

    device.values = {"2A": flaky}
    run_main(base_config(), cycles=2)

    assert "Unexpected error: boom, will retry." in caplog.text
    assert len(device.instances) == 2
    assert [w["line"] for w in fake_influx.writes] == [
        "dev,channel=chan,units=degC temperature=5"]


def test_shutdown_closes_open_db_client(device, run_main, fake_influx, monkeypatch):
    """A KeyboardInterrupt mid-cycle closes the InfluxDB client."""
    def interrupt():
        raise KeyboardInterrupt

    device.values = {"2A": interrupt}
    monkeypatch.setattr(log2influxdb.time, "sleep", lambda s: None)
    run_main(base_config())

    assert fake_influx.instances[0].closed
    assert device.instances[0].disconnect_calls == 1


# --------------------------------------------------------------------------
# Logging configuration
# --------------------------------------------------------------------------

@pytest.mark.parametrize("verbose, level", [(1, logging.DEBUG), (0, logging.INFO)])
def test_verbose_sets_log_level(device, run_main, verbose, level):
    device.values = {"2A": 1.0}
    run_main(base_config(verbose=verbose))

    assert logging.getLogger("log2influxdb").level == level


@pytest.mark.parametrize("logfile, expected", [("telem", "telem.log"),
                                               ("telem.log", "telem.log")])
def test_logfile_is_written(device, run_main, tmp_path, logfile, expected):
    device.values = {"2A": 1.0}
    run_main(base_config(logfile=logfile))

    for handler in logging.getLogger(logfile).handlers:
        handler.flush()
    log_path = tmp_path / expected
    assert log_path.exists()
    assert "Connecting to " + FAKE_MODULE in log_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("logfile", [None, ""])
def test_no_logfile_means_console_only(device, run_main, tmp_path, logfile):
    """None or "" disables file logging and uses the module's own logger."""
    device.values = {"2A": 1.0}
    run_main(base_config(logfile=logfile))

    assert list(tmp_path.glob("*.log")) == []
    # pytest installs its own FileHandler subclass on the root logger, so
    # look for the exact class that main() would add
    for name in ("", "log2influxdb"):
        assert not any(type(h) is logging.FileHandler  # pylint: disable=unidiomatic-typecheck
                       for h in logging.getLogger(name).handlers)
    assert logging.getLogger("log2influxdb").handlers


# --------------------------------------------------------------------------
# Command line entry point
# --------------------------------------------------------------------------

def test_main_cli_without_args_prints_usage(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["log2influxdb"])
    with pytest.raises(SystemExit) as exc:
        log2influxdb.main_cli()
    assert exc.value.code == 0
    assert "Usage: log2influxdb" in capsys.readouterr().out


def test_main_cli_passes_config_file(monkeypatch):
    called = []
    monkeypatch.setattr(sys, "argv", ["log2influxdb", "my_config.json"])
    monkeypatch.setattr(log2influxdb, "main", called.append)
    log2influxdb.main_cli()
    assert called == ["my_config.json"]
