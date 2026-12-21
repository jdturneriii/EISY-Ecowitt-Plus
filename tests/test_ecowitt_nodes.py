import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ecowitt_nodes as en  # noqa: E402


class FakeNode:
    def __init__(self, cls=None):
        self.id = cls.id if cls else None
        self.drivers = cls.drivers if cls else []
        self.set = {}

    def setDriver(self, driver, value, report=True, force=False, uom=None, text=None):
        self.set[driver] = (value, uom)

class FakeNotices(dict):
    def delete(self, key):
        self.pop(key, None)

class FakePoly:
    def __init__(self):
        self.Notices = FakeNotices()
        self.nodes = {}
        self.messages = []

    def getValidAddress(self, address):
        return address

    def getValidName(self, name):
        return name

    def addNode(self, node):
        self.nodes[node.address] = node

    def db_getNodeDrivers(self, address):
        return []

    def send(self, message, topic):
        self.messages.append((message, topic))

def reset():
    en._S.update(
        host='',
        simulate=True,
        started=False,
        nodes={},
        tick=0,
        sim_strike={
            'count': 0,
            'distance': None,
            'ts': None
        },
        warned=set(),
        logged_raw=False,
        net_fail=0,
        persist_dir=None,
        lightning_history=None,
        persist_ok=False,
        history_dirty=False,
        pending_strike=None,
        monitor_window=None,
        simulation_validity=False,
        lightning_min_signal=4,
        live_display_initialized=False
    )


def test_parse_reading():
    assert en.parse_reading('5.4 mph') == (5.4, 'mph')
    assert en.parse_reading('55%') == (55.0, '%')
    assert en.parse_reading('-3.5') == (-3.5, '')
    assert en.parse_reading('--') == (None, '')
    assert en.parse_reading(None) == (None, '')
    assert en.parse_reading(7) == (7.0, '')
    assert en.parse_reading(True) == (None, '')


def test_uom_for():
    assert en.uom_for('temp', 'F') == 17
    assert en.uom_for('temp', '\u00b0C') == 4
    assert en.uom_for('speed', 'mph') == 48
    assert en.uom_for('speed', 'km/h') == 32
    assert en.uom_for('speed', 'm/s') == 40
    assert en.uom_for('dist', 'km') == 83
    assert en.uom_for('dist', 'mi') == 116
    assert en.uom_for('hum', '%') is None
    assert en.uom_for('temp', 'weird') is None


def test_hours_since_epoch():
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    two_hours_ago = (now - timedelta(hours=2)).timestamp()

    # Verify seconds and milliseconds.
    assert en.hours_since_epoch(two_hours_ago, now) == 2.0
    assert en.hours_since_epoch(two_hours_ago * 1000, now) == 2.0
    assert en.hours_since_epoch((now - timedelta(minutes=123)).timestamp(), now) == 2.05

    # Verify missing and invalid timestamps.
    assert en.hours_since_epoch(None, now) is None
    assert en.hours_since_epoch(0, now) is None
    assert en.hours_since_epoch(-1, now) is None
    assert en.hours_since_epoch('--', now) is None

    # Verify future timestamps are rejected.
    assert en.hours_since_epoch((now + timedelta(hours=1)).timestamp(), now) is None

    # Verify a strike occurring now.
    assert en.hours_since_epoch(now.timestamp(), now) == 0.0

    # Verify truncation at the six-hour boundary.
    assert en.hours_since_epoch((now - timedelta(hours=6) + timedelta(seconds=18)).timestamp(), now) == 5.99
    assert en.hours_since_epoch((now - timedelta(hours=6) + timedelta(seconds=1)).timestamp(), now) == 5.99
    assert en.hours_since_epoch((now - timedelta(hours=6)).timestamp(), now) == 6.0
    assert en.hours_since_epoch((now - timedelta(hours=6, seconds=35)).timestamp(), now) == 6.0
    assert en.hours_since_epoch((now - timedelta(hours=6, seconds=36)).timestamp(), now) == 6.01

    # Verify truncation at another boundary.
    assert en.hours_since_epoch((now - timedelta(seconds=35)).timestamp(), now) == 0.0
    assert en.hours_since_epoch((now - timedelta(seconds=36)).timestamp(), now) == 0.01

def test_normalize_simulated_payload():
    reset()
    r = en.normalize(en.sim_livedata())
    assert r['has_ws90'] and r['has_wh57']
    assert r['temp'] == (60.0, 'F')
    assert r['hum'][0] == 75.0
    assert r['wspeed'] == (6.0, 'mph')
    assert r['wdir'][0] == 0.0
    assert r['strike_count'] == 0
    assert r['strike_dist'] is None
    assert r['strike_ts'] is None


def test_normalize_bad_input_is_safe():
    for bad in (None, [], 'x', {}, {'common_list': 'oops', 'lightning': 5},
                {'common_list': [None, {'id': '0x02', 'val': '--'}]}):
        r = en.normalize(bad)
        assert r['temp'] is None
        assert r['has_ws90'] is False
    assert en.normalize({'lightning': []})['has_wh57'] is False


def test_simulated_strike_cycle():
    reset()
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    assert en.inject_sim_strike(now) is True
    r = en.normalize(en.sim_livedata())
    assert r['strike_count'] == 1
    assert r['strike_dist'] == (5.0, 'km')
    assert r['strike_ts'] == int(now.timestamp())
    en.inject_sim_strike(now)
    assert en.normalize(en.sim_livedata())['strike_dist'] == (12.0, 'km')


def test_inject_refused_when_reading_real_gateway():
    reset()
    en._S.update(host='192.168.1.5', simulate=False)
    assert en.is_simulating() is False
    assert en.inject_sim_strike() is False
    assert en._S['sim_strike']['count'] == 0


def test_ws90_update():
    reset()
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(en.sim_livedata()))
    assert node.set['ST'][0] == 1
    assert node.set['CLITEMP'] == (60.0, 17)
    assert node.set['CLIHUM'] == (75.0, None)
    assert node.set['SPEED'] == (6.0, 48)
    assert node.set['WINDDIR'] == (0.0, None)


def test_ws90_metric_units_select_metric_uoms():
    node = FakeNode(en.EcowittWS90)
    r = en.normalize({'common_list': [
        {'id': '0x02', 'val': '12.5', 'unit': 'C'},
        {'id': '0x0B', 'val': '20.5 km/h'}]})
    en.EcowittWS90.update(node, r)
    assert node.set['CLITEMP'] == (12.5, 4)
    assert node.set['SPEED'] == (20.5, 32)


def test_wh57_without_strike_reports_zero_and_leaves_distance_and_hours_unset():
    reset()
    node = FakeNode(en.EcowittWH57)
    en.EcowittWH57.update(node, en.normalize(en.sim_livedata()))
    assert node.set['PULSCNT'][0] == 0
    assert 'DISTANC' not in node.set
    assert 'DUR' not in node.set


def test_wh57_with_strike():
    reset()
    en.inject_sim_strike(datetime.now(timezone.utc) - timedelta(hours=1))
    node = FakeNode(en.EcowittWH57)
    en.EcowittWH57.update(node, en.normalize(en.sim_livedata()))
    assert node.set['PULSCNT'][0] == 1
    assert node.set['DISTANC'] == (5.0, 83)
    assert abs(node.set['DUR'][0] - 1.0) < 0.05


def test_mark_offline():
    reset()

    gateway = FakeNode(en.EcowittGateway)
    ws90 = FakeNode(en.EcowittWS90)
    wh57 = FakeNode(en.EcowittWH57)

    en._S['nodes'] = {
        'gw': gateway,
        'ws90': ws90,
        'wh57': wh57,
    }

    # Establish an online state for all three devices.
    gateway.setDriver('ST', 1)
    ws90.setDriver('ST', 1)
    wh57.setDriver('ST', 1)

    # Establish a valid lightning monitoring state.
    wh57.setDriver('ERR', 0)

    # Simulate a gateway communication failure.
    en.mark_offline()

    # Verify all three devices are offline.
    assert gateway.set['ST'][0] == 0
    assert ws90.set['ST'][0] == 0
    assert wh57.set['ST'][0] == 0

    # Verify lightning monitoring is invalid.
    assert wh57.set['ERR'][0] == 1

    # Verify ERR is not sent to unrelated nodes.
    assert 'ERR' not in gateway.set
    assert 'ERR' not in ws90.set

    reset()

def test_node_ids_match_profile_and_drivers():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'profile.json')
    with open(path, encoding='utf-8') as f:
        profile = json.load(f)
    defs = {n['id']: {p['id'] for p in n['properties']} for n in profile['nodedefs']}
    for cls in (en.EcowittGateway, en.EcowittWS90, en.EcowittWH57):
        assert {d['driver'] for d in cls.drivers} == defs[cls.id], cls.id
        assert all(len(d['driver']) <= 30 for d in cls.drivers)


def test_standard_ids_used_where_available():
    ws90 = {d['driver'] for d in en.EcowittWS90.drivers}
    wh57 = {d['driver'] for d in en.EcowittWH57.drivers}
    assert {'CLITEMP', 'CLIHUM', 'SPEED', 'WINDDIR'} <= ws90
    assert {'DISTANC', 'DUR', 'PULSCNT', 'ERR', 'TIME'} <= wh57


class FakeResp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_fetch_livedata_url_and_parse(monkeypatch):
    seen = {}

    def fake_urlopen(url, timeout=None):
        seen['url'] = url
        seen['timeout'] = timeout
        return FakeResp(b'{"common_list": []}')

    monkeypatch.setattr(en.urllib.request, 'urlopen', fake_urlopen)
    assert en.fetch_livedata('192.168.1.5') == {'common_list': []}
    assert seen['url'] == 'http://192.168.1.5/get_livedata_info'
    assert seen['timeout'] == en.TIMEOUT


def test_fetch_livedata_errors_become_neterror(monkeypatch):
    monkeypatch.setattr(en.urllib.request, 'urlopen', lambda url, timeout=None: FakeResp(b'<html>'))
    with pytest.raises(ConnectionError):
        en.fetch_livedata('h')
    monkeypatch.setattr(en.urllib.request, 'urlopen', lambda url, timeout=None: FakeResp(b'[1, 2]'))
    with pytest.raises(ConnectionError):
        en.fetch_livedata('h')

    def boom(url, timeout=None):
        raise en.urllib.error.URLError('down')

    monkeypatch.setattr(en.urllib.request, 'urlopen', boom)
    with pytest.raises(ConnectionError):
        en.fetch_livedata('h')


def test_configure_defaults_to_simulation_with_notice():
    reset()
    poly = FakePoly()
    en.configure(poly, 'ctl', {})
    assert en.is_simulating()
    assert en.SIM_NOTICE_KEY in poly.Notices
    assert en.CONFIG_NOTICE_KEY not in poly.Notices


def test_configure_real_gateway_cleans_host():
    reset()
    poly = FakePoly()
    assert en.configure(poly, 'ctl', {'gateway_host': ' http://192.168.1.5/ ', 'simulation': 'false'}) is True
    assert en._S['host'] == '192.168.1.5'
    assert en.is_simulating() is False
    assert en.SIM_NOTICE_KEY not in poly.Notices
    assert en.configure(poly, 'ctl', {'gateway_host': '192.168.1.5', 'simulation': 'false'}) is False
    reset()

def test_configure_false_without_host_does_not_simulate_and_warns():
    reset()
    poly = FakePoly()
    en.configure(poly, 'ctl', {'gateway_host': '', 'simulation': 'false'})

    assert not en.is_simulating()
    assert en.CONFIG_NOTICE_KEY in poly.Notices
    assert en.SIM_NOTICE_KEY not in poly.Notices

def test_wh57_offline_and_recovery():
    reset()
    node = FakeNode(en.EcowittWH57)

    # Simulate a lightning strike with the sensor online.
    en.inject_sim_strike()
    readings = en.normalize(en.sim_livedata())
    en.EcowittWH57.update(node, readings)

    assert node.set['ST'][0] == 1

    # Save the existing lightning measurements.
    previous = node.set.copy()

    # Establish a previously valid monitoring state.
    node.setDriver('ERR', 0)
    node.setDriver('TIME', 8.50)

    # Simulate the WH57 disappearing from the gateway.
    en.EcowittWH57.update(node, en.normalize({}))

    assert node.set['ST'][0] == 0
    assert node.set['ERR'][0] == 1
    assert node.set['TIME'][0] == 0

    # Verify that previous lightning readings are preserved.
    for driver in ('PULSCNT', 'DISTANC', 'DUR'):
        assert node.set[driver] == previous[driver]

    # Simulate the WH57 returning online.
    en.EcowittWH57.update(node, readings)

    assert node.set['ST'][0] == 1
    assert node.set['ERR'][0] == 1
    assert node.set['TIME'][0] == 0
    reset()

def test_ws90_offline_and_recovery():
    reset()
    node = FakeNode(en.EcowittWS90)

    # Simulate normal weather sensor readings.
    readings = en.normalize(en.sim_livedata())
    en.EcowittWS90.update(node, readings)

    assert node.set['ST'][0] == 1

    # Save the existing weather measurements.
    previous = node.set.copy()

    # Simulate the WS90 disappearing from the gateway.
    en.EcowittWS90.update(node, en.normalize({}))

    assert node.set['ST'][0] == 0

    # Verify that previous weather readings are preserved.
    for driver in ('CLITEMP', 'CLIHUM', 'SPEED', 'WINDDIR'):
        assert node.set[driver] == previous[driver]

    # Simulate the WS90 returning online.
    en.EcowittWS90.update(node, readings)

    assert node.set['ST'][0] == 1
    reset()

def test_wh57_monitoring_default_invalid():
    drivers = {
        driver['driver']: driver
        for driver in en.EcowittWH57.drivers
    }

    assert drivers['TIME']['value'] == 0
    assert drivers['TIME']['uom'] == 20
    assert 'ERR' in drivers
    assert drivers['ERR']['value'] == 1
    assert drivers['ERR']['uom'] == 25
    assert drivers['ERR']['name'] == 'Lightning Monitoring Status'


def test_wh57_invalid_lightning_data():
    reset()

    node = FakeNode(en.EcowittWH57)

    # Establish normal lightning readings.
    en.inject_sim_strike()
    readings = en.normalize(en.sim_livedata())
    en.EcowittWH57.update(node, readings)

    invalid_cases = [
        {'strike_count': None},
        {'strike_count': -1},
        {'strike_count': True},
        {'strike_count': 1.5},
        {'strike_count': 'invalid'},
        {'strike_ts': None},
        {'strike_ts': 0},
        {'strike_ts': -1},
        {'strike_ts': 'invalid'},
        {'strike_ts': (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).timestamp()},
    ]

    for invalid_data in invalid_cases:
        # Establish a previously valid monitoring state.
        node.setDriver('ERR', 0)
        node.setDriver('TIME', 8.50)

        # Introduce invalid lightning data.
        bad_readings = readings.copy()
        bad_readings.update(invalid_data)

        en.EcowittWH57.update(node, bad_readings)

        # Sensor remains online, but monitoring is invalid.
        assert node.set['ST'][0] == 1
        assert node.set['ERR'][0] == 1, invalid_data
        assert node.set['TIME'][0] == 0, invalid_data

    reset()


