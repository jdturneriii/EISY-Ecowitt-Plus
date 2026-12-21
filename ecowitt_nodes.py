"""Ecowitt Plus: local Ecowitt gateway client, simulation harness and device nodes.

Talks to a GW1100-class gateway over its local HTTP/JSON interface
(GET http://<host>/get_livedata_info). Until hardware is connected the plugin
runs against a deterministic simulation.

The local JSON format is based on captures from a GW1100B (firmware 2.4.6).
Lightning timestamps are local to the gateway; sensor communication status
is read separately because livedata can retain old lightning measurements.

Every class in this module must be a device Node (the generator requires it),
so the client and simulation are plain functions with module-level state.

Property ids: IoX loads programs at boot before a plugin starts, so standard ids
(CLITEMP, CLIHUM, SPEED, WINDDIR, DISTANC, DUR) are used wherever one fits.
"""

import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import udi_interface
from udi_interface import Node

LOGGER = udi_interface.LOGGER

TIMEOUT = 10
# Monitoring policy for the 30-second short poll.
MAX_MONITOR_GAP = 90.0
MAX_CLOCK_DRIFT = 5.0
LIVEDATA_PATH = '/get_livedata_info'
SENSORS_PATH = '/get_sensors_info?page=1'
DEVICE_PATH = '/get_device_info'
MAX_GATEWAY_CLOCK_SKEW = 120.0
DEFAULT_LIGHTNING_MIN_SIGNAL = 4
LIVE_NOTICE_KEY = 'ecowitt_live'
NO_STRIKE_DATE = '--/--/---- --:--:--'
NOTICE_KEY = 'ecowitt'
CONFIG_NOTICE_KEY = 'ecowitt_config'
SIM_NOTICE_KEY = 'ecowitt_sim'

# Lightning history persistence
PERSIST_NOTICE_KEY = 'ecowitt_persist'
PERSIST_SCHEMA_VERSION = 1
PERSIST_LIVE_FILE = 'lightning_live.json'
PERSIST_SIM_FILE = 'lightning_simulation.json'

# unit string reported by the gateway (lower case, degree sign/spaces removed) -> UOM id
UNIT_TABLES = {
    'temp': {'f': 17, 'c': 4},
    'speed': {'mph': 48, 'km/h': 32, 'kph': 32, 'kmh': 32, 'm/s': 40, 'mps': 40},
    'dist': {'km': 83, 'mi': 116, 'mile': 116, 'miles': 116},
    'press': {'inhg': 23, 'hpa': 118, 'mb': 117, 'mbar': 117,
              'kpa': 31, 'mmhg': 127},
    'vpd': {'kpa': 31},
    'solar': {'w/m2': 74, 'w/m²': 74, 'w/m^2': 74},
    'uvi': {'': 71, 'index': 71, 'uvi': 71, 'uvindex': 71},
    'rain': {'in': 105, 'mm': 82},
    'rainrate': {'in/hr': 24, 'in/h': 24, 'in/hour': 24,
                 'mm/hr': 46, 'mm/h': 46, 'mm/hour': 46},
}

# common_list item id (lower case) -> reading key (confirmed on GW1100B).
ITEM_IDS = {'0x02': 'temp', '0x07': 'hum', '0x0a': 'wdir', '0x0b': 'wspeed'}

# Extra WS90 fields are optional and do not affect the existing sensor
# availability rule. Bare decimal IDs "3" and "5" are distinct from hex IDs.
WS90_EXTRA_ITEMS = {
    '3': ('feels_like', 'temp'),
    '5': ('vpd', 'vpd'), '0x05': ('vpd', 'vpd'),
    '0x03': ('dewpoint', 'temp'),
    '0x0c': ('gust', 'speed'),
    '0x19': ('max_wind', 'speed'),
    '0x15': ('solar', 'solar'),
    '0x17': ('uvi', 'uvi'),
    '0x6d': ('avg_dir', 'dir'),
}

# Only consume the WS90 piezo section, never combine with a tipping bucket.
# 0x7C is the 24-hour-total candidate from the captured payload/UI ordering;
# compare with a nonzero live rain sample to verify that firmware mapping.
WS90_RAIN_ITEMS = {
    '0x0d': ('rain_event', 'rain'),
    '0x0e': ('rain_rate', 'rainrate'),
    '0x7c': ('rain_24h', 'rain'),
    '0x10': ('rain_day', 'rain'),
    '0x11': ('rain_week', 'rain'),
    '0x12': ('rain_month', 'rain'),
    '0x13': ('rain_year', 'rain'),
}


# Simulated strike distances (km), cycled by each Simulate Lightning Strike press.
SIM_STRIKE_DISTANCES = (5, 12, 20, 8)

_S = {
    'host': '',
    'simulate': True,
    'started': False,
    'nodes': {},
    'tick': 0,
    'sim_strike': {'count': 0, 'distance': None, 'ts': None},
    'warned': set(),
    'logged_raw': False,
    'net_fail': 0,
    'persist_dir': None,
    'lightning_history': None,
    'persist_ok': False,
    'history_dirty': False,
    'pending_strike': None,
    'monitor_window': None,
    'simulation_validity': False,
    'lightning_min_signal': DEFAULT_LIGHTNING_MIN_SIGNAL,
    'live_display_initialized': False,
    'refresh_lock': threading.Lock(),
}

# A network or response problem (built-in type: every class here must be a Node).
NetError = ConnectionError


# --------------------------------------------------------------------------
# small pure helpers
# --------------------------------------------------------------------------

def _new_lightning_history():
    """Return an empty lightning history with no assumed monitoring validity."""
    return {
        'schema_version': PERSIST_SCHEMA_VERSION,
        'gateway_host': None,
        'last_strike_ts': None,
        'last_strike_distance': None,
        'last_strike_distance_uom': None,
        'last_strike_count': None,
        'last_successful_monitor_ts': None,
        'continuous_monitoring_since_ts': None,
    }

def _lightning_history_path(simulate):
    """Return the history file path for the requested operating mode."""
    persist_dir = _S['persist_dir']

    if not persist_dir:
        return None

    filename = PERSIST_SIM_FILE if simulate else PERSIST_LIVE_FILE
    return os.path.join(persist_dir, filename)

def _atomic_write_json(path, data):
    """Write JSON safely without overwriting an existing file in place."""
    directory = os.path.dirname(os.path.abspath(path))
    temp_path = None

    try:
        os.makedirs(directory, exist_ok=True)

        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=directory,
            prefix='.lightning_',
            suffix='.tmp',
            delete=False,
        ) as temp_file:
            temp_path = temp_file.name
            json.dump(data, temp_file, indent=2, allow_nan=False)
            temp_file.write('\n')
            temp_file.flush()
            os.fsync(temp_file.fileno())

        os.replace(temp_path, path)
        temp_path = None
        return True

    except (OSError, ValueError, TypeError) as ex:
        LOGGER.error('Could not save lightning history: %s', ex)
        return False

    finally:
        if temp_path is not None:
            try:
                os.remove(temp_path)
            except OSError as ex:
                LOGGER.warning(
                    'Could not remove temporary history file: %s', ex
                )

