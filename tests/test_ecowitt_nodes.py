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


def reset():
    en._S.update(host='', simulate=True, started=False, nodes={}, tick=0,
                 sim_strike={'count': 0, 'distance': None, 'ts': None},
                 warned=set(), logged_raw=False, net_fail=0)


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
    assert node.set['LTNG_COUNT'][0] == 0
    assert 'DISTANC' not in node.set
    assert 'DUR' not in node.set


def test_wh57_with_strike():
    reset()
    en.inject_sim_strike(datetime.now(timezone.utc) - timedelta(hours=1))
    node = FakeNode(en.EcowittWH57)
    en.EcowittWH57.update(node, en.normalize(en.sim_livedata()))
    assert node.set['LTNG_COUNT'][0] == 1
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
    assert {'DISTANC', 'DUR'} <= wh57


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


def test_configure_false_without_host_stays_simulated_and_warns():
    reset()
    poly = FakePoly()
    en.configure(poly, 'ctl', {'gateway_host': '', 'simulation': 'false'})
    assert en.is_simulating()
    assert en.CONFIG_NOTICE_KEY in poly.Notices
    assert en.SIM_NOTICE_KEY in poly.Notices
    reset()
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

    # Simulate the WH57 disappearing from the gateway.
    en.EcowittWH57.update(node, en.normalize({}))

    assert node.set['ST'][0] == 0
    assert node.set['ERR'][0] == 1

    # Verify that previous lightning readings are preserved.
    for driver in ('LTNG_COUNT', 'DISTANC', 'DUR'):
        assert node.set[driver] == previous[driver]

    # Simulate the WH57 returning online.
    en.EcowittWH57.update(node, readings)

    assert node.set['ST'][0] == 1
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

        # Introduce invalid lightning data.
        bad_readings = readings.copy()
        bad_readings.update(invalid_data)

        en.EcowittWH57.update(node, bad_readings)

        # Sensor remains online, but monitoring is invalid.
        assert node.set['ST'][0] == 1
        assert node.set['ERR'][0] == 1, invalid_data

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