def test_normalize_strict_lightning_data():
    # Verify valid lightning counts.
    for count, expected in [
        ('0', 0),
        ('5', 5),
        ('5.0', 5),
        (5, 5),
    ]:
        raw = {'lightning': [{'count': count}]}
        readings = en.normalize(raw)
        assert readings['strike_count'] == expected

    # Verify invalid lightning counts are rejected.
    for count in [
        None, '', '--', -1, '-1', 1.5, '5.7',
        '5abc', True, False, 'NaN', 'inf',
    ]:
        raw = {'lightning': [{'count': count}]}
        readings = en.normalize(raw)
        assert readings['strike_count'] is None, count

    # Verify valid timestamps.
    for stamp in [1797163200, '1797163200', '1797163200000']:
        raw = {'lightning': [{'timestamp': stamp}]}
        readings = en.normalize(raw)
        assert readings['strike_ts'] == float(stamp)

    # Verify malformed timestamps are rejected.
    for stamp in [
        None, '', '--', '1797163200abc',
        True, False, 'NaN', 'inf',
    ]:
        raw = {'lightning': [{'timestamp': stamp}]}
        readings = en.normalize(raw)
        assert readings['strike_ts'] is None, stamp


def test_new_lightning_history():
    history = en._new_lightning_history()

    assert history['schema_version'] == en.PERSIST_SCHEMA_VERSION
    assert history['gateway_host'] is None
    assert history['last_strike_ts'] is None
    assert history['last_strike_distance'] is None
    assert history['last_strike_distance_uom'] is None
    assert history['last_strike_count'] is None
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

    # Each call must return an independent dictionary.
    second = en._new_lightning_history()
    history['last_strike_count'] = 5
    assert second['last_strike_count'] is None

def test_lightning_history_path(tmp_path, monkeypatch):
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))

    sim_path = en._lightning_history_path(True)
    live_path = en._lightning_history_path(False)

    assert sim_path == str(tmp_path / 'lightning_simulation.json')
    assert live_path == str(tmp_path / 'lightning_live.json')
    assert sim_path != live_path

    # Selecting a path must not create a history file.
    assert not (tmp_path / 'lightning_simulation.json').exists()
    assert not (tmp_path / 'lightning_live.json').exists()

    # Persistence directory has not been initialized.
    monkeypatch.setitem(en._S, 'persist_dir', None)

    assert en._lightning_history_path(True) is None
    assert en._lightning_history_path(False) is None

def test_lightning_history_write_read(tmp_path):
    path = str(tmp_path / 'lightning_simulation.json')
    history = en._new_lightning_history()

    # Write initial history.
    assert en._atomic_write_json(path, history) is True
    assert (tmp_path / 'lightning_simulation.json').exists()

    # Read history and verify all fields survived.
    loaded = en._read_lightning_history(path)
    assert loaded == history

    # Modify history and replace the existing file.
    history['last_strike_count'] = 3
    history['last_strike_ts'] = 1700000000
    history['last_strike_distance'] = 12.5
    history['last_strike_distance_uom'] = 83

    assert en._atomic_write_json(path, history) is True

    # Verify the updated history.
    loaded = en._read_lightning_history(path)
    assert loaded == history

    # Verify that no temporary files remain.
    assert list(tmp_path.glob('.lightning_*.tmp')) == []

def test_lightning_history_read_invalid(tmp_path):
    path = tmp_path / 'lightning_simulation.json'

    # Missing history file.
    assert en._read_lightning_history(str(path)) is None

    # Empty history file.
    path.write_text('', encoding='utf-8')
    assert en._read_lightning_history(str(path)) is None

    # Corrupted or partially written JSON.
    path.write_text('{"last_strike_count":', encoding='utf-8')
    assert en._read_lightning_history(str(path)) is None

    # Valid JSON, but incorrect data structure.
    for content in ('[]', 'null', '123', '"invalid"'):
        path.write_text(content, encoding='utf-8')
        assert en._read_lightning_history(str(path)) is None

    # No persistence path supplied.
    assert en._read_lightning_history(None) is None

def test_lightning_history_write_failure(tmp_path, monkeypatch):
    path = str(tmp_path / 'lightning_simulation.json')
    history = en._new_lightning_history()
    history['last_strike_count'] = 3

    # Save the original history successfully.
    assert en._atomic_write_json(path, history) is True

    # Prepare updated history.
    updated = history.copy()
    updated['last_strike_count'] = 4

    # Simulate a filesystem failure during replacement.
    def fail_replace(*args, **kwargs):
        raise OSError('Simulated file replacement failure')

    monkeypatch.setattr(en.os, 'replace', fail_replace)

    # The attempted update must fail safely.
    assert en._atomic_write_json(path, updated) is False

    # Original history must remain intact.
    assert en._read_lightning_history(path) == history

    # Failed writes must not leave temporary files behind.
    assert list(tmp_path.glob('.lightning_*.tmp')) == []

def test_lightning_history_validation():
    history = en._new_lightning_history()

    # Empty simulation history is structurally valid.
    assert en._validate_lightning_history(
        history, True, ''
    ) is True

    # Populate valid lightning history.
    history.update({
        'last_strike_ts': 1700000000,
        'last_strike_count': 3,
        'last_strike_distance': 12.5,
        'last_strike_distance_uom': 83,
        'last_successful_monitor_ts': 1700000100,
        'continuous_monitoring_since_ts': 1700000000,
    })

    assert en._validate_lightning_history(
        history, True, ''
    ) is True

    # Test invalid field values.
    invalid_values = [
        ('schema_version', 999),
        ('schema_version', True),
        ('last_strike_ts', -1),
        ('last_strike_ts', 99999999999),
        ('last_strike_ts', '1700000000'),
        ('last_strike_ts', float('nan')),
        ('last_strike_count', -1),
        ('last_strike_count', 2.5),
        ('last_strike_count', True),
        ('last_strike_distance', -5),
        ('last_strike_distance', float('inf')),
        ('last_strike_distance_uom', 999),
        ('last_strike_distance_uom', None),
        ('continuous_monitoring_since_ts', 1700000200),
        ('last_successful_monitor_ts', None),
    ]

    for field, value in invalid_values:
        invalid = history.copy()
        invalid[field] = value

        assert en._validate_lightning_history(
            invalid, True, ''
        ) is False, f'Accepted invalid {field}: {value}'

    # Missing required fields.
    for field in history:
        invalid = history.copy()
        del invalid[field]

        assert en._validate_lightning_history(
            invalid, True, ''
        ) is False, f'Accepted missing field: {field}'

def test_lightning_history_gateway_association():
    history = en._new_lightning_history()

    # Simulation history must not be associated with a gateway.
    assert en._validate_lightning_history(
        history, True, ''
    ) is True

    # Simulation history cannot be used for live monitoring.
    assert en._validate_lightning_history(
        history, False, '192.168.1.50'
    ) is False

    # Associate history with a live gateway.
    history['gateway_host'] = '192.168.1.50'

    assert en._validate_lightning_history(
        history, False, '192.168.1.50'
    ) is True

    # Reject history from a different gateway.
    assert en._validate_lightning_history(
        history, False, '192.168.1.51'
    ) is False

    # Reject live monitoring without a gateway address.
    assert en._validate_lightning_history(
        history, False, ''
    ) is False

    # Live history cannot be used for simulation.
    assert en._validate_lightning_history(
        history, True, ''
    ) is False


def test_lightning_history_initialize_new(tmp_path, monkeypatch):
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'lightning_history', None)
    monkeypatch.setitem(en._S, 'persist_ok', False)

    # Initialize simulation history.
    assert en._initialize_lightning_history(True, '') is True
    assert en._S['persist_ok'] is True

    sim_history = en._S['lightning_history']
    assert sim_history == en._new_lightning_history()

    sim_path = tmp_path / 'lightning_simulation.json'
    assert sim_path.exists()
    assert en._read_lightning_history(str(sim_path)) == sim_history

    # Initialize live history.
    host = '192.168.1.50'

    assert en._initialize_lightning_history(False, host) is True
    assert en._S['persist_ok'] is True

    live_history = en._S['lightning_history']
    assert live_history['gateway_host'] == host
    assert live_history['last_strike_ts'] is None
    assert live_history['continuous_monitoring_since_ts'] is None

    live_path = tmp_path / 'lightning_live.json'
    assert live_path.exists()
    assert en._read_lightning_history(str(live_path)) == live_history

    # Simulation history must remain unchanged.
    assert en._read_lightning_history(str(sim_path)) == sim_history

def test_lightning_history_restore(tmp_path, monkeypatch):
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'lightning_history', None)
    monkeypatch.setitem(en._S, 'persist_ok', False)

    host = '192.168.1.50'
    path = str(tmp_path / 'lightning_live.json')

    # Create previously saved lightning history.
    history = en._new_lightning_history()
    history.update({
        'gateway_host': host,
        'last_strike_ts': 1700000000,
        'last_strike_count': 7,
        'last_strike_distance': 12.5,
        'last_strike_distance_uom': 83,
        'last_successful_monitor_ts': 1700000100,
        'continuous_monitoring_since_ts': 1700000000,
    })

    assert en._atomic_write_json(path, history) is True

    # Simulate plugin startup with existing history.
    assert en._initialize_lightning_history(False, host) is True
    assert en._S['persist_ok'] is True

    restored = en._S['lightning_history']

    # Historical lightning information must survive.
    assert restored['gateway_host'] == host
    assert restored['last_strike_ts'] == 1700000000
    assert restored['last_strike_count'] == 7
    assert restored['last_strike_distance'] == 12.5
    assert restored['last_strike_distance_uom'] == 83
    assert restored['last_successful_monitor_ts'] == 1700000100

    # Monitoring continuity must not survive a restart.
    assert restored['continuous_monitoring_since_ts'] is None

    # Verify that the reset was also saved to disk.
    assert en._read_lightning_history(path) == restored

def test_lightning_history_initialize_invalid(tmp_path, monkeypatch):
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'lightning_history', None)
    monkeypatch.setitem(en._S, 'persist_ok', False)

    path = tmp_path / 'lightning_live.json'
    host = '192.168.1.50'

    # Test corrupted history.
    corrupted = '{"last_strike_count":'
    path.write_text(corrupted, encoding='utf-8')

    assert en._initialize_lightning_history(False, host) is False
    assert en._S['persist_ok'] is False
    assert en._S['lightning_history'] is None

    # Preserve the corrupted file for investigation.
    assert path.read_text(encoding='utf-8') == corrupted

    # Test history belonging to a different gateway.
    history = en._new_lightning_history()
    history['gateway_host'] = '192.168.1.51'

    assert en._atomic_write_json(str(path), history) is True

    assert en._initialize_lightning_history(False, host) is False
    assert en._S['persist_ok'] is False
    assert en._S['lightning_history'] is None

    # Preserve the other gateway's history.
    assert en._read_lightning_history(str(path)) == history

    # Test missing gateway configuration.
    assert en._initialize_lightning_history(False, '') is False
    assert en._S['persist_ok'] is False

    # Test missing persistence directory.
    monkeypatch.setitem(en._S, 'persist_dir', None)

    assert en._initialize_lightning_history(True, '') is False
    assert en._S['persist_ok'] is False

def test_lightning_history_initialize_write_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'lightning_history', None)
    monkeypatch.setitem(en._S, 'persist_ok', False)

    # Simulate an unsuccessful history write.
    def fail_write(path, data):
        return False

    monkeypatch.setattr(en, '_atomic_write_json', fail_write)

    # Simulation initialization must report failure.
    assert en._initialize_lightning_history(True, '') is False
    assert en._S['persist_ok'] is False

    # Live initialization must also report failure.
    host = '192.168.1.50'

    assert en._initialize_lightning_history(False, host) is False
    assert en._S['persist_ok'] is False

    # Neither history file should exist.
    assert not (tmp_path / 'lightning_simulation.json').exists()
    assert not (tmp_path / 'lightning_live.json').exists()

def test_refresh_live_without_gateway(tmp_path, monkeypatch):
    reset()
    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', False)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    calls = {
        'simulation': 0,
        'network': 0,
        'offline': 0,
    }

    def fake_sim_livedata():
        calls['simulation'] += 1
        return {}

    def fake_fetch_livedata(host):
        calls['network'] += 1
        return {}

    def fake_mark_offline():
        calls['offline'] += 1

    monkeypatch.setattr(en, 'sim_livedata', fake_sim_livedata)
    monkeypatch.setattr(en, 'fetch_livedata', fake_fetch_livedata)
    monkeypatch.setattr(en, 'mark_offline', fake_mark_offline)

    en.refresh(poly, 'ctl')

    assert calls['simulation'] == 0
    assert calls['network'] == 0
    assert calls['offline'] == 1

def test_refresh_initializes_persistence(tmp_path, monkeypatch):
    reset()
    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'lightning_history', None)
    monkeypatch.setitem(en._S, 'persist_ok', False)
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # First refresh must initialize persistence.
    en.refresh(poly, 'ctl')

    assert en._S['persist_ok'] is True
    assert en._S['lightning_history'] is not None
    assert en.PERSIST_NOTICE_KEY not in poly.Notices

    path = tmp_path / 'lightning_simulation.json'

    assert path.exists()
    assert en._read_lightning_history(str(path)) == en._S['lightning_history']

    original_history = en._S['lightning_history']

    # Subsequent refresh must not reinitialize history.
    en.refresh(poly, 'ctl')

    assert en._S['persist_ok'] is True
    assert en._S['lightning_history'] is original_history

    # Live history must not be created during simulation.
    assert not (tmp_path / 'lightning_live.json').exists()

def test_refresh_persistence_failure_recovery(tmp_path, monkeypatch):
    reset()
    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'lightning_history', None)
    monkeypatch.setitem(en._S, 'persist_ok', False)
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    original_write = en._atomic_write_json

    # Simulate a temporary persistence write failure.
    def fail_write(path, data):
        return False

    monkeypatch.setattr(en, '_atomic_write_json', fail_write)

    en.refresh(poly, 'ctl')

    assert en._S['persist_ok'] is False
    assert en.PERSIST_NOTICE_KEY in poly.Notices

    path = tmp_path / 'lightning_simulation.json'
    assert not path.exists()

    # Weather processing must continue despite the failure.
    assert 'ws90' in en._S['nodes']
    assert 'wh57' in en._S['nodes']

    # Restore normal file writing.
    monkeypatch.setattr(en, '_atomic_write_json', original_write)

    # The next refresh must recover automatically.
    en.refresh(poly, 'ctl')

    assert en._S['persist_ok'] is True
    assert en.PERSIST_NOTICE_KEY not in poly.Notices
    assert path.exists()
    assert en._read_lightning_history(str(path)) == en._S['lightning_history']

def test_normalize_epoch():
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(hours=2)).timestamp()

    # Valid timestamps in seconds.
    assert en._normalize_epoch(stamp, now) == stamp
    assert en._normalize_epoch(str(stamp), now) == stamp

    # Valid timestamps in milliseconds.
    assert en._normalize_epoch(stamp * 1000, now) == stamp
    assert en._normalize_epoch(str(stamp * 1000), now) == stamp

    # Current timestamp is valid.
    assert en._normalize_epoch(now.timestamp(), now) == now.timestamp()

    # Reject missing, malformed and invalid timestamps.
    for invalid in (
        None,
        '',
        '--',
        'invalid',
        True,
        False,
        0,
        -1,
        float('nan'),
        float('inf'),
        float('-inf'),
    ):
        assert en._normalize_epoch(invalid, now) is None

    # Reject future timestamps in both formats.
    future = (now + timedelta(seconds=1)).timestamp()

    assert en._normalize_epoch(future, now) is None
    assert en._normalize_epoch(future * 1000, now) is None

def test_record_first_lightning_observation():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(hours=2)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    # Verify recorded lightning information.
    assert history['last_strike_ts'] == stamp
    assert history['last_strike_count'] == 3
    assert history['last_strike_distance'] == 12.5
    assert history['last_strike_distance_uom'] == 83

    # Recording a strike must not establish monitoring continuity.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

    # Verify the resulting history remains valid.
    assert en._validate_lightning_history(
        history, True, '', now
    ) is True