def _read_lightning_history(path):
    """Read saved lightning history without assuming it is valid."""
    if not path:
        return None

    try:
        with open(path, 'r', encoding='utf-8') as history_file:
            data = json.load(history_file)

        if not isinstance(data, dict):
            LOGGER.warning('Lightning history is not a JSON object')
            return None

        return data

    except FileNotFoundError:
        LOGGER.info('No saved lightning history found: %s', path)
        return None

    except (OSError, ValueError) as ex:
        LOGGER.error('Could not read lightning history: %s', ex)
        return None

def _validate_lightning_history(data, simulate, host, now=None):
    """Validate saved history structure, timestamps and gateway association."""
    if not isinstance(data, dict):
        return False

    expected = _new_lightning_history()

    if not expected.keys() <= data.keys():
        return False

    version = data['schema_version']
    if type(version) is not int or version != PERSIST_SCHEMA_VERSION:
        return False

    expected_host = None if simulate else host

    if not simulate and not host:
        return False

    if data['gateway_host'] != expected_host:
        return False

    now_ts = (now or datetime.now(timezone.utc)).timestamp()

    # Validate timestamps.
    for field in (
        'last_strike_ts',
        'last_successful_monitor_ts',
        'continuous_monitoring_since_ts',
    ):
        value = data[field]

        if value is not None:
            if type(value) not in (int, float):
                return False

            if abs(value) > now_ts or not math.isfinite(value):
                return False

            if value <= 0 or value > now_ts:
                return False

    # Validate lightning strike count.
    count = data['last_strike_count']

    if count is not None:
        if type(count) is not int or count < 0:
            return False

    # Validate distance and its unit.
    distance = data['last_strike_distance']
    uom = data['last_strike_distance_uom']

    if distance is None:
        if uom is not None:
            return False
    else:
        if type(distance) not in (int, float):
            return False

        if _num(distance) is None or distance < 0:
            return False

        if type(uom) is not int or uom not in (83, 116):
            return False

    # Validate monitoring chronology.
    last_monitor = data['last_successful_monitor_ts']
    continuous_since = data['continuous_monitoring_since_ts']

    if continuous_since is not None:
        if last_monitor is None or continuous_since > last_monitor:
            return False

    return True

def _initialize_lightning_history(simulate, host):
    """Load the appropriate history without assuming monitoring continuity."""
    _S['persist_ok'] = False
    _S['lightning_history'] = None
    _S['monitor_window'] = None

    path = _lightning_history_path(simulate)

    if not path:
        LOGGER.error('Lightning persistence directory is not configured')
        return False

    if not simulate and not host:
        LOGGER.error('Cannot initialize live history without a gateway host')
        return False

    if os.path.exists(path):
        history = _read_lightning_history(path)

        if not _validate_lightning_history(history, simulate, host):
            LOGGER.error('Saved lightning history is invalid: %s', path)
            return False

        LOGGER.info('Loaded lightning history from %s', path)

    else:
        history = _new_lightning_history()
        history['gateway_host'] = None if simulate else host
        LOGGER.info('Creating new lightning history: %s', path)

    # Recover a pending observation only within the same operating context.
    pending = _S['pending_strike']
    if pending is not None:
        if not _validate_lightning_history(pending, simulate, host):
            return False
        if (history['last_strike_ts'] or 0) <= (pending['last_strike_ts'] or 0):
            history = pending.copy()

    # A restart cannot establish uninterrupted monitoring.
    history['continuous_monitoring_since_ts'] = None

    _S['lightning_history'] = history

    if not _atomic_write_json(path, history):
        return False

    _S['persist_ok'] = True
    _S['history_dirty'] = False
    _S['pending_strike'] = None
    if simulate and history['last_strike_ts'] is not None and _S['sim_strike']['ts'] is None:
        distance = history['last_strike_distance']
        if distance is not None and history['last_strike_distance_uom'] == 116:
            distance *= 1.609344
        _S['sim_strike'].update(count=history['last_strike_count'] or 0,
                                ts=history['last_strike_ts'], distance=distance)
    return True

