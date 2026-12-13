"""Daemon MQTT wiring: publish-only snapshots after each collect pass.

Hermetic by construction: ``_client``/``Collector`` are fakes, the database is
a real SQLite file under ``tmp_path`` seeded through the storage API (so the
state-extraction mapping is exercised against the real schema), and the paho
adapter + publisher are recording fakes patched where ``cli`` looks them up.
No network, no broker, no paho install required.
"""

import pytest

from xpengmate import cli
from xpengmate.collectors import CollectorReport
from xpengmate.models import Vehicle, VehicleState
from xpengmate.storage import Database

ALIAS = "car-a"
VIN = "SYNTH-VIN-0001"
password_ENV = "XPENGMATE_TEST_MQTT_password"
password_SENTINEL = "mqtt-secret-sentinel"
SEEDED_STATE = VehicleState(
    total_mileage=12345.0,
    available_distance=310.0,
    battery_soc=81.5,
    fast_charge_port_status=1,
    driver_door_lock_st=1,
)
EXPECTED_PUBLISH_STATE = {
    "soc": 81.5,
    "mileage": 12345.0,
    "range_km": 310.0,
    "locked": True,
    "charging": True,
    # Tire keys ride along since STATE_KEYS widened; the seeded state
    # carries no reading, so all four are None (publisher drops Nones).
    "tire_fl": None,
    "tire_fr": None,
    "tire_rl": None,
    "tire_rr": None,
}


def _seeded_db(path, *, with_state=True):
    db = Database(str(path))
    try:
        db.upsert_vehicle(Vehicle(vin=VIN))
        if with_state:
            db.add_state(VIN, SEEDED_STATE, observed_at=1_700_000_000.0)
    finally:
        db.close()


class _FakeDatabase:
    """``cli.Database`` patched to a real Database on the same path.

    Delegation keeps the extraction helper honest (real schema, real rows)
    while still going through the name ``cmd_daemon`` looks up.
    """

    def __init__(self, path, *args, **kwargs):
        self._real = Database(path, *args, **kwargs)

    @property
    def _conn(self):
        return self._real._conn

    def vehicles(self):
        return self._real.vehicles()

    def vin(self, vin):
        return self._real.vin(vin)

    def latest_state(self, vin):
        return self._real.latest_state(vin)

    def aggregate(self, sql, params=()):
        return self._real.aggregate(sql, params)

    def prune(self, days, dry_run=False):
        return self._real.prune(days, dry_run=dry_run)

    def close(self):
        self._real.close()


class _FakeCollector:
    runs = 0

    def __init__(self, client, db, **kwargs):
        self.db = db

    def run_once(self, energy_days=0):
        _FakeCollector.runs += 1
        return CollectorReport(states=1)


class _FakeAdapter:
    instances = []
    fail_first_connect = False

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.connect_calls = 0
        self.close_calls = 0
        self._connected = False
        _FakeAdapter.instances.append(self)

    @property
    def connected(self):
        return self._connected

    def connect(self):
        self.connect_calls += 1
        if _FakeAdapter.fail_first_connect and self.connect_calls == 1:
            raise RuntimeError("broker unreachable")
        self._connected = True

    def close(self):
        self.close_calls += 1
        self._connected = False


class _FakePublisher:
    instances = []
    fail_first_sync = False
    fail_close = False

    def __init__(self, client, alias, vehicle_name=None, **kwargs):
        self.client = client
        self.alias = alias
        self.vehicle_name = vehicle_name
        self.kwargs = kwargs
        self.sync_calls = []
        self.close_calls = 0
        _FakePublisher.instances.append(self)

    def sync(self, state):
        self.sync_calls.append(dict(state))
        if _FakePublisher.fail_first_sync and len(self.sync_calls) == 1:
            raise RuntimeError("broker down")
        return 3

    def close(self, **kwargs):
        self.close_calls += 1
        if _FakePublisher.fail_close:
            raise RuntimeError("close boom")