def test_record_newer_lightning_observation():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    first_stamp = (now - timedelta(hours=2)).timestamp()
    second_stamp = (now - timedelta(minutes=30)).timestamp()

    # Record the first observation.
    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': first_stamp,
    }

    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    # Record a newer lightning strike.
    readings.update({
        'strike_count': 4,
        'strike_dist': (5.2, 'mi'),
        'strike_ts': second_stamp * 1000,
    })

    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    # Verify that the newer strike replaces the previous one.
    assert history['last_strike_ts'] == second_stamp
    assert history['last_strike_count'] == 4
    assert history['last_strike_distance'] == 5.2
    assert history['last_strike_distance_uom'] == 116

    # Monitoring continuity must remain unchanged.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

    assert en._validate_lightning_history(
        history, True, '', now
    ) is True

def test_record_repeated_lightning_observation():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(hours=2)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Record the initial observation.
    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    original_history = history.copy()

    # Receive the same observation 30 seconds later.
    later = now + timedelta(seconds=30)

    assert en._record_lightning_observation(
        history, readings, later
    ) is True

    assert history == original_history

    # Receive the same strike with missing distance.
    readings['strike_dist'] = None

    assert en._record_lightning_observation(
        history, readings, later
    ) is True

    assert history == original_history

    # Receive the same strike with a different distance.
    readings['strike_dist'] = (8.0, 'km')

    assert en._record_lightning_observation(
        history, readings, later
    ) is True

    assert history == original_history

def test_record_older_lightning_observation():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 5,
        'strike_dist': (8.0, 'km'),
        'strike_ts': stamp,
    }

    # Record the most recent known strike.
    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    original_history = history.copy()

    # Receive an older strike observation.
    readings.update({
        'strike_count': 3,
        'strike_dist': (20.0, 'km'),
        'strike_ts': (now - timedelta(hours=8)).timestamp(),
    })

    assert en._record_lightning_observation(
        history, readings, now
    ) is False

    # All previously recorded information must remain intact.
    assert history == original_history

    assert en._validate_lightning_history(
        history, True, '', now
    ) is True

def test_record_lightning_daily_count_reset():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 23, 55, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 7,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Record lightning history before midnight.
    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    # Simulate a daily count reset after midnight.
    later = now + timedelta(minutes=10)

    readings.update({
        'strike_count': 0,
        'strike_dist': None,
    })

    assert en._record_lightning_observation(
        history, readings, later
    ) is True

    # Count resets, but historical strike information survives.
    assert history['last_strike_count'] == 0
    assert history['last_strike_ts'] == stamp
    assert history['last_strike_distance'] == 12.5
    assert history['last_strike_distance_uom'] == 83

    # Verify elapsed time continues from the original strike.
    assert en.hours_since_epoch(
        history['last_strike_ts'], later
    ) == 0.66

    assert en._validate_lightning_history(
        history, True, '', later
    ) is True

def test_record_invalid_lightning_observation():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(hours=2)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Establish valid lightning history.
    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    original_history = history.copy()

    invalid_cases = [
        {'has_wh57': False},
        {'strike_count': None},
        {'strike_count': -1},
        {'strike_count': 2.5},
        {'strike_count': True},
        {'strike_count': '3'},
        {'strike_ts': None},
        {'strike_ts': 0},
        {'strike_ts': -1},
        {'strike_ts': '--'},
        {'strike_ts': float('nan')},
        {'strike_ts': float('inf')},
        {'strike_ts': now.timestamp() + 60},
    ]

    for changes in invalid_cases:
        invalid_readings = readings.copy()
        invalid_readings.update(changes)

        assert en._record_lightning_observation(
            history, invalid_readings, now
        ) is False, changes

        # Invalid observations must not alter history.
        assert history == original_history, changes

def test_record_lightning_invalid_distance():
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    first_stamp = (now - timedelta(hours=2)).timestamp()
    second_stamp = (now - timedelta(minutes=30)).timestamp()

    invalid_distances = [
        None,
        (-1.0, 'km'),
        (float('nan'), 'km'),
        (float('inf'), 'km'),
        (True, 'km'),
        ('12.5', 'km'),
        (12.5, 'unknown'),
    ]

    for distance in invalid_distances:
        history = en._new_lightning_history()

        # Establish a valid previous strike.
        readings = {
            'has_wh57': True,
            'strike_count': 3,
            'strike_dist': (12.5, 'km'),
            'strike_ts': first_stamp,
        }

        assert en._record_lightning_observation(
            history, readings, now
        ) is True

        # Receive a newer strike with invalid distance.
        readings.update({
            'strike_count': 4,
            'strike_dist': distance,
            'strike_ts': second_stamp,
        })

        assert en._record_lightning_observation(
            history, readings, now
        ) is True, distance

        # The new strike must still be recorded.
        assert history['last_strike_ts'] == second_stamp
        assert history['last_strike_count'] == 4

        # Do not associate an old distance with a new strike.
        assert history['last_strike_distance'] is None
        assert history['last_strike_distance_uom'] is None

        assert en._validate_lightning_history(
            history, True, '', now
        ) is True

def test_record_lightning_count_increase_same_timestamp():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(hours=2)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Establish valid lightning history.
    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    original_history = history.copy()

    # Count increases without a corresponding timestamp change.
    readings['strike_count'] = 4

    later = now + timedelta(seconds=30)

    assert en._record_lightning_observation(
        history, readings, later
    ) is False

    # Preserve the previously verified history.
    assert history == original_history

def test_record_lightning_no_initial_strikes():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)

    readings = {
        'has_wh57': True,
        'strike_count': 0,
        'strike_dist': None,
        'strike_ts': None,
    }

    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    # No lightning strike has been recorded.
    assert history['last_strike_ts'] is None
    assert history['last_strike_count'] == 0
    assert history['last_strike_distance'] is None
    assert history['last_strike_distance_uom'] is None

    # A zero count does not establish monitoring continuity.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

    assert en._validate_lightning_history(
        history, True, '', now
    ) is True

def test_record_lightning_missing_timestamp_with_history():
    history = en._new_lightning_history()

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(hours=2)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Establish valid lightning history.
    assert en._record_lightning_observation(
        history, readings, now
    ) is True

    original_history = history.copy()

    # Simulate a gateway losing its previous strike information.
    readings.update({
        'strike_count': 0,
        'strike_dist': None,
        'strike_ts': None,
    })

    later = now + timedelta(seconds=30)

    assert en._record_lightning_observation(
        history, readings, later
    ) is False

    # Previously recorded lightning history must survive.
    assert history == original_history

    assert en._validate_lightning_history(
        history, True, '', later
    ) is True

def test_record_lightning_malformed_distance():
    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(minutes=30)).timestamp()

    malformed_distances = [
        (),
        (12.5,),
        (12.5, 'km', 'extra'),
        [],
        [12.5],
        [12.5, 'km', 'extra'],
        12.5,
        True,
        '12.5 km',
        {'value': 12.5, 'unit': 'km'},
    ]

    for distance in malformed_distances:
        history = en._new_lightning_history()

        readings = {
            'has_wh57': True,
            'strike_count': 1,
            'strike_dist': distance,
            'strike_ts': stamp,
        }

        # Malformed distance must not prevent strike recording.
        assert en._record_lightning_observation(
            history, readings, now
        ) is True, distance

        assert history['last_strike_ts'] == stamp
        assert history['last_strike_count'] == 1
        assert history['last_strike_distance'] is None
        assert history['last_strike_distance_uom'] is None

        assert en._validate_lightning_history(
            history, True, '', now
        ) is True

def test_save_lightning_observation(tmp_path, monkeypatch):
    reset()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')

    # Initialize persistent simulation history.
    assert en._initialize_lightning_history(True, '') is True

    original_history = en._S['lightning_history']

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 1,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Record and persist the lightning observation.
    assert en._save_lightning_observation(readings, now) is True

    history = en._S['lightning_history']

    # Verify the committed in-memory history.
    assert history['last_strike_ts'] == stamp
    assert history['last_strike_count'] == 1
    assert history['last_strike_distance'] == 12.5
    assert history['last_strike_distance_uom'] == 83

    # Verify that the original history was not modified.
    assert history is not original_history
    assert original_history['last_strike_ts'] is None
    assert original_history['last_strike_count'] is None

    # Verify the saved file matches the committed history.
    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == history
    assert en._S['persist_ok'] is True

    # Simulation must not create a live history file.
    assert not (tmp_path / en.PERSIST_LIVE_FILE).exists()

    # Saving a strike does not establish monitoring continuity.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

def test_save_unchanged_lightning_observation(tmp_path, monkeypatch):
    reset()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')

    assert en._initialize_lightning_history(True, '') is True

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 1,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Save the initial observation.
    assert en._save_lightning_observation(readings, now) is True

    original_history = en._S['lightning_history']
    original_contents = original_history.copy()

    # Track subsequent disk write attempts.
    write_calls = []

    def track_write(path, data):
        write_calls.append((path, data))
        return True

    monkeypatch.setattr(en, '_atomic_write_json', track_write)

    # Simulate ten polling cycles with unchanged lightning data.
    for cycle in range(1, 11):
        later = now + timedelta(seconds=30 * cycle)

        assert en._save_lightning_observation(
            readings, later
        ) is True

    # No additional disk writes should have occurred.
    assert len(write_calls) == 0

    # The original in-memory history must remain unchanged.
    assert en._S['lightning_history'] is original_history
    assert en._S['lightning_history'] == original_contents

    # Verify the persistent file remains unchanged.
    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == original_contents
    assert en._S['persist_ok'] is True

def test_save_lightning_observation_write_failure(tmp_path, monkeypatch):
    reset()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')

    assert en._initialize_lightning_history(True, '') is True

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    first_stamp = (now - timedelta(hours=2)).timestamp()
    second_stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 1,
        'strike_dist': (12.5, 'km'),
        'strike_ts': first_stamp,
    }

    # Successfully save the first strike.
    assert en._save_lightning_observation(readings, now) is True

    original_history = en._S['lightning_history']
    original_contents = original_history.copy()

    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == original_contents

    # Simulate a disk write failure.
    write_calls = []

    def fail_write(path, data):
        write_calls.append((path, data))
        return False

    monkeypatch.setattr(en, '_atomic_write_json', fail_write)

    # Receive a newer lightning strike.
    readings.update({
        'strike_count': 2,
        'strike_dist': (5.0, 'km'),
        'strike_ts': second_stamp,
    })

    assert en._save_lightning_observation(readings, now) is False

    # Verify that a write was attempted.
    assert len(write_calls) == 1
    assert write_calls[0][1]['last_strike_ts'] == second_stamp

    # Previously committed history must remain intact.
    assert en._S['lightning_history'] is original_history
    assert en._S['lightning_history'] == original_contents

    # Persistent history must also remain intact.
    assert en._read_lightning_history(path) == original_contents

    # Persistence must now be flagged as unavailable.
    assert en._S['persist_ok'] is False

def test_save_lightning_observation_recovery(tmp_path, monkeypatch):
    reset()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')

    assert en._initialize_lightning_history(True, '') is True

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    first_stamp = (now - timedelta(hours=2)).timestamp()
    second_stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 1,
        'strike_dist': (12.5, 'km'),
        'strike_ts': first_stamp,
    }

    # Successfully save the first strike.
    assert en._save_lightning_observation(readings, now) is True

    original_contents = en._S['lightning_history'].copy()
    original_write = en._atomic_write_json

    # Simulate a temporary storage failure.
    monkeypatch.setattr(
        en, '_atomic_write_json', lambda path, data: False
    )

    readings.update({
        'strike_count': 2,
        'strike_dist': (5.0, 'km'),
        'strike_ts': second_stamp,
    })

    assert en._save_lightning_observation(readings, now) is False
    assert en._S['persist_ok'] is False

    # Restore normal disk write capability.
    monkeypatch.setattr(
        en, '_atomic_write_json', original_write
    )

    # Reinitialize persistence from the saved file.
    assert en._initialize_lightning_history(True, '') is True
    assert en._S['persist_ok'] is True
    assert en._S['lightning_history']['last_strike_ts'] == second_stamp
    assert en._S['pending_strike'] is None

    # Retry the newer lightning observation.
    later = now + timedelta(seconds=30)

    assert en._save_lightning_observation(
        readings, later
    ) is True

    history = en._S['lightning_history']

    assert history['last_strike_ts'] == second_stamp
    assert history['last_strike_count'] == 2
    assert history['last_strike_distance'] == 5.0
    assert history['last_strike_distance_uom'] == 83

    # Verify disk and memory are synchronized.
    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == history
    assert en._S['persist_ok'] is True

    # Recovery must not automatically restore monitoring validity.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

def test_save_rejected_lightning_observation(tmp_path, monkeypatch):
    reset()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')

    assert en._initialize_lightning_history(True, '') is True

    now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(minutes=30)).timestamp()

    readings = {
        'has_wh57': True,
        'strike_count': 3,
        'strike_dist': (12.5, 'km'),
        'strike_ts': stamp,
    }

    # Establish committed lightning history.
    assert en._save_lightning_observation(readings, now) is True

    original_history = en._S['lightning_history']
    original_contents = original_history.copy()

    # Track subsequent disk write attempts.
    write_calls = []

    def track_write(path, data):
        write_calls.append((path, data))
        return True

    monkeypatch.setattr(en, '_atomic_write_json', track_write)

    invalid_cases = [
        {'has_wh57': False},
        {'strike_count': None},
        {'strike_count': -1},
        {'strike_count': 4},
        {'strike_ts': None},
        {'strike_ts': stamp - 3600},
        {'strike_ts': now.timestamp() + 60},
    ]

    for changes in invalid_cases:
        invalid_readings = readings.copy()
        invalid_readings.update(changes)

        assert en._save_lightning_observation(
            invalid_readings, now
        ) is False, changes

        assert en._S['lightning_history'] is original_history
        assert en._S['lightning_history'] == original_contents
        assert en._S['persist_ok'] is True

    # Rejected observations must not cause disk writes.
    assert len(write_calls) == 0

    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == original_contents

def test_refresh_saves_lightning_observation(tmp_path, monkeypatch):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Perform the initial polling cycle.
    en.refresh(poly, 'controller')

    assert en._S['persist_ok'] is True

    history = en._S['lightning_history']

    assert history['last_strike_count'] == 0
    assert history['last_strike_ts'] is None

    # Inject a simulated lightning strike.
    now = datetime.now(timezone.utc)

    assert en.inject_sim_strike(now) is True

    # Perform another normal polling cycle.
    en.refresh(poly, 'controller')

    history = en._S['lightning_history']

    # Verify the strike was automatically recorded.
    assert history['last_strike_count'] == 1
    assert history['last_strike_ts'] == int(now.timestamp())
    assert history['last_strike_distance'] == 5.0
    assert history['last_strike_distance_uom'] == 83

    # Verify the persistent file matches memory.
    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == history
    assert en._S['persist_ok'] is True

    # Verify that the sensor nodes were created.
    assert 'ws90' in en._S['nodes']
    assert 'wh57' in en._S['nodes']

    # Simulation must not create live history.
    assert not (tmp_path / en.PERSIST_LIVE_FILE).exists()

    # Persistence alone must not establish monitoring continuity.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