def _num(value):
    """Return value as a finite float, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number != number or number in (float('inf'), float('-inf')):
        return None
    return number


def _norm_unit(unit):
    if unit is None:
        return ''
    text = str(unit).strip().lower()
    for junk in ('\u00b0', 'deg', ' '):
        text = text.replace(junk, '')
    return text


def _warn_once(key, message, *args):
    if key in _S['warned']:
        return
    _S['warned'].add(key)
    LOGGER.warning(message, *args)


def uom_for(kind, unit):
    """UOM id for a reading of this kind in the given unit, or None (keep default)."""
    table = UNIT_TABLES.get(kind)
    if not table:
        return None
    key = _norm_unit(unit)
    if key in table:
        return table[key]
    if key:
        _warn_once(('unit', kind, key), 'Unknown %s unit %r from Ecowitt gateway; ignoring measurement', kind, unit)
    return None


def parse_reading(text):
    """'5.4 mph' -> (5.4, 'mph'); '55%' -> (55.0, '%'); '--' / None -> (None, '')."""
    if text is None or isinstance(text, bool):
        return None, ''
    if isinstance(text, (int, float)):
        return _num(text), ''
    match = re.match(r'^\s*(-?\d+(?:\.\d+)?)\s*(.*)$', str(text))
    if not match:
        return None, ''
    return _num(match.group(1)), match.group(2).strip()

def _normalize_epoch(stamp, now=None):
    """Return a valid Unix timestamp in seconds, or None."""
    value = _num(stamp)

    if value is None or value <= 0:
        return None

    # Convert milliseconds to seconds.
    if value > 1e11:
        value /= 1000.0

    now_ts = (now or datetime.now(timezone.utc)).timestamp()

    # Reject timestamps in the future.
    if value > now_ts:
        return None

    return value


def hours_since_epoch(stamp, now=None):
    """Elapsed hours since a Unix timestamp, truncated to 2 decimals, or None."""
    now = now or datetime.now(timezone.utc)
    value = _normalize_epoch(stamp, now)

    if value is None:
        return None

    # Truncate rather than round to prevent premature restart.
    elapsed_seconds = now.timestamp() - value
    return int(elapsed_seconds / 36) / 100.0


def _record_lightning_observation(history, readings, now=None):
    """Record a valid lightning observation without erasing newer history."""
    if not isinstance(history, dict):
        return False

    if not readings.get('has_wh57'):
        return False

    now = now or datetime.now(timezone.utc)

    count = readings.get('strike_count')

    if type(count) is not int or count < 0:
        return False

    raw_stamp = readings.get('strike_ts')
    stamp = _normalize_epoch(raw_stamp, now)

    if stamp is None:
        # Accept an initial no-strike observation.
        if (
            raw_stamp is None
            and not readings.get('strike_timestamp_invalid', False)
            and count == 0
            and history['last_strike_ts'] is None
            and history['last_strike_count'] in (None, 0)
            and readings.get('strike_dist') is None
        ):
            history['last_strike_count'] = 0
            return True

        return False

    previous_stamp = history['last_strike_ts']
    previous_count = history['last_strike_count']

    # Reject observations older than the saved strike.
    if previous_stamp is not None and stamp < previous_stamp:
        return False

    # Reject count increases without a newer strike timestamp.
    if (
        previous_stamp is not None
        and stamp == previous_stamp
        and previous_count is not None
        and count > previous_count
    ):
        return False

    # Record a newly detected strike.
    if previous_stamp is None or stamp > previous_stamp:
        distance = None
        distance_uom = None

        reading = readings.get('strike_dist')

        if isinstance(reading, (tuple, list)) and len(reading) == 2:
            value, unit = reading

            if (
                type(value) in (int, float)
                and _num(value) is not None
                and value >= 0
            ):
                uom = uom_for('dist', unit)

                if uom in (83, 116):
                    distance = value
                    distance_uom = uom

        history['last_strike_ts'] = stamp
        history['last_strike_distance'] = distance
        history['last_strike_distance_uom'] = distance_uom

    # Record the current count, allowing daily count resets.
    history['last_strike_count'] = count

    return True

def _save_lightning_observation(readings, now=None):
    """Validate and persist a lightning observation when history changes."""
    if not _S['persist_ok']:
        _retain_pending_observation(readings, now)
        return False

    history = _S['lightning_history']

    if not isinstance(history, dict):
        return False

    now = now or datetime.now(timezone.utc)

    # Work on a copy to protect the committed history.
    candidate = history.copy()

    if not _record_lightning_observation(candidate, readings, now):
        return False

    simulate = is_simulating()
    host = _S['host']

    if not _validate_lightning_history(candidate, simulate, host, now):
        return False

    # Avoid unnecessary disk writes.
    if candidate == history and not _S['history_dirty']:
        return True

    path = _lightning_history_path(simulate)
    # Stage evidence before any write, including writes that raise.
    _S['pending_strike'] = candidate.copy()
    _S['pending_strike']['continuous_monitoring_since_ts'] = None
    if not path:
        _S['persist_ok'] = False
        return False
    try:
        saved = _atomic_write_json(path, candidate)
    except Exception:
        _S['persist_ok'] = False
        raise
    if not saved:
        _S['persist_ok'] = False
        return False
    _S['lightning_history'] = candidate
    _S['history_dirty'] = False
    _S['pending_strike'] = None
    return True

def _retain_pending_observation(readings, now=None):
    """Keep valid strike evidence in RAM even if history cannot be loaded."""
    # Retain newer evidence even during a prolonged storage outage.
    base = _S['pending_strike'] or _S['lightning_history']
    if not isinstance(base, dict):
        base = _new_lightning_history()
        base['gateway_host'] = None if is_simulating() else _S['host']
    candidate = base.copy()
    if (_record_lightning_observation(candidate, readings, now)
            and _validate_lightning_history(candidate, is_simulating(), _S['host'], now)):
        candidate['continuous_monitoring_since_ts'] = None
        _S['pending_strike'] = candidate

def _dv(driver, uom, name):
    return {'driver': driver, 'value': 0, 'uom': uom, 'name': name}


# --------------------------------------------------------------------------
# simulation harness
# --------------------------------------------------------------------------

def is_simulating():
    return bool(_S['simulate'])

def inject_sim_strike(now=None):
    """Add one fake lightning strike. Returns False when not simulating."""
    with _S['refresh_lock']:
        if not is_simulating():
            return False

        strike = _S['sim_strike']

        strike['distance'] = SIM_STRIKE_DISTANCES[
            strike['count'] % len(SIM_STRIKE_DISTANCES)
        ]

        strike['count'] += 1
        strike['ts'] = int(
            (now or datetime.now(timezone.utc)).timestamp()
        )

        LOGGER.info(
            'Simulated lightning strike #%d at %s km',
            strike['count'],
            strike['distance']
        )

        return True

def sim_livedata():
    """Deterministic fake /get_livedata_info reply with Unix timestamps."""
    t = _S['tick']
    temp = round(60 + 15 * math.sin(t / 30.0), 1)
    hum = int(55 + 20 * math.cos(t / 40.0))
    wdir = (t * 7) % 360
    wspeed = round(max(0.0, 6 + 5 * math.sin(t / 7.0)), 1)
    strike = _S['sim_strike']
    has_strike = strike['ts'] is not None
    return {
        'wh25': [{
            'intemp': '69.1', 'unit': 'F', 'inhumi': '52%',
            'abs': '28.93 inHg', 'rel': '29.91 inHg',
        }],
        'common_list': [
            {'id': '0x02', 'val': str(temp), 'unit': 'F'},
            {'id': '0x07', 'val': '%d%%' % hum},
            {'id': '0x0A', 'val': str(wdir)},
            {'id': '0x0B', 'val': '%s mph' % wspeed},
            {'id': '3', 'val': str(temp), 'unit': 'F'},
            {'id': '5', 'val': '1.231 kPa'},
            {'id': '0x03', 'val': '45.9', 'unit': 'F'},
            {'id': '0x0C', 'val': '%s mph' % (wspeed + 2)},
            {'id': '0x19', 'val': '19.25 mph'},
            {'id': '0x15', 'val': '8.37 W/m2'},
            {'id': '0x17', 'val': '1'},
            {'id': '0x6D', 'val': str((wdir + 45) % 360)},
        ],
        'piezoRain': [
            {'id': 'srain_piezo', 'val': '0'},
            {'id': '0x0D', 'val': '0.12 in'},
            {'id': '0x0E', 'val': '0.00 in/Hr'},
            {'id': '0x7C', 'val': '0.24 in'},
            {'id': '0x10', 'val': '0.10 in'},
            {'id': '0x11', 'val': '0.75 in'},
            {'id': '0x12', 'val': '2.34 in'},
            {'id': '0x13', 'val': '15.67 in', 'battery': '5'},
        ],
        'lightning': [{
            'distance': ('%s km' % strike['distance']) if has_strike and strike['distance'] is not None else '--',
            'timestamp': str(strike['ts']) if has_strike else '--',
            'count': str(strike['count']),
        }],
    }


# --------------------------------------------------------------------------
# gateway client and parser
# --------------------------------------------------------------------------

def _fetch_json(host, path, expected_type):
    """Read one gateway endpoint and verify its top-level JSON type."""
    url = 'http://%s%s' % (host, path)
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:
            body = resp.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError, ValueError) as ex:
        raise NetError('request to %s failed: %s' % (url, ex))
    try:
        data = json.loads(body)
    except ValueError as ex:
        raise NetError('bad JSON from %s: %s' % (url, ex))
    if not isinstance(data, expected_type):
        raise NetError('unexpected reply type from %s' % url)
    return data


def fetch_livedata(host):
    return _fetch_json(host, LIVEDATA_PATH, dict)


def fetch_sensors(host):
    return _fetch_json(host, SENSORS_PATH, list)


def fetch_device_info(host):
    return _fetch_json(host, DEVICE_PATH, dict)


def _local_epoch(value, fmt, zone):
    """Convert an unambiguous gateway-local time to UTC epoch seconds."""
    if not isinstance(value, str) or zone is None:
        return None
    try:
        local = datetime.strptime(value, fmt)
        # Reject nonexistent or ambiguous local times during DST transitions.
        candidates = set()
        for fold in (0, 1):
            aware = local.replace(tzinfo=zone, fold=fold)
            stamp = aware.timestamp()
            if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) == local:
                candidates.add(stamp)
        return candidates.pop() if len(candidates) == 1 else None
    except (ValueError, OverflowError, OSError):
        return None


def _gateway_zone(device, now):
    """Use the gateway's named timezone; reject an untrustworthy clock."""
    name = device.get('tz_name')
    if not isinstance(name, str) or not name:
        return None
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    stamp = _local_epoch(device.get('date'), '%Y-%m-%dT%H:%M', zone)
    if stamp is None or abs(now.timestamp() - stamp) > MAX_GATEWAY_CLOCK_SKEW:
        return None
    return zone