@pytest.fixture
def daemon_fakes(monkeypatch, tmp_path):
    _FakeCollector.runs = 0
    _FakeAdapter.instances = []
    _FakePublisher.instances = []
    _FakeAdapter.fail_first_connect = False
    _FakePublisher.fail_first_sync = False
    _FakePublisher.fail_close = False

    monkeypatch.setattr(cli, "_client", lambda args: object())
    monkeypatch.setattr(cli, "Collector", _FakeCollector)
    monkeypatch.setattr(cli, "Database", _FakeDatabase)
    monkeypatch.setattr(cli, "PahoMqttClientAdapter", _FakeAdapter)
    monkeypatch.setattr(cli, "StatePublisher", _FakePublisher)
    monkeypatch.setattr(cli.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setenv(password_ENV, password_SENTINEL)
    return tmp_path / "daemon.db"


def _daemon_args(db_path, *extra):
    return cli.build_parser().parse_args([
        "--db", str(db_path), "daemon",
        "--iterations", "2", "--interval", "0",
        "--mqtt-broker", "broker.local", "--mqtt-port", "1884",
        "--mqtt-alias", ALIAS, "--mqtt-username", "alice",
        "--mqtt-password-env", password_ENV,
        "--mqtt-min-interval", "5",
        *extra,
    ])


def test_broker_without_alias_is_usage_error():
    with pytest.raises(SystemExit) as excinfo:
        cli.build_parser().parse_args(
            ["daemon", "--mqtt-broker", "broker.local"])
    assert excinfo.value.code == 2


def test_mqtt_arg_defaults():
    args = cli.build_parser().parse_args(["daemon"])
    assert args.mqtt_broker is None
    assert args.mqtt_port == 1883
    assert args.mqtt_alias is None
    assert args.mqtt_username is None
    assert args.mqtt_password_env is None
    assert args.mqtt_min_interval == 0


def test_daemon_publishes_latest_state_each_pass(daemon_fakes, capsys):
    db_path = daemon_fakes
    _seeded_db(db_path)

    assert cli.cmd_daemon(_daemon_args(db_path)) == 0

    assert _FakeCollector.runs == 2
    (adapter,) = _FakeAdapter.instances
    assert adapter.args[:2] == ("broker.local", 1884)
    assert adapter.kwargs.get("alias") == ALIAS
    assert adapter.kwargs.get("username") == "alice"
    assert adapter.kwargs.get("password") == password_SENTINEL
    assert adapter.connect_calls == 1
    assert adapter.close_calls == 1

    (publisher,) = _FakePublisher.instances
    assert publisher.client is adapter
    assert publisher.alias == ALIAS
    assert publisher.kwargs.get("min_interval") == 5
    assert publisher.sync_calls == [EXPECTED_PUBLISH_STATE] * 2
    assert publisher.close_calls == 1

    captured = capsys.readouterr()
    assert password_SENTINEL not in captured.out + captured.err


def test_daemon_broker_failure_in_pass_keeps_looping(daemon_fakes, capsys):
    db_path = daemon_fakes
    _seeded_db(db_path)
    _FakePublisher.fail_first_sync = True

    assert cli.cmd_daemon(_daemon_args(db_path)) == 0

    # The failed first publish must not abort the daemon: pass 2 still ran,
    # sync was retried, and shutdown still closed both objects.
    assert _FakeCollector.runs == 2
    (publisher,) = _FakePublisher.instances
    assert len(publisher.sync_calls) == 2
    (adapter,) = _FakeAdapter.instances
    assert publisher.close_calls == 1
    assert adapter.close_calls == 1
    assert "broker down" in capsys.readouterr().err


def test_daemon_without_state_row_publishes_nothing(daemon_fakes):
    db_path = daemon_fakes
    _seeded_db(db_path, with_state=False)

    assert cli.cmd_daemon(_daemon_args(db_path)) == 0

    assert _FakeCollector.runs == 2
    (adapter,) = _FakeAdapter.instances
    assert adapter.connect_calls == 1
    assert adapter.close_calls == 1
    assert _FakePublisher.instances == []


def test_daemon_publisher_close_failure_still_closes_adapter(daemon_fakes):
    db_path = daemon_fakes
    _seeded_db(db_path)
    _FakePublisher.fail_close = True

    assert cli.cmd_daemon(_daemon_args(db_path)) == 0

    (adapter,) = _FakeAdapter.instances
    assert adapter.close_calls == 1


def test_daemon_without_broker_touches_no_mqtt(daemon_fakes):
    db_path = daemon_fakes
    _seeded_db(db_path)
    args = cli.build_parser().parse_args([
        "--db", str(db_path), "daemon", "--iterations", "2", "--interval", "0"])

    assert cli.cmd_daemon(args) == 0

    assert _FakeCollector.runs == 2
    assert _FakeAdapter.instances == []
    assert _FakePublisher.instances == []


def test_daemon_initial_connect_failure_retries_next_pass(daemon_fakes, capsys):
    db_path = daemon_fakes
    _seeded_db(db_path)
    _FakeAdapter.fail_first_connect = True

    assert cli.cmd_daemon(_daemon_args(db_path)) == 0

    assert _FakeCollector.runs == 2
    (adapter,) = _FakeAdapter.instances
    assert adapter.connect_calls == 2
    assert adapter.close_calls == 1
    (publisher,) = _FakePublisher.instances
    assert publisher.sync_calls == [EXPECTED_PUBLISH_STATE] * 2
    assert "broker unreachable" in capsys.readouterr().err


# --- sampler / geofence wiring (opt-in, defaults off) -----------------------

def _plain_daemon_args(db_path, *extra):
    return cli.build_parser().parse_args([
        "--db", str(db_path), "daemon",
        "--iterations", "2", "--interval", "0",
        *extra,
    ])


def test_sampler_and_geofence_defaults_off():
    args = cli.build_parser().parse_args(["daemon"])
    assert args.sampler_interval == 0
    assert args.geofence_file is None


def test_sampler_interval_validation():
    for bad in ("-1", "5", "5000"):
        with pytest.raises(SystemExit) as excinfo:
            cli.build_parser().parse_args(
                ["daemon", "--sampler-interval", bad])
        assert excinfo.value.code == 2
    args = cli.build_parser().parse_args(
        ["daemon", "--sampler-interval", "60"])
    assert args.sampler_interval == 60


def test_daemon_sampler_replaces_sleep(daemon_fakes, monkeypatch, capsys):
    db_path = daemon_fakes
    _seeded_db(db_path)  # charging=1 -> charging mode (base * 0.25)
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleeps.append(s))

    args = _plain_daemon_args(db_path, "--sampler-interval", "60")
    assert cli.cmd_daemon(args) == 0

    assert _FakeCollector.runs == 2
    # One inter-pass sleep: charging cadence is 60 * 0.25 = 15 s, jittered
    # +-10%, plus the one-off VIN phase offset (< base). The policy clamps
    # to [10, 3600]; crucially the sleep is the policy's, not --interval 0.
    assert len(sleeps) == 1
    assert 10 <= sleeps[0] <= 3600
    assert sleeps[0] != 0
    assert "sampler: mode=charging" in capsys.readouterr().out