def test_refresh_lightning_persistence_failure(tmp_path, monkeypatch):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and create sensor nodes.
    en.refresh(poly, 'controller')

    assert en._S['persist_ok'] is True

    original_history = en._S['lightning_history']
    original_contents = original_history.copy()

    wh57 = en._S['nodes']['wh57']

    # Simulate a disk write failure.
    monkeypatch.setattr(
        en, '_atomic_write_json', lambda path, data: False
    )

    # Inject a new lightning strike.
    now = datetime.now(timezone.utc)

    assert en.inject_sim_strike(now) is True

    # Perform a normal polling cycle.
    en.refresh(poly, 'controller')

    # Verify persistence failure was detected.
    assert en._S['persist_ok'] is False
    assert en.PERSIST_NOTICE_KEY in poly.Notices

    # Previously committed history must remain intact.
    assert en._S['lightning_history'] is original_history
    assert en._S['lightning_history'] == original_contents

    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == original_contents

    # Verify lightning drivers were still updated.
    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ST'] == 1
    assert drivers['PULSCNT'] == 1
    assert drivers['DISTANC'] == 5.0
    assert drivers['DUR'] == 0.0

    # Monitoring status must remain invalid.
    assert drivers['ERR'] == 1

def test_refresh_lightning_persistence_recovery(tmp_path, monkeypatch):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and create sensor nodes.
    en.refresh(poly, 'controller')

    assert en._S['persist_ok'] is True

    original_write = en._atomic_write_json

    # Simulate a temporary disk write failure.
    monkeypatch.setattr(
        en, '_atomic_write_json', lambda path, data: False
    )

    # Inject a lightning strike.
    now = datetime.now(timezone.utc)

    assert en.inject_sim_strike(now) is True

    en.refresh(poly, 'controller')

    # Confirm the persistence failure.
    assert en._S['persist_ok'] is False
    assert en.PERSIST_NOTICE_KEY in poly.Notices
    assert en._S['lightning_history']['last_strike_count'] == 0

    # Restore normal disk write capability.
    monkeypatch.setattr(
        en, '_atomic_write_json', original_write
    )

    # Allow the next polling cycle to recover automatically.
    en.refresh(poly, 'controller')

    assert en._S['persist_ok'] is True
    assert en.PERSIST_NOTICE_KEY not in poly.Notices

    history = en._S['lightning_history']

    # Verify the previously unsaved strike was recovered.
    assert history['last_strike_count'] == 1
    assert history['last_strike_ts'] == int(now.timestamp())
    assert history['last_strike_distance'] == 5.0
    assert history['last_strike_distance_uom'] == 83

    # Verify disk and memory are synchronized.
    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == history

    # Verify the lightning node remains operational.
    wh57 = en._S['nodes']['wh57']

    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ST'] == 1
    assert drivers['PULSCNT'] == 1
    assert drivers['DISTANC'] == 5.0
    assert drivers['ERR'] == 1

    # Recovery must not establish monitoring continuity.
    assert history['last_successful_monitor_ts'] is None
    assert history['continuous_monitoring_since_ts'] is None