def _registered_sensor(sensors, image, type_id):
    """Find exactly one registered sensor of the expected model."""
    if not isinstance(sensors, list):
        return None
    matches = [s for s in sensors if isinstance(s, dict)
               and s.get('img') == image and str(s.get('type')) == type_id]
    if len(matches) != 1:
        return None
    sensor = matches[0]
    sensor_id = str(sensor.get('id', '')).upper()
    if (not re.fullmatch(r'[0-9A-F]+', sensor_id)
            or sensor_id in ('0', 'FFFFFFFF', 'FFFFFFFE')
            or str(sensor.get('idst')) != '1'):
        return None
    return sensor


def _sensor_levels(sensors, image, type_id):
    """Parse the native RF grade and battery code, without percent conversion."""
    sensor = _registered_sensor(sensors, image, type_id)
    if sensor is None:
        return None, None
    signal = _parse_count(sensor.get('signal'))
    battery = _parse_count(sensor.get('batt'))
    return (signal if signal in (0, 1, 2, 3, 4) else None,
            battery if battery in (0, 1, 2, 3, 4, 5, 6) else None)


def _wh57_signal(sensors):
    """Return 0–4 for a registered WH57, or None for unavailable status."""
    return _sensor_levels(sensors, 'wh57', '26')[0]


def _normalize_live(raw, sensors, device, now=None):
    """Translate the captured local HTTP payload, independently of RF status."""
    now = now or datetime.now(timezone.utc)
    readings = normalize(raw)
    readings['ws90_signal'], readings['ws90_battery'] = _sensor_levels(
        sensors, 'wh90', '48')
    readings['wh57_signal'], readings['wh57_battery'] = _sensor_levels(
        sensors, 'wh57', '26')
    # The same native signal grade still drives the existing monitoring checks.
    readings['live_signal'] = readings['wh57_signal']
    zone = _gateway_zone(device, now)
    readings['live_clock_ok'] = zone is not None
    lightning = raw.get('lightning')
    if isinstance(lightning, list):
        lightning = lightning[0] if len(lightning) == 1 else None
    if not isinstance(lightning, dict):
        readings.update(has_wh57=False, strike_count=None,
                        strike_dist=None, strike_ts=None,
                        strike_timestamp_invalid=True)
        return readings
    date, timestamp = lightning.get('date'), lightning.get('timestamp')
    # Live firmware uses two local-time representations of the same strike.
    # Numeric Unix epochs remain supported in simulation, not assumed here.
    first = _local_epoch(date, '%Y-%m-%dT%H:%M:%S', zone)
    second = _local_epoch(timestamp, '%m/%d/%Y %H:%M:%S', zone)
    stamp = first if first is not None and first == second else None
    no_strike = date == timestamp == NO_STRIKE_DATE
    readings['strike_ts'] = _normalize_epoch(stamp, now)
    readings['strike_timestamp_invalid'] = (
        readings['strike_ts'] is None and not no_strike
    )
    return readings


def _signal_meets_minimum(signal):
    """Require a registered, positive native signal grade meeting policy."""
    minimum = _S['lightning_min_signal']
    return (type(minimum) is int and minimum in (1, 2, 3, 4)
            and type(signal) is int and signal in (1, 2, 3, 4)
            and signal >= minimum)


def _read_live_status(poly, raw):
    """Read auxiliary endpoints independently; weather survives either failure."""
    sensors, device = [], {}
    try:
        sensors = fetch_sensors(_S['host'])
    except NetError as ex:
        LOGGER.warning('Ecowitt sensor status unavailable: %s', ex)
    try:
        device = fetch_device_info(_S['host'])
    except NetError as ex:
        LOGGER.warning('Ecowitt device info unavailable: %s', ex)
    readings = _normalize_live(raw, sensors, device)
    if not _signal_meets_minimum(readings['live_signal']) or not readings['live_clock_ok']:
        minimum = _S['lightning_min_signal']
        detail = ('configure lightning_min_signal (1–4)' if minimum is None
                  else f'require signal {minimum} or higher')
        _notice(poly, LIVE_NOTICE_KEY,
                f'WH57 monitoring not fully available: {detail} and a valid gateway clock.')
    else:
        _notice(poly, LIVE_NOTICE_KEY)
    return readings


def _parse_count(value):
    """Parse a nonnegative integer without binary floating-point rounding."""
    if type(value) not in (int, float, str):
        return None
    try:
        number = Decimal(str(value))
        if (not number.is_finite() or number < 0 or number > 2**53 - 1
                or number != number.to_integral_value()):
            return None
        return int(number)
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _extra_ws90_reading(entry, kind):
    """Validate optional weather measurements without confusing units or IDs."""
    value, inline_unit = parse_reading(entry.get('val'))
    if value is None:
        return None
    explicit_unit = entry.get('unit')
    if explicit_unit is not None and not isinstance(explicit_unit, str):
        return None
    unit = explicit_unit or inline_unit
    if not isinstance(unit, str):
        return None
    if inline_unit and entry.get('unit'):
        if _norm_unit(inline_unit) != _norm_unit(unit):
            return None
    if kind == 'dir':
        if unit.strip().lower() not in ('', '°', 'deg', 'degree', 'degrees'):
            return None
        if not 0 <= value <= 360:
            return None
    else:
        if uom_for(kind, unit) is None:
            return None
        if kind != 'temp' and value < 0:
            return None
        if kind == 'uvi' and (value > 15 or not value.is_integer()):
            return None
    return value, unit