def test_daemon_without_sampler_keeps_interval_sleep(daemon_fakes,
                                                     monkeypatch, capsys):
    db_path = daemon_fakes
    _seeded_db(db_path)
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleeps.append(s))

    assert cli.cmd_daemon(_plain_daemon_args(db_path)) == 0
    assert sleeps == [0.0]
    assert "sampler:" not in capsys.readouterr().out


def test_geofence_events_helper_transitions():
    from xpengmate.geofence import Fence, FenceSet

    fences = FenceSet([Fence(id="home", name="Home", lat=31.0, lon=121.0,
                             radius_m=200.0)])
    inside = {"lat": 31.0, "lon": 121.0, "observed_at": 1000.0}
    far = {"lat": 32.0, "lon": 121.0, "observed_at": 1060.0}

    (event,) = cli._geofence_events(fences, inside)
    assert (event.fence_id, event.kind) == ("home", "enter")
    assert cli._geofence_events(fences, inside) == ()
    (event,) = cli._geofence_events(fences, far)
    assert event.kind == "exit"


def test_geofence_events_helper_inert_without_position():
    from xpengmate.geofence import Fence, FenceSet

    fences = FenceSet([Fence(id="home", name="Home", lat=31.0, lon=121.0,
                             radius_m=200.0)])
    # No lat/lon keys (today's vehicle_states shape) and no set at all.
    assert cli._geofence_events(fences, {"vin": VIN, "charging": 1}) == ()
    assert cli._geofence_events(fences, None) == ()
    assert cli._geofence_events(None, {"lat": 31.0, "lon": 121.0}) == ()
    # Out-of-range coordinates are skipped, never fatal.
    assert cli._geofence_events(
        fences, {"lat": 999.0, "lon": 121.0, "observed_at": 1.0}) == ()


def test_daemon_geofence_file_inert_without_position(daemon_fakes, tmp_path,
                                                     capsys):
    from xpengmate.geofence import Fence, FenceSet

    db_path = daemon_fakes
    _seeded_db(db_path)
    fence_path = tmp_path / "fences.json"
    FenceSet([Fence(id="home", name="Home", lat=31.0, lon=121.0,
                    radius_m=200.0)]).save(fence_path)

    args = _plain_daemon_args(db_path, "--geofence-file", str(fence_path))
    assert cli.cmd_daemon(args) == 0
    assert _FakeCollector.runs == 2
    # vehicle_states stores no position yet: loaded, evaluated, no events.
    assert "geofence:" not in capsys.readouterr().out


def test_daemon_bad_geofence_file_is_fatal(daemon_fakes, tmp_path, capsys):
    db_path = daemon_fakes
    _seeded_db(db_path)
    bad = tmp_path / "fences.json"
    bad.write_text("not json", encoding="utf-8")

    args = _plain_daemon_args(db_path, "--geofence-file", str(bad))
    assert cli.cmd_daemon(args) == 2
    assert _FakeCollector.runs == 0
    assert "geofence file failed to load" in capsys.readouterr().err