def test_refresh_invalidates_monitoring_on_write_failure(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and sensor nodes.
    en.refresh(poly, 'controller')

    assert en._S['persist_ok'] is True

    wh57 = en._S['nodes']['wh57']

    # Simulate a previously valid monitoring state.
    wh57.setDriver('ERR', 0)
    wh57.setDriver('TIME', 8.50)

    # Establish internal monitoring continuity.
    now = datetime.now(timezone.utc).timestamp()

    history = en._S['lightning_history']

    history['last_successful_monitor_ts'] = now - 30
    history['continuous_monitoring_since_ts'] = now - 30600

    previous_monitor_ts = history['last_successful_monitor_ts']

    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ERR'] == 0
    assert drivers['TIME'] == 8.50

    # Simulate a persistence write failure.
    monkeypatch.setattr(
        en, '_atomic_write_json', lambda path, data: False
    )

    # Inject a new lightning strike.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    en.refresh(poly, 'controller')

    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert en._S['persist_ok'] is False
    assert en.PERSIST_NOTICE_KEY in poly.Notices

    # Lightning information must still reach the node.
    assert drivers['ST'] == 1
    assert drivers['PULSCNT'] == 1

    # Previously valid monitoring must become invalid.
    assert drivers['ERR'] == 1

    # Continuous monitoring hours must reset.
    assert drivers['TIME'] == 0

    # Verify internal monitoring continuity is reset.
    history = en._S['lightning_history']

    assert history['continuous_monitoring_since_ts'] is None

    # Preserve the last successful monitoring timestamp.
    assert history['last_successful_monitor_ts'] == previous_monitor_ts

def test_refresh_invalidates_monitoring_on_rejected_observation(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and sensor nodes.
    en.refresh(poly, 'controller')

    # Establish a recorded lightning strike.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    en.refresh(poly, 'controller')

    original_history = en._S['lightning_history']
    original_contents = original_history.copy()

    wh57 = en._S['nodes']['wh57']

    # Simulate previously valid monitoring.
    wh57.setDriver('ERR', 0)
    wh57.setDriver('TIME', 8.50)

    now = datetime.now(timezone.utc).timestamp()
    original_history['last_successful_monitor_ts'] = now - 30
    original_history['continuous_monitoring_since_ts'] = now - 30600
    expected_history = original_history.copy()
    expected_history['continuous_monitoring_since_ts'] = None

    # Increase the simulated strike count without
    # changing the last strike timestamp.
    en._S['sim_strike']['count'] += 1

    en.refresh(poly, 'controller')

    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    # Persistence remains operational.
    assert en._S['persist_ok'] is True
    assert en.PERSIST_NOTICE_KEY not in poly.Notices

    # In-memory continuity resets; strike history is preserved.
    assert en._S['lightning_history'] is original_history
    assert en._S['lightning_history'] == expected_history

    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == original_contents

    # The sensor remains online.
    assert drivers['ST'] == 1

    # The increased count is still reported.
    assert drivers['PULSCNT'] == 2

    # Monitoring must become invalid.
    assert drivers['ERR'] == 1
    assert drivers['TIME'] == 0

def test_refresh_lightning_persistence_exception(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and sensor nodes.
    en.refresh(poly, 'controller')

    assert en._S['persist_ok'] is True

    original_history = en._S['lightning_history']
    original_contents = original_history.copy()

    wh57 = en._S['nodes']['wh57']

    # Simulate previously valid monitoring.
    wh57.setDriver('ERR', 0)

    # Simulate an unexpected persistence exception.
    def raise_persistence_error(*args, **kwargs):
        raise RuntimeError('Simulated persistence exception')

    monkeypatch.setattr(
        en,
        '_save_lightning_observation',
        raise_persistence_error
    )

    # Inject a new lightning strike.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    # Refresh must continue despite the exception.
    en.refresh(poly, 'controller')

    # Verify persistence failure was detected.
    assert en._S['persist_ok'] is False
    assert en.PERSIST_NOTICE_KEY in poly.Notices

    # Previously committed history must remain intact.
    assert en._S['lightning_history'] is original_history
    assert en._S['lightning_history'] == original_contents

    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) == original_contents

    # Verify lightning drivers were still updated.
    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ST'] == 1
    assert drivers['PULSCNT'] == 1
    assert drivers['DISTANC'] == 5.0
    assert drivers['DUR'] == 0.0
    assert drivers['ERR'] == 1

    # Verify the refresh lock was released.
    assert not en._S['refresh_lock'].locked()

def test_refresh_lightning_initialization_exception(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Simulate an unexpected initialization exception.
    def raise_initialization_error(*args, **kwargs):
        raise RuntimeError('Simulated initialization exception')

    monkeypatch.setattr(
        en,
        '_initialize_lightning_history',
        raise_initialization_error
    )

    # Inject a lightning strike before the first refresh.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    # Refresh must continue despite the exception.
    en.refresh(poly, 'controller')

    # Verify persistence remains unavailable.
    assert en._S['persist_ok'] is False
    assert en._S['lightning_history'] is None
    assert en.PERSIST_NOTICE_KEY in poly.Notices

    # Verify sensor nodes were discovered.
    assert 'gw' in en._S['nodes']
    assert 'ws90' in en._S['nodes']
    assert 'wh57' in en._S['nodes']

    # Verify lightning information was reported.
    wh57 = en._S['nodes']['wh57']

    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ST'] == 1
    assert drivers['PULSCNT'] == 1
    assert drivers['DISTANC'] == 5.0
    assert drivers['DUR'] == 0.0
    assert drivers['ERR'] == 1

    # Verify no persistence file was created.
    path = en._lightning_history_path(True)

    assert en._read_lightning_history(path) is None

    # Verify the refresh lock was released.
    assert not en._S['refresh_lock'].locked()

def test_refresh_unexpected_failure_recovery(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and sensor nodes.
    en.refresh(poly, 'controller')

    # Establish a recorded lightning strike.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    en.refresh(poly, 'controller')

    original_normalize = en.normalize

    wh57 = en._S['nodes']['wh57']

    # Simulate previously valid monitoring.
    wh57.setDriver('ERR', 0)
    wh57.setDriver('TIME', 8.50)

    now = datetime.now(timezone.utc).timestamp()
    history = en._S['lightning_history']
    history['last_successful_monitor_ts'] = now - 30
    history['continuous_monitoring_since_ts'] = now - 30600
    expected_history = history.copy()
    expected_history['continuous_monitoring_since_ts'] = None

    # Simulate an unexpected normalization exception.
    def raise_normalization_error(*args, **kwargs):
        raise RuntimeError('Simulated normalization exception')

    monkeypatch.setattr(
        en, 'normalize', raise_normalization_error
    )

    en.refresh(poly, 'controller')

    # Verify all nodes were marked offline.
    for node in en._S['nodes'].values():
        drivers = {
            driver['driver']: driver['value']
            for driver in node.drivers
        }

        assert drivers['ST'] == 0

    # Verify lightning monitoring was invalidated.
    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ERR'] == 1
    assert drivers['TIME'] == 0
    assert drivers['PULSCNT'] == 1

    # Verify persistence was not damaged.
    assert en._S['persist_ok'] is True
    assert en._S['lightning_history'] == expected_history

    # Verify the refresh lock was released.
    assert not en._S['refresh_lock'].locked()

    # Restore normal data normalization.
    monkeypatch.setattr(
        en, 'normalize', original_normalize
    )

    # Verify automatic recovery.
    en.refresh(poly, 'controller')

    for node in en._S['nodes'].values():
        drivers = {
            driver['driver']: driver['value']
            for driver in node.drivers
        }

        assert drivers['ST'] == 1

    # Monitoring must remain invalid after recovery.
    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ERR'] == 1
    assert drivers['TIME'] == 0
    assert drivers['PULSCNT'] == 1

    assert en._S['persist_ok'] is True
    assert en._S['lightning_history'] == expected_history
    assert not en._S['refresh_lock'].locked()

def test_refresh_wh57_update_failure_recovery(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Initialize persistence and sensor nodes.
    en.refresh(poly, 'controller')

    # Establish a recorded lightning strike.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    en.refresh(poly, 'controller')

    wh57 = en._S['nodes']['wh57']
    original_update = wh57.update

    # Establish internal monitoring continuity.
    now = datetime.now(timezone.utc).timestamp()

    history = en._S['lightning_history']
    history['last_successful_monitor_ts'] = now - 30
    history['continuous_monitoring_since_ts'] = now - 30600

    original_history = history.copy()

    # Expected history following a monitoring interruption.
    expected_history = original_history.copy()
    expected_history['continuous_monitoring_since_ts'] = None

    # Simulate previously valid continuous monitoring.
    wh57.setDriver('ERR', 0)
    wh57.setDriver('TIME', 8.50)

    # Simulate an unexpected WH57 update exception.
    def raise_update_error(*args, **kwargs):
        raise RuntimeError('Simulated WH57 update exception')

    monkeypatch.setattr(
        wh57, 'update', raise_update_error
    )

    en.refresh(poly, 'controller')

    # Verify the WH57 was marked offline and invalid.
    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ST'] == 0
    assert drivers['ERR'] == 1
    assert drivers['TIME'] == 0
    assert drivers['PULSCNT'] == 1

    # Verify other nodes remain online.
    for role in ('gw', 'ws90'):
        node = en._S['nodes'][role]

        drivers = {
            driver['driver']: driver['value']
            for driver in node.drivers
        }

        assert drivers['ST'] == 1

    # Verify persistence remains operational.
    assert en._S['persist_ok'] is True
    assert en._S['lightning_history'] == expected_history
    assert en.PERSIST_NOTICE_KEY not in poly.Notices

    # Verify the refresh lock was released.
    assert not en._S['refresh_lock'].locked()

    # Restore normal WH57 update capability.
    monkeypatch.setattr(
        wh57, 'update', original_update
    )

    en.refresh(poly, 'controller')

    # Verify all nodes recover or remain online.
    for node in en._S['nodes'].values():
        drivers = {
            driver['driver']: driver['value']
            for driver in node.drivers
        }

        assert drivers['ST'] == 1

    # Monitoring must remain invalid after recovery.
    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert drivers['ERR'] == 1
    assert drivers['TIME'] == 0
    assert drivers['PULSCNT'] == 1

    assert en._S['persist_ok'] is True
    assert en._S['lightning_history'] == expected_history
    assert not en._S['refresh_lock'].locked()

def test_wh57_overrides_restored_monitoring_status(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Simulate previously saved Polyglot driver values.
    def restored_drivers(address):
        if address == 'wh57':
            return [
                {'driver': 'ERR', 'value': 0, 'uom': 25},
                {'driver': 'TIME', 'value': 24.50, 'uom': 20}
            ]

        return []

    monkeypatch.setattr(
        poly, 'db_getNodeDrivers', restored_drivers
    )

    registration_status = []
    original_add_node = poly.addNode

    # Capture monitoring status at node registration.
    def capture_add_node(node):
        if node.address == 'wh57':
            drivers = {
                driver['driver']: driver['value']
                for driver in node.drivers
            }

            registration_status.append((drivers['ERR'], drivers['TIME']))

        original_add_node(node)

    monkeypatch.setattr(
        poly, 'addNode', capture_add_node
    )

    # Inject a valid strike before node creation.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    en.refresh(poly, 'controller')

    # Verify monitoring was invalid before registration.
    assert registration_status == [(1, 0)]

    wh57 = en._S['nodes']['wh57']

    drivers = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    # Verify normal sensor operation.
    assert drivers['ST'] == 1
    assert drivers['PULSCNT'] == 1
    assert drivers['ERR'] == 1
    assert drivers['TIME'] == 0

    # Verify Invalid was explicitly reported to Polyglot.
    monitoring_reports = [
        driver
        for message, topic in poly.messages
        if topic == 'status'
        for driver in message.get('set', [])
        if driver.get('address') == 'wh57'
        and driver.get('driver') in ('ERR', 'TIME')
    ]

    for name, expected in (('ERR', 1), ('TIME', 0)):
        reports = [d for d in monitoring_reports if d['driver'] == name]
        assert reports, name
        assert all(float(d['value']) == expected for d in reports)

    assert en._S['persist_ok'] is True

def test_mark_offline_resets_continuous_monitoring(
    tmp_path, monkeypatch
):
    reset()

    poly = FakePoly()

    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'simulate', True)
    monkeypatch.setitem(en._S, 'host', '')
    monkeypatch.setitem(en._S, 'started', True)

    # Establish a lightning observation.
    assert en.inject_sim_strike(
        datetime.now(timezone.utc)
    ) is True

    en.refresh(poly, 'controller')

    wh57 = en._S['nodes']['wh57']

    # Establish previously successful continuous monitoring.
    now = datetime.now(timezone.utc).timestamp()

    history = en._S['lightning_history']

    history['last_successful_monitor_ts'] = now - 30
    history['continuous_monitoring_since_ts'] = now - 30600

    # Preserve expected history following interruption.
    expected_history = history.copy()
    expected_history['continuous_monitoring_since_ts'] = None

    # Simulate previously valid continuous monitoring.
    wh57.setDriver('ERR', 0)
    wh57.setDriver('TIME', 8.50)

    before = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    assert before['ST'] == 1
    assert before['ERR'] == 0
    assert before['TIME'] == 8.50

    # Simulate a monitoring interruption.
    en.mark_offline()

    after = {
        driver['driver']: driver['value']
        for driver in wh57.drivers
    }

    # Verify monitoring is invalidated.
    assert after['ST'] == 0
    assert after['ERR'] == 1
    assert after['TIME'] == 0

    # Verify historical lightning information is preserved.
    assert after['DUR'] == before['DUR']
    assert after['PULSCNT'] == before['PULSCNT']
    assert after['DISTANC'] == before['DISTANC']
    # Verify internal monitoring continuity is reset.
    assert en._S['lightning_history'] == expected_history

def test_reset_monitoring_continuity_preserves_history():
    reset()

    now = datetime.now(timezone.utc).timestamp()

    history = en._new_lightning_history()

    history.update({
        'last_strike_ts': now - 43200,
        'last_strike_distance': 5,
        'last_strike_distance_uom': 83,
        'last_strike_count': 3,
        'last_successful_monitor_ts': now - 30,
        'continuous_monitoring_since_ts': now - 28800,
    })

    en._S['lightning_history'] = history

    # Preserve a copy of the original history.
    expected = history.copy()

    # Only the continuity timestamp should change.
    expected['continuous_monitoring_since_ts'] = None

    en._reset_monitoring_continuity()

    assert en._S['lightning_history'] == expected

    # Repeated resets must not change anything else.
    en._reset_monitoring_continuity()

    assert en._S['lightning_history'] == expected

    # Resetting without initialized history must be safe.
    en._S['lightning_history'] = None

    en._reset_monitoring_continuity()

    assert en._S['lightning_history'] is None


def test_dirty_continuity_is_flushed(tmp_path, monkeypatch):
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    assert en._initialize_lightning_history(True, '')
    history = en._S['lightning_history']
    now = datetime.now(timezone.utc).timestamp()
    history.update(last_successful_monitor_ts=now-1,
                   continuous_monitoring_since_ts=now-60)
    assert en._atomic_write_json(en._lightning_history_path(True), history)
    en._reset_monitoring_continuity()
    assert en._S['history_dirty']
    assert en._save_lightning_observation(en.normalize(en.sim_livedata()))
    assert not en._S['history_dirty']
    assert en._read_lightning_history(en._lightning_history_path(True)) == en._S['lightning_history']


def test_simulator_restores_strike(tmp_path, monkeypatch):
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    assert en._initialize_lightning_history(True, '')
    assert en.inject_sim_strike()
    assert en._save_lightning_observation(en.normalize(en.sim_livedata()))
    before = en.normalize(en.sim_livedata())
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    assert en._initialize_lightning_history(True, '')
    assert en.normalize(en.sim_livedata()) == before


def test_malformed_zero_count_timestamp_is_not_no_strike():
    for stamp in (None, True, 'bad', 'NaN'):
        readings = en.normalize({'lightning': [{'count': 0, 'timestamp': stamp}]})
        assert not en._record_lightning_observation(en._new_lightning_history(), readings)
    readings = en.normalize({'lightning': [{'count': 0, 'timestamp': '--'}]})
    assert en._record_lightning_observation(en._new_lightning_history(), readings)


def test_noniterable_weather_and_oversized_numbers():
    assert not en.normalize({'common_list': 42})['has_ws90']
    assert en._num(10**400) is None


def test_rejected_older_strike_does_not_inflate_duration(tmp_path, monkeypatch):
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'started', True)
    poly = FakePoly()
    assert en.inject_sim_strike(datetime.now(timezone.utc)-timedelta(minutes=30))
    en.refresh(poly, 'ctl')
    en._S['sim_strike']['ts'] -= 8*3600
    en.refresh(poly, 'ctl')
    drivers = {d['driver']: d['value'] for d in en._S['nodes']['wh57'].drivers}
    assert drivers['DUR'] == 0.5
    assert drivers['ERR'] == 1


def test_pending_evidence_survives_unavailable_initial_history(tmp_path, monkeypatch):
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    path = tmp_path / en.PERSIST_SIM_FILE
    path.write_text('broken', encoding='utf-8')
    assert not en._initialize_lightning_history(True, '')
    assert en.inject_sim_strike()
    readings = en.normalize(en.sim_livedata())
    assert not en._save_lightning_observation(readings)
    assert en._S['pending_strike']['last_strike_ts'] == readings['strike_ts']
    assert path.read_text(encoding='utf-8') == 'broken'
    path.unlink()
    assert en._initialize_lightning_history(True, '')
    assert en._S['lightning_history']['last_strike_ts'] == readings['strike_ts']


def test_pending_evidence_survives_write_exception(tmp_path, monkeypatch):
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    assert en._initialize_lightning_history(True, '')
    assert en.inject_sim_strike()
    readings = en.normalize(en.sim_livedata())
    def fail(*args):
        raise RuntimeError('write exception')
    with monkeypatch.context() as m:
        m.setattr(en, '_atomic_write_json', fail)
        with pytest.raises(RuntimeError):
            en._save_lightning_observation(readings)
    assert not en._S['persist_ok']
    assert en._S['pending_strike']['last_strike_ts'] == readings['strike_ts']
    assert en._initialize_lightning_history(True, '')
    assert en._S['lightning_history']['last_strike_ts'] == readings['strike_ts']


def test_exact_count_validation():
    for value in ('1.00000000000000001', '9007199254740993', '1e1000000', True):
        assert en._parse_count(value) is None
    assert en._parse_count('5.0') == 5
    assert en._parse_count('9007199254740991') == 9007199254740991


def test_invalid_simulation_setting_disables_polling():
    reset()
    poly = FakePoly()
    en.configure(poly, 'ctl', {'simulation': 'typo', 'gateway_host': '192.168.1.5'})
    assert not en.is_simulating()
    assert not en._S['host']
    assert en.CONFIG_NOTICE_KEY in poly.Notices


def test_offline_attempts_all_drivers_after_reporting_exception():
    reset()
    node = FakeNode(en.EcowittWH57)
    en._S['nodes']['wh57'] = node
    original = node.setDriver
    def fail_err(driver, value, **kwargs):
        if driver == 'ERR':
            raise RuntimeError('report failure')
        original(driver, value, **kwargs)
    node.setDriver = fail_err
    en.mark_offline()
    assert node.set['TIME'][0] == 0
    assert node.set['ST'][0] == 0


def test_changed_strike_invalidates_before_count_report(tmp_path, monkeypatch):
    reset()
    monkeypatch.setitem(en._S, 'persist_dir', str(tmp_path))
    monkeypatch.setitem(en._S, 'started', True)
    poly = FakePoly()
    en.refresh(poly, 'ctl')
    en._S['nodes']['wh57'].setDriver('ERR', 0)
    poly.messages.clear()
    assert en.inject_sim_strike()
    en.refresh(poly, 'ctl')
    reports = [d['driver'] for msg, topic in poly.messages if topic == 'status'
               for d in msg.get('set', []) if d.get('address') == 'wh57']
    assert reports.index('ERR') < reports.index('PULSCNT')


@pytest.mark.parametrize('wall,mono', [(1100, 200), (900, 130), (1140, 130), (1030, 90)])
def test_monitor_window_breaks_on_gap_or_clock_change(wall, mono):
    reset()
    assert en._monitor_sample(1000, 100) == 0
    assert en._monitor_sample(wall, mono) == 0
    assert en._S['monitor_window']['start'] == mono


def test_monitor_window_accumulates_and_resets():
    reset()
    assert en._monitor_sample(1000, 100) == 0
    assert en._monitor_sample(1030, 130) == 0
    assert en._monitor_sample(1060, 160) == 0.01
    assert en._monitor_sample(1090, 190) == 0.02
    en._reset_monitoring_continuity()
    assert en._S['monitor_window'] is None
    assert en._monitor_sample(1120, 220) == 0


def test_monitor_window_rejects_cumulative_clock_drift():
    reset()
    en._monitor_sample(1000, 100)
    en._monitor_sample(1033, 130)
    assert en._monitor_sample(1066, 160) == 0
    assert en._S['monitor_window']['start'] == 160


def test_simulated_monitoring_accumulates_but_stays_invalid(tmp_path, monkeypatch):
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True)
    clock = [datetime.now(timezone.utc).timestamp(), 100.0]
    monkeypatch.setattr(en.time, 'time', lambda: clock[0])
    monkeypatch.setattr(en.time, 'monotonic', lambda: clock[1])
    poly = FakePoly()
    en.refresh(poly, 'ctl')
    for _ in range(2):
        clock[0] += 30
        clock[1] += 30
        en.refresh(poly, 'ctl')
    drivers = {d['driver']: d['value'] for d in en._S['nodes']['wh57'].drivers}
    assert drivers['TIME'] == 0.01
    assert drivers['ERR'] == 1
    en.mark_offline()
    assert en._S['monitor_window'] is None
    assert {d['driver']: d['value'] for d in en._S['nodes']['wh57'].drivers}['TIME'] == 0


def test_live_poll_without_auxiliary_status_never_establishes_monitor_window(tmp_path, monkeypatch):
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True, simulate=False, host='gateway')
    monkeypatch.setattr(en, 'fetch_livedata', lambda host: en.sim_livedata())
    monkeypatch.setattr(en, 'fetch_sensors', lambda host: [])
    monkeypatch.setattr(en, 'fetch_device_info', lambda host: {})
    poly = FakePoly()
    en.refresh(poly, 'ctl')
    assert en._S['monitor_window'] is None
    drivers = {d['driver']: d['value'] for d in en._S['nodes']['wh57'].drivers}
    assert drivers['ERR'] == 1 and drivers['TIME'] == 0


def test_opt_in_simulation_validity_sequence(tmp_path, monkeypatch):
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True, simulation_validity=True)
    clock = [datetime.now(timezone.utc).timestamp(), 100.0]
    monkeypatch.setattr(en.time, 'time', lambda: clock[0])
    monkeypatch.setattr(en.time, 'monotonic', lambda: clock[1])
    poly = FakePoly()
    en.refresh(poly, 'ctl')
    node = en._S['nodes']['wh57']
    def drivers():
        return {d['driver']: d['value'] for d in node.drivers}
    clock[0] += 60
    clock[1] += 60
    en.refresh(poly, 'ctl')
    assert drivers()['ERR'] == 1  # No known strike.
    assert en.inject_sim_strike()
    poly.messages.clear()
    en.refresh(poly, 'ctl')
    assert drivers()['ERR'] == 0
    reports = [(d['driver'], str(d['value'])) for msg, topic in poly.messages
               if topic == 'status' for d in msg.get('set', []) if d.get('address') == 'wh57']
    assert reports[0] == ('ERR', '1')
    assert reports[-1] == ('ERR', '0')
    clock[0] += 100
    clock[1] += 100
    en.refresh(poly, 'ctl')
    assert drivers()['ERR'] == 1 and drivers()['TIME'] == 0
    en.mark_offline()
    assert drivers()['ERR'] == 1


def test_live_validity_opt_in_is_ignored():
    reset()
    en.configure(FakePoly(), 'ctl', {'simulation': 'false', 'gateway_host': 'gateway', 'simulation_validity': 'true'})
    assert not en._S['simulation_validity']


@pytest.mark.parametrize('failure', ['missing_sensor', 'rejected_count', 'write_failure', 'node_failure', 'poll_gap', 'clock_jump'])
def test_valid_monitoring_interruption_and_recovery(tmp_path, monkeypatch, failure):
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True, simulation_validity=True)
    clock = [datetime.now(timezone.utc).timestamp(), 100.0]
    monkeypatch.setattr(en.time, 'time', lambda: clock[0])
    monkeypatch.setattr(en.time, 'monotonic', lambda: clock[1])
    poly = FakePoly()
    def advance(seconds=30):
        clock[0] += seconds
        clock[1] += seconds
        en.refresh(poly, 'ctl')
    assert en.inject_sim_strike(datetime.now(timezone.utc)-timedelta(minutes=5))
    en.refresh(poly, 'ctl')
    advance()
    advance()
    node = en._S['nodes']['wh57']
    def drivers():
        return {d['driver']: d['value'] for d in node.drivers}
    assert drivers()['ERR'] == 0 and drivers()['TIME'] == 0.01
    original = en.sim_livedata
    with monkeypatch.context() as m:
        if failure == 'missing_sensor':
            m.setattr(en, 'sim_livedata', lambda: dict(original(), lightning=[]))
        elif failure == 'rejected_count':
            def rejected():
                raw = original()
                raw['lightning'][0]['count'] = '2'
                return raw
            m.setattr(en, 'sim_livedata', rejected)
        elif failure == 'write_failure':
            assert en.inject_sim_strike()
            m.setattr(en, '_atomic_write_json', lambda *args: False)
        elif failure == 'node_failure':
            def fail(readings):
                raise RuntimeError('node update failure')
            m.setattr(node, 'update', fail)
        elif failure == 'clock_jump':
            clock[0] += 60
        advance(100 if failure == 'poll_gap' else 30)
        assert drivers()['ERR'] == 1 and drivers()['TIME'] == 0
    advance()
    assert drivers()['ERR'] == 1
    advance()
    advance()
    assert drivers()['ERR'] == 0 and drivers()['TIME'] >= 0.01
    assert en._S['pending_strike'] is None
    assert en._S['persist_ok']


@pytest.fixture
def accelerated_monitor(tmp_path, monkeypatch):
    reset()
    real_datetime = datetime
    clock = [real_datetime.now(timezone.utc).timestamp(), 100.0]
    class ClockDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.fromtimestamp(clock[0], tz)
    monkeypatch.setattr(en, 'datetime', ClockDateTime)
    monkeypatch.setattr(en.time, 'time', lambda: clock[0])
    monkeypatch.setattr(en.time, 'monotonic', lambda: clock[1])
    en._S.update(persist_dir=str(tmp_path), started=True, simulation_validity=True)
    poly = FakePoly()
    assert en.inject_sim_strike()
    en.refresh(poly, 'ctl')
    def advance(seconds=30, polls=1):
        for _ in range(polls):
            clock[0] += seconds
            clock[1] += seconds
            en.refresh(poly, 'ctl')
    def drivers():
        return {d['driver']: d['value'] for d in en._S['nodes']['wh57'].drivers}
    yield poly, advance, drivers
    reset()


def test_six_hour_simulated_restart_threshold(accelerated_monitor):
    _, advance, drivers = accelerated_monitor
    advance(polls=719)
    assert drivers()['TIME'] == 5.99 and drivers()['DUR'] == 5.99
    assert drivers()['ERR'] == 0
    advance()
    assert drivers()['TIME'] == 6 and drivers()['DUR'] == 6
    assert drivers()['ERR'] == 0


def test_repeated_strikes_preserve_monitoring_window(accelerated_monitor):
    poly, advance, drivers = accelerated_monitor
    advance(polls=120)
    for count in (2, 3):
        previous = drivers()['TIME']
        assert en.inject_sim_strike()
        en.refresh(poly, 'ctl')
        assert drivers()['PULSCNT'] == count
        assert drivers()['DUR'] == 0
        assert drivers()['TIME'] == previous
        assert drivers()['ERR'] == 0
        advance(polls=120)