def _parse_ws90_extra(entries, fields, out):
    """Read only named IDs in the appropriate gateway section."""
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        field = fields.get(str(entry.get('id', '')).strip().lower())
        if field is None:
            continue
        key, kind = field
        reading = _extra_ws90_reading(entry, kind)
        if reading is not None:
            out[key] = reading


def normalize(raw):
    """Turn a livedata reply into neutral readings. Missing/blank values stay None."""
    out = {'has_ws90': False, 'has_wh57': False,
           'temp': None, 'hum': None, 'wdir': None, 'wspeed': None,
           'gateway_temp': None, 'gateway_hum': None,
           'gateway_abs_press': None, 'gateway_rel_press': None,
           'ws90_battery': None, 'ws90_signal': None,
           'wh57_battery': None, 'wh57_signal': None,
           'strike_count': None, 'strike_dist': None, 'strike_ts': None}
    out.update({key: None for key, _ in WS90_EXTRA_ITEMS.values()})
    out.update({key: None for key, _ in WS90_RAIN_ITEMS.values()})
    if not isinstance(raw, dict):
        return out
    entries = raw.get('common_list')
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        key = ITEM_IDS.get(str(entry.get('id', '')).strip().lower())
        if not key:
            continue
        value, unit = parse_reading(entry.get('val'))
        if value is None:
            continue
        out[key] = (value, entry.get('unit') or unit)
    out['has_ws90'] = any(out[k] is not None for k in ('temp', 'hum', 'wdir', 'wspeed'))
    _parse_ws90_extra(entries, WS90_EXTRA_ITEMS, out)
    _parse_ws90_extra(raw.get('piezoRain'), WS90_RAIN_ITEMS, out)

    # The gateway's own temperature/humidity/barometer are in wh25, not the
    # outdoor common_list. Missing or invalid fields do not overwrite readings.
    indoor = raw.get('wh25')
    if isinstance(indoor, list):
        indoor = indoor[0] if len(indoor) == 1 else None
    if isinstance(indoor, dict):
        value, unit = parse_reading(indoor.get('intemp'))
        if value is not None:
            out['gateway_temp'] = (value, indoor.get('unit') or unit)
        value, unit = parse_reading(indoor.get('inhumi'))
        if value is not None and 0 <= value <= 100 and unit in ('', '%'):
            out['gateway_hum'] = (value, unit)
        for field, key in (('abs', 'gateway_abs_press'),
                           ('rel', 'gateway_rel_press')):
            value, unit = parse_reading(indoor.get(field))
            if value is not None and value > 0:
                out[key] = (value, unit)

    lightning = raw.get('lightning')
    if isinstance(lightning, list):
        lightning = lightning[0] if lightning else None
    if isinstance(lightning, dict):
        out['has_wh57'] = True
        # Lightning count must be a non-negative whole number.
        out['strike_count'] = _parse_count(lightning.get('count'))

        # Distance may contain a measurement unit.
        dist, unit = parse_reading(lightning.get('distance'))
        out['strike_dist'] = (dist, unit) if dist is not None else None

        # Timestamp must be strictly numeric.
        stamp = lightning.get('timestamp')
        out['strike_ts'] = _num(stamp)
        out['strike_timestamp_invalid'] = (
            out['strike_ts'] is None and stamp != '--'
        )
    return out


# --------------------------------------------------------------------------
# nodes
# --------------------------------------------------------------------------

def _set_measure(node, driver, reading, kind, precision=2):
    """Write a (value, unit) reading, selecting the UOM from its unit when it has one."""
    if not reading or reading[0] is None:
        return
    value = round(reading[0], precision)
    uom = uom_for(kind, reading[1])
    if uom is None:
        if kind in UNIT_TABLES:
            return
        node.setDriver(driver, value)
    else:
        node.setDriver(driver, value, uom=uom)


def _set_sensor_levels(node, readings, role, force=False):
    """Publish integer diagnostics; -1 means no usable reported value.

    These are informational. A failure to publish either new driver must not
    change lightning validity or the existing measurement processing.
    """
    for driver, key in (('BATLVL', role + '_battery'), ('RFSS', role + '_signal')):
        value = readings.get(key)
        try:
            node.setDriver(driver, value if value is not None else -1, force=force)
        except Exception as ex:
            LOGGER.warning('Could not publish %s %s: %s', role, driver, ex)


class EcowittGateway(Node):
    """GW1100 gateway and its own indoor weather measurements."""

    id = 'ecowittgateway'
    drivers = [
        _dv('ST', 25, 'Gateway Status'),
        _dv('CLITEMP', 17, 'Indoor Temperature'),
        _dv('CLIHUM', 22, 'Indoor Humidity'),
        _dv('ATMPRES', 23, 'Absolute Pressure'),
        _dv('BARPRES', 23, 'Relative Pressure'),
    ]

    def update(self, readings):
        self.setDriver('ST', 1)
        _set_measure(self, 'CLITEMP', readings.get('gateway_temp'), 'temp')
        _set_measure(self, 'CLIHUM', readings.get('gateway_hum'), 'hum')
        _set_measure(self, 'ATMPRES', readings.get('gateway_abs_press'), 'press')
        _set_measure(self, 'BARPRES', readings.get('gateway_rel_press'), 'press')