def test_interruption_before_six_hour_threshold(accelerated_monitor):
    _, advance, drivers = accelerated_monitor
    advance(polls=719)
    advance(seconds=100)
    assert drivers()['DUR'] >= 6
    assert drivers()['TIME'] == 0 and drivers()['ERR'] == 1
    advance(polls=2)
    assert drivers()['ERR'] == 0 and drivers()['TIME'] == 0.01


def test_process_restart_preserves_strike_not_continuity(accelerated_monitor, tmp_path):
    _, advance, drivers = accelerated_monitor
    advance(polls=120)
    stamp = en._S['lightning_history']['last_strike_ts']
    en.stop()
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True, simulation_validity=True)
    en.refresh(FakePoly(), 'ctl')
    assert en._S['lightning_history']['last_strike_ts'] == stamp
    assert drivers()['PULSCNT'] == 1 and drivers()['DUR'] == 1
    assert drivers()['TIME'] == 0 and drivers()['ERR'] == 1
    advance(polls=2)
    assert drivers()['TIME'] == 0.01 and drivers()['ERR'] == 0


def test_mode_switch_keeps_history_separate(accelerated_monitor, tmp_path, monkeypatch):
    poly, advance, drivers = accelerated_monitor
    advance(polls=120)
    sim_path = tmp_path / en.PERSIST_SIM_FILE
    saved = sim_path.read_bytes()
    en.stop()  # Avoid background refresh threads during deterministic test.
    en.configure(poly, 'ctl', {'simulation': 'false', 'gateway_host': 'gateway', 'simulation_validity': 'true'})
    monkeypatch.setattr(en, 'fetch_livedata', lambda host: {'lightning': [{'count': '0', 'timestamp': en.NO_STRIKE_DATE, 'date': en.NO_STRIKE_DATE, 'distance': '--.-'}]})
    monkeypatch.setattr(en, 'fetch_sensors', lambda host: [])
    monkeypatch.setattr(en, 'fetch_device_info', lambda host: {})
    en._S['started'] = True
    en.refresh(poly, 'ctl')
    live_path = tmp_path / en.PERSIST_LIVE_FILE
    live = json.loads(live_path.read_text())
    assert live['last_strike_ts'] is None and live['gateway_host'] == 'gateway'
    assert drivers()['ERR'] == 1 and drivers()['TIME'] == 0
    assert sim_path.read_bytes() == saved
    en.stop()
    en.configure(poly, 'ctl', {'simulation': 'true', 'simulation_validity': 'true'})
    en._S['started'] = True
    en.refresh(poly, 'ctl')
    assert en._S['lightning_history']['last_strike_ts'] == json.loads(saved)['last_strike_ts']
    assert drivers()['TIME'] == 0 and drivers()['ERR'] == 1
    assert json.loads(live_path.read_text()) == live


@pytest.mark.parametrize('daily_count', [1500, 10000, 100000])
def test_high_volume_daily_storm(accelerated_monitor, tmp_path, monkeypatch, daily_count):
    poly, advance, drivers = accelerated_monitor
    original_write = en._atomic_write_json
    writes = []

    def tracked_write(path, data):
        writes.append(data['last_strike_count'])
        return original_write(path, data)

    monkeypatch.setattr(en, '_atomic_write_json', tracked_write)
    previous = 1
    # One initial strike is already present in the fixture. Distribute the
    # remaining strikes over 2880 thirty-second polls, without sleeping.
    for poll in range(1, 2881):
        count = 1 + (daily_count - 1) * poll // 2880
        if count != previous:
            en._S['sim_strike'].update(count=count, distance=12,
                                       ts=int(en.time.time() + 30))
        advance()
        state = drivers()
        assert state['PULSCNT'] == count
        assert state['TIME'] == int(poll * 30 / 36) / 100
        if poll >= 2:
            assert state['ERR'] == 0
        if count != previous:
            assert state['DUR'] == 0
        assert state['DUR'] < 0.10
        previous = count
        poly.messages.clear()
    saved = json.loads((tmp_path / en.PERSIST_SIM_FILE).read_text())
    assert saved['last_strike_count'] == daily_count
    assert saved['last_strike_ts'] == en._S['sim_strike']['ts']
    assert len(writes) == min(daily_count - 1, 2880)
    assert list(tmp_path.glob('.lightning_*.tmp')) == []


def test_high_volume_burst_reset_and_recovery(accelerated_monitor, tmp_path):
    poly, advance, drivers = accelerated_monitor
    advance(polls=2)
    for count in (1500, 1600, 10000, 100000):
        en._S['sim_strike'].update(count=count, distance=5,
                                   ts=int(en.time.time() + 30))
        advance()
        assert drivers()['PULSCNT'] == count
        assert drivers()['DUR'] == 0 and drivers()['ERR'] == 0
    stamp = en._S['sim_strike']['ts']
    en._S['sim_strike']['count'] = 0
    advance(polls=2)
    assert drivers()['PULSCNT'] == 0 and drivers()['ERR'] == 0
    assert drivers()['DUR'] == 0.01
    assert en._S['lightning_history']['last_strike_ts'] == stamp
    en._S['sim_strike'].update(count=1500, ts=int(en.time.time() + 30))
    advance()
    assert drivers()['PULSCNT'] == 1500 and drivers()['DUR'] == 0
    saved = json.loads((tmp_path / en.PERSIST_SIM_FILE).read_text())
    en.stop()
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True, simulation_validity=True)
    en.refresh(poly, 'ctl')
    assert drivers()['PULSCNT'] == 1500
    assert drivers()['TIME'] == 0 and drivers()['ERR'] == 1
    assert en._S['lightning_history']['last_strike_ts'] == saved['last_strike_ts']
    advance(polls=12)
    assert drivers()['TIME'] == 0.10 and drivers()['DUR'] == 0.10
    assert drivers()['ERR'] == 0


def test_high_volume_same_timestamp_increase_fails_closed(accelerated_monitor):
    _, advance, drivers = accelerated_monitor
    advance(polls=2)
    en._S['sim_strike']['count'] = 1500
    advance()
    assert drivers()['PULSCNT'] == 1500
    assert drivers()['ERR'] == 1 and drivers()['TIME'] == 0
    en._S['sim_strike']['ts'] = int(en.time.time() + 30)
    advance(polls=3)
    assert drivers()['ERR'] == 0 and drivers()['TIME'] == 0.01


# Live GW1100B firmware 2.4.6: payload shapes captured on 2026-12-20.
def _captured_live_payload():
    return {
        'wh25': [{
            'intemp': '69.1', 'unit': 'F', 'inhumi': '52%',
            'abs': '28.93 inHg', 'rel': '28.93 inHg',
        }],
        'common_list': [
            {'id': '0x02', 'val': '68.0', 'unit': 'F'},
            {'id': '0x07', 'val': '52%'},
            {'id': '0x0B', 'val': '0.00 mph'},
            {'id': '0x0A', 'val': '315'},
        ],
        'lightning': [{
            'distance': '3.7 mi', 'date': '2026-12-20T14:04:14',
            'timestamp': '12/20/2026 14:04:14', 'count': '1', 'battery': '5',
        }],
    }


def _captured_sensor_status(signal='4'):
    return [
        {'img': 'wh90', 'type': '48', 'id': '19324', 'batt': '5',
         'signal': '4', 'idst': '1'},
        {'img': 'wh57', 'type': '26', 'id': 'E7B8', 'batt': '5',
         'rssi': '-37', 'signal': signal, 'idst': '1'},
    ]


def test_captured_live_strike_timestamp():
    now = datetime(2026, 12, 20, 20, 13, 6, tzinfo=timezone.utc)
    readings = en._normalize_live(
        _captured_live_payload(), _captured_sensor_status(),
        {'tz_name': 'America/Chicago', 'date': '2026-12-20T14:13'}, now)
    expected = datetime(2026, 12, 20, 20, 4, 14, tzinfo=timezone.utc)
    assert readings['strike_ts'] == expected.timestamp()
    assert en.hours_since_epoch(readings['strike_ts'], now) == 0.14
    assert readings['strike_count'] == 1
    assert readings['strike_dist'] == (3.7, 'mi')
    assert readings['live_signal'] == 4
    assert readings['live_clock_ok']
    assert not readings['strike_timestamp_invalid']


@pytest.mark.parametrize('day,local,utc_hour', [
    ('2026-07-01', '2026-07-01T14:04:14', 19),
    ('2026-12-20', '2026-12-20T14:04:14', 20),
])
def test_live_timezone_summer_and_winter(day, local, utc_hour):
    zone = en.ZoneInfo('America/Chicago')
    date = datetime.fromisoformat(day)
    expected = date.replace(hour=utc_hour, minute=4, second=14,
                            tzinfo=timezone.utc).timestamp()
    assert en._local_epoch(local, '%Y-%m-%dT%H:%M:%S', zone) == expected


@pytest.mark.parametrize('local', ['2026-11-01T01:30:00', '2026-03-08T02:30:00'])
def test_live_timezone_rejects_ambiguous_and_nonexistent_times(local):
    assert en._local_epoch(local, '%Y-%m-%dT%H:%M:%S',
                           en.ZoneInfo('America/Chicago')) is None


@pytest.mark.parametrize('change', [
    {'tz_name': ''}, {'tz_name': 'Not/AZone'}, {'date': '2026-12-20T13:00'},
    {'date': '--'},
])
def test_live_bad_clock_or_timezone(change):
    now = datetime(2026, 12, 20, 20, 13, 6, tzinfo=timezone.utc)
    device = {'tz_name': 'America/Chicago', 'date': '2026-12-20T14:13'}
    device.update(change)
    readings = en._normalize_live(_captured_live_payload(),
                                  _captured_sensor_status(), device, now)
    assert not readings['live_clock_ok']
    assert readings['strike_ts'] is None
    assert readings['strike_timestamp_invalid']
    assert readings['strike_count'] == 1


def test_live_timestamp_mismatch_and_future():
    now = datetime(2026, 12, 20, 20, 13, 6, tzinfo=timezone.utc)
    device = {'tz_name': 'America/Chicago', 'date': '2026-12-20T14:13'}
    raw = _captured_live_payload()
    for fields in [
        {'timestamp': '12/20/2026 14:04:15'},
        {'date': '2026-12-20T14:14:00', 'timestamp': '12/20/2026 14:14:00'},
        {'timestamp': 'garbage'},
    ]:
        raw = _captured_live_payload()
        raw['lightning'][0].update(fields)
        readings = en._normalize_live(raw, _captured_sensor_status(), device, now)
        assert readings['strike_ts'] is None
        assert readings['strike_timestamp_invalid']


@pytest.mark.parametrize('signal,expected', [
    ('4', 4), ('3', 3), ('2', 2), ('1', 1), ('0', 0),
    ('--', None), ('9', None), (None, None), ('3.1', None),
])
def test_live_sensor_signal(signal, expected):
    assert en._wh57_signal(_captured_sensor_status(signal)) == expected


def test_live_sensor_registration_validation():
    sensors = _captured_sensor_status()
    assert en._wh57_signal(sensors[:1]) is None
    assert en._wh57_signal(sensors + sensors[1:]) is None
    for key, value in [('id', 'FFFFFFFF'), ('id', 'FFFFFFFE'),
                       ('id', ''), ('idst', '0'), ('type', '99')]:
        sensors = _captured_sensor_status()
        sensors[1][key] = value
        assert en._wh57_signal(sensors) is None


def test_live_status_endpoint_paths(monkeypatch):
    calls = []
    def open_url(url, timeout=None):
        calls.append((url, timeout))
        payload = (_captured_sensor_status() if '?page=1' in url
                   else {'tz_name': 'America/Chicago'})
        return FakeResp(json.dumps(payload).encode())
    monkeypatch.setattr(en.urllib.request, 'urlopen', open_url)
    assert en.fetch_sensors('gateway')[1]['id'] == 'E7B8'
    assert en.fetch_device_info('gateway')['tz_name'] == 'America/Chicago'
    assert calls == [
        ('http://gateway/get_sensors_info?page=1', en.TIMEOUT),
        ('http://gateway/get_device_info', en.TIMEOUT),
    ]


@pytest.fixture
def live_monitor(tmp_path, monkeypatch):
    reset()
    clock = [datetime(2026, 12, 20, 20, 13, 6, tzinfo=timezone.utc).timestamp(), 100.0]
    class ClockDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(clock[0], tz)
    monkeypatch.setattr(en, 'datetime', ClockDateTime)
    monkeypatch.setattr(en.time, 'time', lambda: clock[0])
    monkeypatch.setattr(en.time, 'monotonic', lambda: clock[1])
    raw = _captured_live_payload()
    sensors = _captured_sensor_status()
    def device_info(host):
        return {'tz_name': 'America/Chicago', 'date':
                datetime.fromtimestamp(clock[0], en.ZoneInfo('America/Chicago'))
                .strftime('%Y-%m-%dT%H:%M')}
    monkeypatch.setattr(en, 'fetch_livedata', lambda host: raw)
    monkeypatch.setattr(en, 'fetch_sensors', lambda host: sensors)
    monkeypatch.setattr(en, 'fetch_device_info', device_info)
    en._S.update(persist_dir=str(tmp_path), started=True, simulate=False, host='gateway')
    poly = FakePoly()
    def poll(seconds=30):
        clock[0] += seconds
        clock[1] += seconds
        en.refresh(poly, 'ctl')
        return {d['driver']: d['value'] for d in en._S['nodes']['wh57'].drivers}
    yield poly, raw, sensors, poll
    reset()


def test_live_monitor_retains_strike_and_resets_continuity(live_monitor, tmp_path):
    poly, raw, sensors, poll = live_monitor
    initial = poll(0)
    assert initial == {'ST': 1, 'ERR': 1, 'PULSCNT': 1,
                       'DISTANC': 3.7, 'DUR': 0.14, 'TIME': 0,
                       'BATLVL': 5, 'RFSS': 4}
    assert poll(60)['ERR'] == 0
    assert poll()['TIME'] == 0.02
    for signal in ('3', '2', '1', '0', '--'):
        sensors[1]['signal'] = signal
        state = poll()
        assert state['ST'] == int(signal in ('3', '2', '1'))
        assert state['ERR'] == 1 and state['TIME'] == 0
        assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7
        assert state['DUR'] >= initial['DUR']
    # Reboot with the WH57 disconnected: livedata lacks the lightning section.
    strike = raw.pop('lightning')
    state = poll()
    assert state['ST'] == 0 and state['ERR'] == 1
    assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7
    history = json.loads((tmp_path / en.PERSIST_LIVE_FILE).read_text())
    assert history['last_strike_count'] == 1
    assert history['last_strike_distance_uom'] == 116
    raw['lightning'] = strike
    for signal in ('1', '2', '3'):
        sensors[1]['signal'] = signal
        state = poll()
        assert state['ST'] == 1 and state['ERR'] == 1 and state['TIME'] == 0
    sensors[1]['signal'] = '4'
    assert poll()['TIME'] == 0
    state = poll(60)
    assert state['ERR'] == 0 and state['TIME'] == 0.01
    assert state['PULSCNT'] == 1


def test_live_initial_no_strike_clears_restored_simulation_values(live_monitor):
    poly, raw, sensors, poll = live_monitor
    raw['lightning'][0].update(count='0', date=en.NO_STRIKE_DATE,
                               timestamp=en.NO_STRIKE_DATE, distance='--.-')
    poly.db_getNodeDrivers = lambda address: [
        {'driver': 'PULSCNT', 'value': 7, 'uom': 56},
        {'driver': 'DISTANC', 'value': 12, 'uom': 83},
        {'driver': 'DUR', 'value': 107.79, 'uom': 20},
        {'driver': 'TIME', 'value': 5, 'uom': 20},
        {'driver': 'ERR', 'value': 0, 'uom': 25},
    ] if address == 'wh57' else []
    state = poll(0)
    assert state == {'ST': 1, 'ERR': 1, 'PULSCNT': 0, 'DISTANC': 0,
                     'DUR': 0, 'TIME': 0, 'BATLVL': 5, 'RFSS': 4}
    state = poll(60)
    assert state['ERR'] == 1 and state['TIME'] == 0.01
    assert en._S['lightning_history']['last_strike_ts'] is None