class EcowittWS90(Node):
    """WS90 weather sensor array (temperature, humidity, wind)."""

    id = 'ecowittws90'
    drivers = [
        _dv('ST', 25, 'Sensor Status'),
        _dv('CLITEMP', 17, 'Temperature'),
        _dv('CLIHUM', 22, 'Humidity'),
        _dv('SPEED', 48, 'Wind Speed'),
        _dv('WINDDIR', 76, 'Wind Direction'),
        {'driver': 'BATLVL', 'value': -1, 'uom': 114, 'name': 'Battery Level'},
        {'driver': 'RFSS', 'value': -1, 'uom': 114, 'name': 'Signal Level'},
        _dv('GV0', 17, 'Feels Like'),
        _dv('GV1', 31, 'VPD'),
        _dv('DEWPT', 17, 'Dew Point'),
        _dv('GUST', 48, 'Gust Speed'),
        _dv('GV2', 48, 'Day Wind Max'),
        _dv('SOLRAD', 74, 'Solar Irradiance'),
        _dv('UV', 71, 'UV Index'),
        _dv('GV3', 76, '10 Min Avg Wind Direction'),
        _dv('GV4', 105, 'Rain Event'),
        _dv('RAINRT', 24, 'Rain Rate'),
        _dv('GV5', 105, 'Rain 24 Hours'),
        _dv('PRECIP', 105, 'Rain Day'),
        _dv('GV6', 105, 'Rain Week'),
        _dv('GV7', 105, 'Rain Month'),
        _dv('GV8', 105, 'Rain Year'),
    ]

    def update(self, readings):
        _set_sensor_levels(self, readings, 'ws90')
        if not readings.get('has_ws90'):
            self.setDriver('ST', 0)
            return

        self.setDriver('ST', 1)
        _set_measure(self, 'CLITEMP', readings.get('temp'), 'temp')
        _set_measure(self, 'CLIHUM', readings.get('hum'), 'hum')
        _set_measure(self, 'SPEED', readings.get('wspeed'), 'speed')
        _set_measure(self, 'WINDDIR', readings.get('wdir'), 'dir')
        for driver, key, kind in (
            ('GV0', 'feels_like', 'temp'),
            ('GV1', 'vpd', 'vpd'),
            ('DEWPT', 'dewpoint', 'temp'),
            ('GUST', 'gust', 'speed'),
            ('GV2', 'max_wind', 'speed'),
            ('SOLRAD', 'solar', 'solar'),
            ('UV', 'uvi', 'uvi'),
            ('GV3', 'avg_dir', 'dir'),
            ('GV4', 'rain_event', 'rain'),
            ('RAINRT', 'rain_rate', 'rainrate'),
            ('GV5', 'rain_24h', 'rain'),
            ('PRECIP', 'rain_day', 'rain'),
            ('GV6', 'rain_week', 'rain'),
            ('GV7', 'rain_month', 'rain'),
            ('GV8', 'rain_year', 'rain'),
        ):
            # Keep VPD's three decimals; all others retain existing rounding.
            _set_measure(self, driver, readings.get(key), kind,
                         precision=3 if kind == 'vpd' else 2)


class EcowittWH57(Node):
    """WH57 lightning detector."""

    id = 'ecowittwh57'
    drivers = [
        _dv('ST', 25, 'Sensor Status'),
        {'driver': 'ERR', 'value': 1, 'uom': 25, 'name': 'Lightning Monitoring Status'},
        _dv('PULSCNT', 56, 'Lightning Strikes'),
        _dv('DISTANC', 83, 'Last Strike Distance'),
        _dv('DUR', 20, 'Hours Since Last Strike'),
        _dv('TIME', 20, 'Continuous Monitoring Hours'),
        {'driver': 'BATLVL', 'value': -1, 'uom': 114, 'name': 'Battery Level'},
        {'driver': 'RFSS', 'value': -1, 'uom': 114, 'name': 'Signal Level'},
    ]

    def update(self, readings):
        if not readings.get('has_wh57'):
            self.setDriver('ERR', 1)
            self.setDriver('TIME', 0)
            self.setDriver('ST', 0)
            _set_sensor_levels(self, readings, 'wh57')
            return

        self.setDriver('ST', 1)

        # Retrieve and validate lightning data.
        count = readings.get('strike_count')
        hours = hours_since_epoch(readings.get('strike_ts'))

        count_valid = (
            isinstance(count, int)
            and not isinstance(count, bool)
            and count >= 0
        )

        # Invalidate monitoring if required data is unavailable.
        if not count_valid or hours is None:
            self.setDriver('ERR', 1)
            self.setDriver('TIME', 0)

        # Update the lightning count only when valid.
        if count_valid:
            self.setDriver('PULSCNT', count)

        # Preserve previous distance and duration when unavailable.
        _set_measure(self, 'DISTANC', readings.get('strike_dist'), 'dist')

        if hours is not None:
            self.setDriver('DUR', hours)
        _set_sensor_levels(self, readings, 'wh57')

# role, address, name, class, present-in-readings test
NODE_SPECS = (
    ('gw', 'gw1100', 'GW1100 Gateway', EcowittGateway, lambda r: True),
    ('ws90', 'ws90', 'WS90 Weather Sensor', EcowittWS90, lambda r: r.get('has_ws90')),
    ('wh57', 'wh57', 'WH57 Lightning Detector', EcowittWH57, lambda r: r.get('has_wh57')),
)


# --------------------------------------------------------------------------
# plugin glue
# --------------------------------------------------------------------------

def _notice(poly, key, text=None):
    try:
        if text is None:
            poly.Notices.delete(key)
        else:
            poly.Notices[key] = text
    except Exception as ex:
        LOGGER.debug('Notice %s update ignored: %s', key, ex)


def configure(poly, primary, params):
    """Store the customer's settings (CUSTOMPARAMS event)."""
    params = params or {}
    host = str(params.get('gateway_host') or '').strip()
    for prefix in ('http://', 'https://'):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    host = host.rstrip('/')
    sim_text = params.get('simulation')
    sim_text = 'true' if sim_text is None else str(sim_text).strip().lower()
    valid_sim = sim_text in ('true', '1', 'yes', 'on', 'false', '0', 'no', 'off')
    simulate = sim_text in ('true', '1', 'yes', 'on')
    if not valid_sim:
        host = ''  # Invalid configuration must not initiate live or simulated polling.

    simulation_validity = simulate and str(params.get('simulation_validity', 'false')).strip().lower() == 'true'
    # Missing parameter retains the conservative existing default. Explicit
    # invalid settings cannot make lightning monitoring valid.
    signal_text = str(params.get('lightning_min_signal', DEFAULT_LIGHTNING_MIN_SIGNAL)).strip()
    minimum = int(signal_text) if signal_text in ('1', '2', '3', '4') else None
    with _S['refresh_lock']:
        source_changed = ((simulation_validity != _S['simulation_validity'])
                          or (host != _S['host']) or (simulate != _S['simulate']))
        threshold_changed = minimum != _S['lightning_min_signal']
        changed = source_changed or threshold_changed
        _S['host'] = host
        _S['simulate'] = simulate
        _S['simulation_validity'] = simulation_validity
        _S['lightning_min_signal'] = minimum

        if source_changed:
            mark_offline()
            _S['net_fail'] = 0
            _S['logged_raw'] = False
            _S['lightning_history'] = None
            _S['pending_strike'] = None
            _S['history_dirty'] = False
            _S['persist_ok'] = False
            _S['live_display_initialized'] = False
            _notice(poly, LIVE_NOTICE_KEY)
            _notice(poly, NOTICE_KEY)
        elif threshold_changed:
            # New thresholds must establish their own monitoring window;
            # preserve strike records, pending persistence and other nodes.
            _reset_monitoring_continuity()
            wh57 = _S['nodes'].get('wh57')
            if wh57 is not None:
                for driver, value in (('ERR', 1), ('TIME', 0)):
                    try:
                        wh57.setDriver(driver, value, force=True)
                    except Exception as ex:
                        LOGGER.warning('Could not invalidate WH57 %s: %s', driver, ex)
            _notice(poly, LIVE_NOTICE_KEY)

    if is_simulating():
        _notice(poly, SIM_NOTICE_KEY,
                'SIMULATION MODE: the values shown are simulated, not from a real Ecowitt gateway.')
    else:
        _notice(poly, SIM_NOTICE_KEY)
    if not valid_sim:
        _notice(poly, CONFIG_NOTICE_KEY, 'Invalid simulation parameter; monitoring disabled until corrected.')
    elif not simulate and not host:
        _notice(poly, CONFIG_NOTICE_KEY,
                'simulation is false but gateway_host is empty. Enter the gateway address. Live monitoring is unavailable until configured.')
    elif minimum is None:
        _notice(poly, CONFIG_NOTICE_KEY,
                'Invalid lightning_min_signal: enter a whole number from 1 to 4. Lightning monitoring is Invalid until corrected.')
    else:
        _notice(poly, CONFIG_NOTICE_KEY)
    if changed and _S['started']:
        threading.Thread(target=refresh, args=(poly, primary), daemon=True).start()
    return changed