def test_live_new_strike_and_daily_reset(live_monitor):
    poly, raw, sensors, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    # A new timestamp can be a new strike even if the reported count is unchanged.
    now = en.datetime.now(en.ZoneInfo('America/Chicago'))
    raw['lightning'][0].update(date=now.strftime('%Y-%m-%dT%H:%M:%S'),
                               timestamp=now.strftime('%m/%d/%Y %H:%M:%S'),
                               distance='5.0 km')
    poly.messages.clear()
    state = poll(0)
    assert state['DUR'] == 0 and state['PULSCNT'] == 1
    assert state['DISTANC'] == 5.0 and state['ERR'] == 0
    reports = [(d['driver'], str(d['value'])) for msg, topic in poly.messages
               if topic == 'status' for d in msg.get('set', []) if d.get('address') == 'wh57']
    assert reports[0] == ('ERR', '1') and reports[-1] == ('ERR', '0')
    raw['lightning'][0]['count'] = '0'
    state = poll(60)
    assert state['PULSCNT'] == 0 and state['DUR'] == 0.01
    assert state['ERR'] == 0
    # A count increase without an updated timestamp cannot authorize restart.
    raw['lightning'][0]['count'] = '1'
    state = poll()
    assert state['PULSCNT'] == 1 and state['ERR'] == 1 and state['TIME'] == 0


@pytest.mark.parametrize('endpoint', ['fetch_sensors', 'fetch_device_info'])
def test_live_auxiliary_failure_does_not_stop_weather(live_monitor, monkeypatch, endpoint):
    _, _, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    def fail(host):
        raise en.NetError('unavailable')
    monkeypatch.setattr(en, endpoint, fail)
    state = poll()
    assert state['ERR'] == 1 and state['TIME'] == 0
    assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7
    assert en._S['nodes']['gw'].getDriver('ST') == 1
    assert en._S['nodes']['ws90'].getDriver('ST') == 1


def test_live_network_failure_and_recovery(live_monitor, monkeypatch):
    _, _, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    def fail(host):
        raise en.NetError('unavailable')
    with monkeypatch.context() as m:
        m.setattr(en, 'fetch_livedata', fail)
        state = poll()
        assert state['ERR'] == 1 and state['TIME'] == 0 and state['ST'] == 0
        assert state['PULSCNT'] == 1
    state = poll()
    assert state['ERR'] == 1 and state['TIME'] == 0 and state['ST'] == 1
    assert poll(60)['ERR'] == 0


def test_live_process_restart_restores_history_not_continuity(live_monitor, tmp_path):
    _, raw, sensors, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    en.stop()
    reset()
    en._S.update(persist_dir=str(tmp_path), started=True, simulate=False, host='gateway')
    sensors[1]['signal'] = '--'
    raw.pop('lightning')
    state = poll()
    assert state['ST'] == 0 and state['ERR'] == 1 and state['TIME'] == 0
    assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7
    assert state['DUR'] > 0.14


def test_live_missing_lightning_section_with_signal_four(live_monitor):
    _, raw, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    raw.pop('lightning')
    state = poll()
    assert state['ST'] == 1  # RF status still reports a registered receiver.
    assert state['ERR'] == 1 and state['TIME'] == 0
    assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7


def test_live_new_strike_during_persistence_failure(live_monitor, monkeypatch):
    _, raw, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    now = en.datetime.now(en.ZoneInfo('America/Chicago'))
    raw['lightning'][0].update(count='2', date=now.strftime('%Y-%m-%dT%H:%M:%S'),
                               timestamp=now.strftime('%m/%d/%Y %H:%M:%S'))
    with monkeypatch.context() as m:
        m.setattr(en, '_atomic_write_json', lambda *args: False)
        state = poll(0)
        assert state['PULSCNT'] == 2 and state['DUR'] == 0
        assert state['ERR'] == 1 and state['TIME'] == 0
        assert en._S['pending_strike']['last_strike_count'] == 2
    assert poll()['ERR'] == 1
    state = poll(60)
    assert state['ERR'] == 0 and state['TIME'] == 0.01
    assert en._S['lightning_history']['last_strike_count'] == 2


def test_live_signal_persistence_and_six_hour_monitoring_boundary(live_monitor):
    _, _, _, poll = live_monitor
    poll(0)
    for _ in range(719):
        state = poll()
    assert state['ERR'] == 0 and state['TIME'] == 5.99
    assert state['DUR'] >= 6
    assert poll()['TIME'] == 6
    # A missed polling interval must interrupt continuity.
    state = poll(100)
    assert state['TIME'] == 0 and state['ERR'] == 1


# Gateway-local weather and raw wireless sensor diagnostics.
def test_gateway_weather_independent_of_outdoor_readings():
    raw = _captured_live_payload()
    # Distinct values guard against accidentally interchanging abs and rel.
    raw['wh25'][0]['rel'] = '29.91 inHg'
    raw['common_list'].append({'id': '5', 'val': '1.122 kPa'})
    readings = en.normalize(raw)
    gateway = FakeNode(en.EcowittGateway)
    outside = FakeNode(en.EcowittWS90)
    en.EcowittGateway.update(gateway, readings)
    en.EcowittWS90.update(outside, readings)
    assert gateway.set == {
        'ST': (1, None), 'CLITEMP': (69.1, 17), 'CLIHUM': (52.0, None),
        'ATMPRES': (28.93, 23), 'BARPRES': (29.91, 23),
    }
    assert outside.set['CLITEMP'] == (68.0, 17)
    assert outside.set['CLIHUM'] == (52.0, None)
    assert readings['temp'] == (68.0, 'F')


@pytest.mark.parametrize('unit,uom,absolute,relative', [
    ('inHg', 23, 28.93, 29.91),
    ('hPa', 118, 980.1, 1013.4),
    ('mbar', 117, 980.1, 1013.4),
    ('mb', 117, 980.1, 1013.4),
    ('kPa', 31, 98.01, 101.34),
    ('mmHg', 127, 735.14, 760.13),
])
def test_gateway_pressure_and_temperature_units(unit, uom, absolute, relative):
    readings = en.normalize({'wh25': [{
        'intemp': '20.4', 'unit': 'C', 'inhumi': '44%',
        'abs': f'{absolute} {unit}', 'rel': f'{relative} {unit}',
    }]})
    node = FakeNode(en.EcowittGateway)
    en.EcowittGateway.update(node, readings)
    assert node.set['CLITEMP'] == (20.4, 4)
    assert node.set['ATMPRES'] == (absolute, uom)
    assert node.set['BARPRES'] == (relative, uom)
    assert node.set['CLIHUM'] == (44.0, None)
    assert not readings['has_ws90']


@pytest.mark.parametrize('indoor', [
    None, [], '--', [None], [{}, {}],
    {'intemp': '--', 'inhumi': '105%', 'abs': '--', 'rel': '-1 inHg'},
    {'intemp': '20', 'unit': 'unknown', 'inhumi': '5 mph',
     'abs': '29 unknown', 'rel': '0 inHg'},
])
def test_bad_gateway_readings_preserve_last_values(indoor):
    node = FakeNode(en.EcowittGateway)
    en.EcowittGateway.update(node, en.normalize(_captured_live_payload()))
    original = node.set.copy()
    en.EcowittGateway.update(node, en.normalize({'wh25': indoor}))
    assert node.set == original


def test_partial_gateway_readings_update_independently():
    node = FakeNode(en.EcowittGateway)
    en.EcowittGateway.update(node, en.normalize(_captured_live_payload()))
    previous = node.set.copy()
    en.EcowittGateway.update(node, en.normalize({'wh25': [
        {'intemp': '--', 'inhumi': '43%', 'abs': '28.95 inHg'}]}))
    assert node.set['CLITEMP'] == previous['CLITEMP']
    assert node.set['BARPRES'] == previous['BARPRES']
    assert node.set['CLIHUM'] == (43.0, None)
    assert node.set['ATMPRES'] == (28.95, 23)


@pytest.mark.parametrize('model,type_id', [('wh90', '48'), ('wh57', '26')])
@pytest.mark.parametrize('batt,signal,expected', [
    ('5', '4', (4, 5)), ('0', '0', (0, 0)), ('6', '1', (1, 6)),
    ('9', '--', (None, None)), ('--', '3', (3, None)),
    ('5', '--', (None, 5)), ('1.5', '2.5', (None, None)),
    (True, False, (None, None)), ('-1', '9', (None, None)),
])
def test_sensor_native_integer_levels(model, type_id, batt, signal, expected):
    status = [{'img': model, 'type': type_id, 'id': 'E7B8',
               'idst': '1', 'batt': batt, 'signal': signal}]
    actual = en._sensor_levels(status, model, type_id)
    assert actual == expected
    assert all(value is None or type(value) is int for value in actual)


@pytest.mark.parametrize('sensors', [None, {}, [], [{'img': 'wh90', 'type': '48'}]])
def test_missing_registered_sensor_levels(sensors):
    assert en._sensor_levels(sensors, 'wh90', '48') == (None, None)


def test_simulation_publishes_new_fields(accelerated_monitor):
    _, _, drivers = accelerated_monitor
    assert drivers()['BATLVL'] == 5 and drivers()['RFSS'] == 4
    ws90 = en._S['nodes']['ws90']
    gateway = en._S['nodes']['gw']
    assert ws90.getDriver('BATLVL') == 5 and ws90.getDriver('RFSS') == 4
    assert gateway.getDriver('CLITEMP') == 69.1
    assert gateway.getDriver('CLIHUM') == 52
    assert gateway.getDriver('ATMPRES') == 28.93
    assert gateway.getDriver('BARPRES') == 29.91


def test_live_gateway_weather_and_sensor_diagnostics(live_monitor):
    _, raw, sensors, poll = live_monitor
    sensors[0].update(batt='2', signal='3')
    sensors[1].update(batt='5', signal='4')
    raw['wh25'][0]['rel'] = '29.91 inHg'
    state = poll(0)
    gateway = en._S['nodes']['gw']
    ws90 = en._S['nodes']['ws90']
    assert gateway.getDriver('CLITEMP') == 69.1
    assert gateway.getDriver('CLIHUM') == 52
    assert gateway.getDriver('ATMPRES') == 28.93
    assert gateway.getDriver('BARPRES') == 29.91
    assert ws90.getDriver('CLITEMP') == 68
    assert ws90.getDriver('BATLVL') == 2 and ws90.getDriver('RFSS') == 3
    assert state['BATLVL'] == 5 and state['RFSS'] == 4
    assert poll(60)['ERR'] == 0
    # Battery and WS90 diagnostics do not affect WH57 monitoring validity.
    sensors[0].update(batt='9', signal='0')
    sensors[1]['batt'] = '9'
    state = poll()
    assert ws90.getDriver('BATLVL') == -1
    assert ws90.getDriver('RFSS') == 0
    assert state['BATLVL'] == -1 and state['RFSS'] == 4
    assert state['ERR'] == 0 and state['TIME'] == 0.02


def test_live_signal_zero_distinct_from_unavailable(live_monitor):
    _, _, sensors, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    for grade, expected in [('3', 3), ('0', 0), ('--', -1)]:
        sensors[1]['signal'] = grade
        state = poll()
        assert state['RFSS'] == expected
        assert state['BATLVL'] == 5  # Cached battery grade is still reported.
        assert state['ERR'] == 1 and state['TIME'] == 0
        assert state['ST'] == int(expected > 0)
        assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7
    sensors[1]['signal'] = '4'
    assert poll()['ERR'] == 1
    assert poll(60)['ERR'] == 0


def test_live_missing_status_clears_both_sensor_diagnostics(live_monitor, monkeypatch):
    _, _, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    def fail(host):
        raise en.NetError('sensor status unavailable')
    monkeypatch.setattr(en, 'fetch_sensors', fail)
    state = poll()
    assert state['BATLVL'] == -1 and state['RFSS'] == -1
    assert state['ERR'] == 1 and state['TIME'] == 0
    ws90 = en._S['nodes']['ws90']
    assert ws90.getDriver('BATLVL') == -1 and ws90.getDriver('RFSS') == -1
    assert ws90.getDriver('ST') == 1  # Existing WS90 status rules are unchanged.
    gateway = en._S['nodes']['gw']
    assert gateway.getDriver('ST') == 1
    assert gateway.getDriver('ATMPRES') == 28.93


def test_live_gateway_connection_loss_clears_diagnostics(live_monitor, monkeypatch):
    _, _, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    def fail(host):
        raise en.NetError('gateway unreachable')
    monkeypatch.setattr(en, 'fetch_livedata', fail)
    state = poll()
    assert state['ERR'] == 1 and state['TIME'] == 0
    assert state['BATLVL'] == -1 and state['RFSS'] == -1
    ws90 = en._S['nodes']['ws90']
    assert ws90.getDriver('BATLVL') == -1 and ws90.getDriver('RFSS') == -1
    assert en._S['nodes']['gw'].getDriver('ATMPRES') == 28.93


def test_diagnostic_reporting_failure_does_not_invalidate_lightning(live_monitor, monkeypatch):
    _, _, sensors, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    wh57 = en._S['nodes']['wh57']
    original = wh57.setDriver
    def report(driver, value, **kwargs):
        if driver == 'BATLVL':
            raise RuntimeError('diagnostic report failed')
        return original(driver, value, **kwargs)
    monkeypatch.setattr(wh57, 'setDriver', report)
    sensors[1]['batt'] = '2'
    state = poll()
    assert state['ERR'] == 0 and state['TIME'] == 0.02
    assert state['RFSS'] == 4 and state['PULSCNT'] == 1


def test_new_profile_editors_and_driver_units():
    from pathlib import Path
    profile = json.loads((Path(__file__).parent.parent / 'profile.json').read_text())
    editors = {e['id']: e for e in profile['editors']}
    definitions = {n['id']: n for n in profile['nodedefs']}
    for cls in (en.EcowittGateway, en.EcowittWS90, en.EcowittWH57):
        properties = {p['id']: p for p in definitions[cls.id]['properties']}
        for driver in cls.drivers:
            prop = properties[driver['driver']]
            assert prop['name'] == driver['name']
            ranges = editors[prop['editor']]['ranges']
            assert str(driver['uom']) in {r['uom'] for r in ranges}
    for editor, maximum in [('ecw_battery', 6), ('ecw_signal', 4)]:
        r = editors[editor]['ranges'][0]
        assert r == {'uom': '114', 'min': -1, 'max': maximum, 'step': 1, 'prec': 0}
    assert {r['uom'] for r in editors['ecw_press']['ranges']} == {
        str(uom) for uom in en.UNIT_TABLES['press'].values()
    }


# Complete WS90 weather panel: use distinct example values to catch ID swaps.
def _complete_ws90_payload():
    raw = _captured_live_payload()
    raw['common_list'] += [
        {'id': '3', 'val': '67.3', 'unit': 'F'},
        {'id': '5', 'val': '1.231 kPa'},
        {'id': '0x03', 'val': '45.9', 'unit': 'F'},
        {'id': '0x0C', 'val': '4.25 mph'},
        {'id': '0x19', 'val': '19.25 mph'},
        {'id': '0x15', 'val': '8.37 W/m2'},
        {'id': '0x17', 'val': '2'},
        {'id': '0x6D', 'val': '224'},
    ]
    raw['piezoRain'] = [
        {'id': 'srain_piezo', 'val': '0'},
        {'id': '0x0D', 'val': '0.12 in'},
        {'id': '0x0E', 'val': '0.25 in/Hr'},
        {'id': '0x7C', 'val': '0.24 in'},
        {'id': '0x10', 'val': '0.10 in'},
        {'id': '0x11', 'val': '0.75 in'},
        {'id': '0x12', 'val': '2.34 in'},
        {'id': '0x13', 'val': '15.67 in', 'battery': '5'},
    ]
    return raw


EXPECTED_WS90_EXTRAS = {
    'GV0': (67.3, 17), 'GV1': (1.231, 31), 'DEWPT': (45.9, 17),
    'GUST': (4.25, 48), 'GV2': (19.25, 48), 'SOLRAD': (8.37, 74),
    'UV': (2.0, 71), 'GV3': (224.0, None),
    'GV4': (0.12, 105), 'RAINRT': (0.25, 24), 'GV5': (0.24, 105),
    'PRECIP': (0.10, 105), 'GV6': (0.75, 105),
    'GV7': (2.34, 105), 'GV8': (15.67, 105),
}


def test_complete_ws90_distinct_values():
    raw = _complete_ws90_payload()
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(raw))
    assert {driver: node.set[driver] for driver in EXPECTED_WS90_EXTRAS} == EXPECTED_WS90_EXTRAS
    # Original outdoor fields and new diagnostics remain independent.
    assert node.set['CLITEMP'] == (68.0, 17)
    assert node.set['CLIHUM'] == (52.0, None)
    assert node.set['WINDDIR'] == (315.0, None)
    assert node.set['SPEED'] == (0.0, 48)
    assert node.set['ST'] == (1, None)


def test_full_ws90_live_refresh_preserves_lightning_semantics(live_monitor):
    _, raw, _, poll = live_monitor
    raw.update(_complete_ws90_payload())
    poll(0)
    wh57 = poll(60)
    assert wh57['ERR'] == 0
    assert wh57['PULSCNT'] == 1 and wh57['DISTANC'] == 3.7
    assert wh57['TIME'] > 0
    ws90 = en._S['nodes']['ws90']
    for driver, (value, uom) in EXPECTED_WS90_EXTRAS.items():
        assert ws90.getDriver(driver) == value
        if uom is not None:
            assert next(d['uom'] for d in ws90.drivers if d['driver'] == driver) == uom
    # Partial or missing new fields are not a lightning monitoring failure.
    raw['common_list'] = _captured_live_payload()['common_list']
    raw['piezoRain'] = '--'
    after = poll()
    assert after['ERR'] == 0 and after['TIME'] >= wh57['TIME']
    for driver, (value, _) in EXPECTED_WS90_EXTRAS.items():
        assert ws90.getDriver(driver) == value


@pytest.mark.parametrize('item,value,unit,driver,expected', [
    ('3', '19.6', 'C', 'GV0', (19.6, 4)),
    ('0x03', '-4.3', 'C', 'DEWPT', (-4.3, 4)),
    ('0x0C', '12.25 km/h', None, 'GUST', (12.25, 32)),
    ('0x19', '7.25 m/s', None, 'GV2', (7.25, 40)),
    ('0x15', '8.37 W/m²', None, 'SOLRAD', (8.37, 74)),
    ('0x15', '8.37 W/m^2', None, 'SOLRAD', (8.37, 74)),
    ('0x05', '0.007 kPa', None, 'GV1', (0.007, 31)),
    ('0x17', 0, None, 'UV', (0.0, 71)),
    ('0x6D', '360°', None, 'GV3', (360.0, None)),
])
def test_extra_ws90_units(item, value, unit, driver, expected):
    raw = _captured_live_payload()
    raw['common_list'].append({'id': item, 'val': value, 'unit': unit})
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(raw))
    assert node.set[driver] == expected


@pytest.mark.parametrize('item,driver', [
    ('0x0D', 'GV4'), ('0x7C', 'GV5'), ('0x10', 'PRECIP'),
    ('0x11', 'GV6'), ('0x12', 'GV7'), ('0x13', 'GV8'),
])
def test_piezo_rain_metric_units_and_zero_resets(item, driver):
    raw = _captured_live_payload()
    raw['piezoRain'] = [{'id': item, 'val': '12.34 mm'}]
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(raw))
    assert node.set[driver] == (12.34, 82)
    # Totals are gateway totals, not plugin accumulators.
    raw['piezoRain'][0]['val'] = '0.00 mm'
    en.EcowittWS90.update(node, en.normalize(raw))
    assert node.set[driver] == (0.0, 82)


@pytest.mark.parametrize('unit,uom', [
    ('mm/Hr', 46), ('mm/h', 46), ('in/Hr', 24), ('in/h', 24),
])
def test_piezo_rain_rate_units(unit, uom):
    raw = _captured_live_payload()
    raw['piezoRain'] = [{'id': '0x0E', 'val': f'3.25 {unit}'}]
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(raw))
    assert node.set['RAINRT'] == (3.25, uom)


@pytest.mark.parametrize('section,item,val,unit,driver', [
    ('common_list', '3', '--', 'F', 'GV0'),
    ('common_list', '3', '65 F', 'C', 'GV0'),
    ('common_list', '3', '65', [], 'GV0'),
    ('common_list', '5', '70 F', None, 'GV1'),
    ('common_list', '5', '-1 kPa', None, 'GV1'),
    ('common_list', '0x03', '10', None, 'DEWPT'),
    ('common_list', '0x0C', '-1 mph', None, 'GUST'),
    ('common_list', '0x19', '10 rpm', None, 'GV2'),
    ('common_list', '0x15', '100 lux', None, 'SOLRAD'),
    ('common_list', '0x17', '16', None, 'UV'),
    ('common_list', '0x17', '1.5', None, 'UV'),
    ('common_list', '0x17', True, None, 'UV'),
    ('common_list', '0x6D', '361', None, 'GV3'),
    ('common_list', '0x6D', '180 mph', None, 'GV3'),
    ('piezoRain', '0x0D', '-1 in', None, 'GV4'),
    ('piezoRain', '0x0E', '12 mm', None, 'RAINRT'),
    ('piezoRain', '0x7C', '--', None, 'GV5'),
    ('piezoRain', '0x10', 'NaN', None, 'PRECIP'),
    ('piezoRain', '0x11', '1', None, 'GV6'),
    ('piezoRain', '0x12', '1 mph', None, 'GV7'),
    ('piezoRain', '0x13', '1 mm/Hr', None, 'GV8'),
])
def test_bad_ws90_optional_measurements_preserve_last_value(section, item, val, unit, driver):
    raw = _complete_ws90_payload()
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(raw))
    previous = node.set[driver]
    raw = _captured_live_payload()
    raw.setdefault(section, []).append({'id': item, 'val': val, 'unit': unit})
    en.EcowittWS90.update(node, en.normalize(raw))
    assert node.set[driver] == previous
    assert node.set['ST'] == (1, None)


def test_rain_sections_never_mixed():
    raw = _captured_live_payload()
    raw['rain'] = [{'id': '0x10', 'val': '99 in'}]
    raw['common_list'].append({'id': '0x10', 'val': '99 in'})
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(raw))
    assert 'PRECIP' not in node.set
    raw['piezoRain'] = [{'id': '0x10', 'val': '0.10 in'}]
    en.EcowittWS90.update(node, en.normalize(raw))
    assert node.set['PRECIP'] == (0.10, 105)


def test_full_weather_simulation():
    reset()
    node = FakeNode(en.EcowittWS90)
    en.EcowittWS90.update(node, en.normalize(en.sim_livedata()))
    assert all(driver in node.set for driver in EXPECTED_WS90_EXTRAS)
    assert node.set['GV1'] == (1.231, 31)
    assert node.set['RAINRT'] == (0.0, 24)


def test_extra_weather_profile_precision_and_uoms():
    from pathlib import Path
    profile = json.loads((Path(__file__).parent.parent / 'profile.json').read_text())
    ranges = {entry['id']: entry['ranges'] for entry in profile['editors']}
    assert ranges['ecw_vpd'][0]['prec'] == 3
    assert ranges['ecw_solar'][0]['prec'] == 2
    assert ranges['ecw_uv'][0]['prec'] == 0
    assert {r['uom'] for r in ranges['ecw_rain']} == {'105', '82'}
    assert {r['uom'] for r in ranges['ecw_rainrate']} == {'24', '46'}
    ws = next(n for n in profile['nodedefs'] if n['id'] == en.EcowittWS90.id)
    assert len(ws['properties']) == 22
    assert len({p['id'] for p in ws['properties']}) == 22


@pytest.mark.parametrize('minimum', [1, 2, 3, 4])
def test_configurable_signal_threshold_boundaries(minimum, live_monitor, monkeypatch):
    poly, _, sensors, poll = live_monitor
    # Keep the fixture's polls deterministic; do not start an actual refresh thread.
    monkeypatch.setattr(en.threading, 'Thread', lambda **kwargs: type(
        'NoThread', (), {'start': lambda self: None})())
    en.configure(poly, 'ctl', {'gateway_host': 'gateway', 'simulation': 'false',
                              'lightning_min_signal': str(minimum)})
    for grade in (minimum, 4):
        sensors[1]['signal'] = str(grade)
        poll(0)
        state = poll(60)
        assert state['ERR'] == 0 and state['TIME'] > 0
        assert en.LIVE_NOTICE_KEY not in poly.Notices
    for grade in (str(minimum - 1), '0', '--'):
        sensors[1]['signal'] = grade
        state = poll()
        assert state['ERR'] == 1 and state['TIME'] == 0
        assert state['ST'] == (1 if grade not in ('0', '--') else 0)
        assert state['PULSCNT'] == 1 and state['DISTANC'] == 3.7
        assert en.LIVE_NOTICE_KEY in poly.Notices
        sensors[1]['signal'] = str(minimum)
        assert poll()['ERR'] == 1
        assert poll(60)['ERR'] == 0


@pytest.mark.parametrize('value', ['0', '5', '-1', '2.5', '2.0', 'foo', '', None, True])
def test_invalid_threshold_fails_closed_preserving_weather(value, live_monitor, monkeypatch):
    poly, _, _, poll = live_monitor
    poll(0)
    assert poll(60)['ERR'] == 0
    monkeypatch.setattr(en.threading, 'Thread', lambda **kwargs: type(
        'NoThread', (), {'start': lambda self: None})())
    assert en.configure(poly, 'ctl', {'gateway_host': 'gateway', 'simulation': 'false',
                                     'lightning_min_signal': value})
    wh57 = en._S['nodes']['wh57']
    assert wh57.getDriver('ERR') == 1 and wh57.getDriver('TIME') == 0
    assert en._S['lightning_min_signal'] is None
    assert en.CONFIG_NOTICE_KEY in poly.Notices
    state = poll(60)
    assert state['ST'] == 1 and state['ERR'] == 1 and state['TIME'] == 0
    assert state['RFSS'] == 4 and state['PULSCNT'] == 1
    assert en._S['nodes']['ws90'].getDriver('ST') == 1
    assert en._S['nodes']['gw'].getDriver('ST') == 1


def test_signal_threshold_change_resets_only_monitoring(live_monitor, monkeypatch):
    poly, _, _, poll = live_monitor
    poll(0)
    state = poll(60)
    assert state['ERR'] == 0
    history = en._S['lightning_history']
    old_ts = history['last_strike_ts']
    old_count = history['last_strike_count']
    old_dist = history['last_strike_distance']
    monkeypatch.setattr(en.threading, 'Thread', lambda **kwargs: type(
        'NoThread', (), {'start': lambda self: None})())
    params = {'gateway_host': 'gateway', 'simulation': 'false',
              'lightning_min_signal': '2'}
    assert en.configure(poly, 'ctl', params)
    assert en._S['monitor_window'] is None
    assert en._S['lightning_history'] is history
    assert history['last_strike_ts'] == old_ts
    assert history['last_strike_count'] == old_count
    assert history['last_strike_distance'] == old_dist
    wh57 = en._S['nodes']['wh57']
    assert wh57.getDriver('ERR') == 1 and wh57.getDriver('TIME') == 0
    assert wh57.getDriver('ST') == 1
    assert en._S['nodes']['ws90'].getDriver('ST') == 1
    assert en._S['persist_ok']
    assert poll(0)['ERR'] == 1
    assert poll(60)['ERR'] == 0
    # Saving the same threshold doesn't reset continuity.
    assert not en.configure(poly, 'ctl', params)
    assert poll()['ERR'] == 0
    # Removing the custom setting restores the documented default.
    params.pop('lightning_min_signal')
    assert en.configure(poly, 'ctl', params)
    assert en._S['lightning_min_signal'] == 4
    assert en._S['monitor_window'] is None
    assert poll(0)['ERR'] == 1
    assert poll(60)['ERR'] == 0


# IoX can miss initial status updates while Polyglot's Node caches the values.
# Exercise the real udi_interface Node.setDriver/reportDriver path, not merely
# the FakeNode driver dictionary.
def test_live_wh57_resends_unchanged_status_after_missed_startup_reports(live_monitor, monkeypatch):
    poly, _, _, poll = live_monitor
    observed = {'ST': '0', 'BATLVL': '-1', 'RFSS': '-1'}
    dropped = True
    old_send = poly.send

    def send(message, topic):
        old_send(message, topic)
        if topic != 'status':
            return
        for driver in message.get('set', []):
            if driver.get('address') == 'wh57' and driver['driver'] in observed:
                if not dropped:
                    observed[driver['driver']] = str(driver['value'])

    monkeypatch.setattr(poly, 'send', send)
    initial = poll(0)
    assert initial['ST'] == 1 and initial['BATLVL'] == 5 and initial['RFSS'] == 4
    assert observed == {'ST': '0', 'BATLVL': '-1', 'RFSS': '-1'}
    dropped = False
    poly.messages.clear()
    state = poll(60)
    assert state['ERR'] == 0 and state['TIME'] > 0
    assert observed == {'ST': '1', 'BATLVL': '5', 'RFSS': '4'}
    # No duplicate count or distance event is introduced.
    reports = [(d['address'], d['driver'], d['value'])
               for message, topic in poly.messages if topic == 'status'
               for d in message.get('set', [])]
    assert not any(addr == 'wh57' and driver in ('PULSCNT', 'DISTANC')
                   for addr, driver, _ in reports)
    assert not any(addr == 'ws90' and driver in ('ST', 'BATLVL', 'RFSS')
                   for addr, driver, _ in reports)


@pytest.mark.parametrize('grade,expected_status,expected_signal', [
    ('0', '0', '0'), ('--', '0', '-1'), ('1', '1', '1'), ('4', '1', '4'),
])
def test_wh57_repeats_live_status_on_stable_good_and_bad_signal(
        live_monitor, grade, expected_status, expected_signal):
    poly, _, sensors, poll = live_monitor
    sensors[1]['signal'] = grade
    poll(0)
    poll(60)
    poly.messages.clear()
    state = poll()
    reports = {d['driver']: str(d['value'])
               for message, topic in poly.messages if topic == 'status'
               for d in message.get('set', []) if d['address'] == 'wh57'}
    assert reports['ST'] == expected_status
    assert reports['RFSS'] == expected_signal
    assert reports['BATLVL'] == '5'
    assert state['TIME'] == (0.02 if grade == '4' else 0)
    assert state['ERR'] == (0 if grade == '4' else 1)
    # Valid, unchanged ERR is not forced; existing program triggers unchanged.
    if grade == '4':
        assert 'ERR' not in reports