def start(poly, primary, persist_dir=None):
    with _S['refresh_lock']:
        _S['persist_dir'] = persist_dir
        _S['live_display_initialized'] = False
        _S['lightning_history'] = None
        _S['persist_ok'] = False
        mark_offline()
        _S['started'] = True

    threading.Thread(
        target=refresh,
        args=(poly, primary),
        daemon=True
    ).start()

def stop():
    with _S['refresh_lock']:
        _S['started'] = False
        _S['persist_ok'] = False
        _S['lightning_history'] = None
        mark_offline()

def _reset_monitoring_continuity():
    """Reset uninterrupted monitoring without losing strike history."""
    _S['monitor_window'] = None
    history = _S['lightning_history']

    if isinstance(history, dict) and history['continuous_monitoring_since_ts'] is not None:
        history['continuous_monitoring_since_ts'] = None
        _S['history_dirty'] = True

def _monitor_sample(wall=None, monotonic=None):
    """Advance a runtime-only monitoring window after a qualifying poll.

    The caller determines health; monotonic time measures elapsed duration
    and wall time is checked for discontinuities.
    """
    wall = time.time() if wall is None else wall
    monotonic = time.monotonic() if monotonic is None else monotonic
    previous = _S['monitor_window']
    if not math.isfinite(wall) or not math.isfinite(monotonic):
        _reset_monitoring_continuity()
        return 0
    start = monotonic
    if previous is not None:
        elapsed = monotonic - previous['mono']
        wall_elapsed = wall - previous['wall']
        if (0 <= elapsed <= MAX_MONITOR_GAP and wall_elapsed >= 0
                and abs(wall_elapsed - elapsed) <= MAX_CLOCK_DRIFT
                and abs((wall - previous['start_wall'])
                        - (monotonic - previous['start'])) <= MAX_CLOCK_DRIFT):
            start = previous['start']
        else:
            _reset_monitoring_continuity()
    start_wall = previous['start_wall'] if previous is not None and _S['monitor_window'] is not None else wall
    _S['monitor_window'] = dict(start=start, start_wall=start_wall,
                                mono=monotonic, wall=wall)
    return min(100000, int((monotonic - start) / 36) / 100.0)


def mark_offline():
    # Reset internal monitoring continuity before
    # publishing offline node status.
    _reset_monitoring_continuity()

    for node in list(_S['nodes'].values()):
        updates = [('ST', 0)]
        if getattr(node, 'id', None) == 'ecowittwh57':
            updates = [('ERR', 1), ('TIME', 0)] + updates
        if getattr(node, 'id', None) in ('ecowittws90', 'ecowittwh57'):
            updates += [('BATLVL', -1), ('RFSS', -1)]
        for driver, value in updates:
            try:
                node.setDriver(driver, value, force=True)
            except Exception as ex:
                LOGGER.warning('Could not invalidate %s %s: %s',
                               getattr(node, 'address', '?'), driver, ex)

def _ensure_nodes(poly, primary, readings):
    """Create any node whose hardware appears in the readings; return {role: node}."""
    for role, address, name, cls, present in NODE_SPECS:
        if role in _S['nodes']:
            continue
        if not present(readings) and not (role == 'wh57' and not is_simulating()):
            continue

        node = cls(poly, primary, poly.getValidAddress(address), poly.getValidName(name))

        # Never inherit monitoring validity or continuity
        # from previously stored Polyglot driver values.
        if role == 'wh57':
            node.setDriver('ERR', 1, report=False)
            node.setDriver('TIME', 0, report=False)

        poly.addNode(node)
        _S['nodes'][role] = node

        # Explicitly publish invalid monitoring and zero
        # continuous monitoring hours after registration.
        if role == 'wh57':
            node.setDriver('ERR', 1, force=True)
            node.setDriver('TIME', 0, force=True)

        LOGGER.info('Added %s node %s (%s)', cls.id, address, name)

    return _S['nodes']

def _update_live_wh57(node, readings, lightning_saved):
    """Publish retained real strike evidence and qualify live monitoring separately."""
    history = _S['lightning_history'] or {}
    pending = _S['pending_strike'] or {}
    latest = max((history, pending), key=lambda h: h.get('last_strike_ts') or 0)
    raw_stamp = _normalize_epoch(readings.get('strike_ts'))
    saved_stamp = latest.get('last_strike_ts')
    stamp = max(raw_stamp or 0, saved_stamp or 0) or None
    count = readings.get('strike_count')
    signal = readings['live_signal']
    healthy = (_signal_meets_minimum(signal) and readings['live_clock_ok']
               and readings.get('has_wh57') and lightning_saved
               and _S['persist_ok'] and _S['pending_strike'] is None)
    hours = _monitor_sample() if healthy else 0
    if not healthy:
        _reset_monitoring_continuity()
    valid = healthy and hours > 0 and raw_stamp is not None and raw_stamp == saved_stamp
    if not valid:
        node.setDriver('ERR', 1)

    # Count is the gateway's daily count; a reset is not necessarily a strike.
    # If missing, keep retained data. Clear inherited simulation/database values
    # on the first live update only, when no genuine value is available.
    first = not _S['live_display_initialized']
    if count is None:
        count = latest.get('last_strike_count')
    if count is not None or first:
        node.setDriver('PULSCNT', count if count is not None else 0)

    distance = None
    distance_uom = None
    if raw_stamp is not None and raw_stamp == stamp:
        reading = readings.get('strike_dist')
        if reading and reading[0] >= 0:
            distance_uom = uom_for('dist', reading[1])
            if distance_uom is not None:
                distance = reading[0]
    if distance is None and saved_stamp is not None and saved_stamp == stamp:
        distance = latest.get('last_strike_distance')
        distance_uom = latest.get('last_strike_distance_uom')
    if distance is not None:
        node.setDriver('DISTANC', round(distance, 2), uom=distance_uom)
    elif first or (raw_stamp is not None and raw_stamp == stamp):
        node.setDriver('DISTANC', 0, uom=83)

    age = hours_since_epoch(stamp)
    if age is not None or first:
        node.setDriver('DUR', min(age, 100000) if age is not None else 0)
    # A successful node Query can correct stale IoX values after registration.
    # Retry these three live status reports on every poll, even if the local
    # driver cache is unchanged. Leave strike and monitoring timers unchanged.
    node.setDriver('ST', 1 if signal in (1, 2, 3, 4) else 0, force=True)
    node.setDriver('TIME', hours)
    _set_sensor_levels(node, readings, 'wh57', force=True)
    if valid:
        node.setDriver('ERR', 0)
    _S['live_display_initialized'] = True


def refresh(poly, primary):
    """Read the gateway (or the simulation) once and update every node."""
    if not _S['refresh_lock'].acquire(False):
        return

    try:
        if not _S['started']:
            return

        # Initialize lightning history when required.
        if not _S['persist_ok']:
            try:
                initialized = _initialize_lightning_history(
                    is_simulating(), _S['host']
                )
            except Exception as ex:
                initialized = False
                _S['persist_ok'] = False

                LOGGER.error(
                    'Unexpected lightning initialization error: %s',
                    ex,
                    exc_info=True
                )

            if initialized:
                _notice(poly, PERSIST_NOTICE_KEY)
            else:
                _notice(
                    poly,
                    PERSIST_NOTICE_KEY,
                    'Lightning history is unavailable. '
                    'Lightning monitoring status remains invalid.'
                )

        try:
            if is_simulating():
                _S['tick'] += 1
                raw = sim_livedata()
            else:
                if not _S['host']:
                    mark_offline()
                    return

                raw = fetch_livedata(_S['host'])
                if not _S['logged_raw']:
                    _S['logged_raw'] = True
                    LOGGER.info('First get_livedata_info reply: %s', json.dumps(raw)[:4000])
        except NetError as ex:
            _S['net_fail'] += 1
            LOGGER.warning('Ecowitt gateway problem (%d): %s', _S['net_fail'], ex)
            if not is_simulating():
                _ensure_nodes(poly, primary, {})
            mark_offline()
            if _S['net_fail'] >= 3:
                _notice(poly, NOTICE_KEY, 'Cannot reach the Ecowitt gateway at %s; will keep retrying.' % _S['host'])
            return
        _S['net_fail'] = 0
        _notice(poly, NOTICE_KEY)
        readings = normalize(raw) if is_simulating() else _read_live_status(poly, raw)
        if is_simulating():
            # Stable example grades apply only to sensors present in simulation.
            for role in ('ws90', 'wh57'):
                if readings['has_' + role]:
                    readings[role + '_battery'] = 5
                    readings[role + '_signal'] = 4

        # Revoke validity before publishing a changed strike observation.
        prior = _S['lightning_history'] or {}
        wh57 = _S['nodes'].get('wh57')
        if wh57 is not None and (
            _normalize_epoch(readings.get('strike_ts')) != prior.get('last_strike_ts')
            or readings.get('strike_count') != prior.get('last_strike_count')
        ):
            wh57.setDriver('ERR', 1)

        # Record and persist the latest lightning observation.
        try:
            lightning_saved = _save_lightning_observation(readings)
        except Exception as ex:
            lightning_saved = False
            _S['persist_ok'] = False

            LOGGER.error(
                'Unexpected lightning persistence error: %s',
                ex,
                exc_info=True
            )
        if not lightning_saved:
            if not _S['persist_ok']:
                _retain_pending_observation(readings)
                _notice(
                    poly,
                    PERSIST_NOTICE_KEY,
                    'Lightning history is unavailable. '
                    'Lightning monitoring status remains invalid.'
                )

        nodes = _ensure_nodes(poly, primary, readings)

        # Invalidate lightning monitoring before publishing readings
        # when the observation could not be saved.
        if not lightning_saved:
            # Interrupt internal monitoring continuity.
            _reset_monitoring_continuity()

            wh57 = nodes.get('wh57')

            if wh57 is not None:
                wh57.setDriver('ERR', 1)
                wh57.setDriver('TIME', 0)

        for role, node in nodes.items():
            try:
                if role == 'wh57' and not is_simulating():
                    _update_live_wh57(node, readings, lightning_saved)
                    continue
                if role == 'wh57':
                    # Revoke validity before any measurement publication in opt-in tests.
                    if _S['simulation_validity']:
                        node.setDriver('ERR', 1, force=True)
                    # Never publish an older strike age than the retained evidence.
                    history = _S['lightning_history'] or {}
                    pending = _S['pending_strike'] or {}
                    latest = max(history.get('last_strike_ts') or 0,
                                 pending.get('last_strike_ts') or 0)
                    stamp = _normalize_epoch(readings.get('strike_ts'))
                    if latest and (stamp is None or stamp < latest):
                        readings = dict(readings, strike_ts=latest, strike_dist=None)
                node.update(readings)
                if role == 'wh57':
                    # Simulation validity remains explicitly opt-in.
                    if (is_simulating() and lightning_saved and _S['persist_ok']
                            and readings.get('has_wh57') and _signal_meets_minimum(4)):
                        hours = _monitor_sample()
                        node.setDriver('TIME', hours)
                        # Unknown last strike must not authorize a restart.
                        if (_S['simulation_validity'] and _S['monitor_window'] is not None
                                and hours > 0 and stamp is not None
                                and stamp == history.get('last_strike_ts')
                                and _S['pending_strike'] is None):
                            node.setDriver('ERR', 0, force=True)
                    else:
                        _reset_monitoring_continuity()
                        node.setDriver('ERR', 1)
                        node.setDriver('TIME', 0)
            except Exception as ex:
                LOGGER.error(
                    'Could not update Ecowitt node %s: %s',
                    role,
                    ex,
                    exc_info=True
                )

                # Invalidate the affected node without
                # interrupting updates to other nodes.
                try:
                    if role == 'wh57':
                        _reset_monitoring_continuity()
                        node.setDriver('ERR', 1)
                        node.setDriver('TIME', 0)

                    node.setDriver('ST', 0)

                except Exception as status_ex:
                    LOGGER.error(
                        'Could not invalidate Ecowitt node %s: %s',
                        role,
                        status_ex,
                        exc_info=True
                    )

    except Exception as ex:
        LOGGER.error(
            'Ecowitt refresh failed: %s',
            ex,
            exc_info=True
        )

        # Monitoring cannot be trusted after an unexpected
        # refresh failure.
        mark_offline()

    finally:
        _S['refresh_lock'].release()