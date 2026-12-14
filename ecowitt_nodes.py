"""Ecowitt Plus: local Ecowitt gateway client, simulation harness and device nodes.

Talks to a GW1100-class gateway over its local HTTP/JSON interface
(GET http://<host>/get_livedata_info). Until hardware is connected the plugin
runs against a deterministic simulation.

IMPORTANT: the JSON layout parsed here (common_list item ids and the
'lightning' list) is an UNVERIFIED best guess for the WS90 and WH57; it has not
been checked against a real gateway. normalize() reads defensively, and the
first real reply is logged so the parser can be corrected.

Every class in this module must be a device Node (the generator requires it),
so the client and simulation are plain functions with module-level state.

Property ids: IoX loads programs at boot before a plugin starts, so standard ids
(CLITEMP, CLIHUM, SPEED, WINDDIR, DISTANC, DUR) are used wherever one fits.
"""

import json
import math
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

import udi_interface
from udi_interface import Node

LOGGER = udi_interface.LOGGER

TIMEOUT = 10
LIVEDATA_PATH = '/get_livedata_info'
NOTICE_KEY = 'ecowitt'
CONFIG_NOTICE_KEY = 'ecowitt_config'
SIM_NOTICE_KEY = 'ecowitt_sim'

# unit string reported by the gateway (lower case, degree sign/spaces removed) -> UOM id
UNIT_TABLES = {
    'temp': {'f': 17, 'c': 4},
    'speed': {'mph': 48, 'km/h': 32, 'kph': 32, 'kmh': 32, 'm/s': 40, 'mps': 40},
    'dist': {'km': 83, 'mi': 116, 'mile': 116, 'miles': 116},
}

# common_list item id (lower case) -> reading key.  UNVERIFIED against real hardware.
ITEM_IDS = {'0x02': 'temp', '0x07': 'hum', '0x0a': 'wdir', '0x0b': 'wspeed'}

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
    'refresh_lock': threading.Lock(),
}

# A network or response problem (built-in type: every class here must be a Node).
NetError = ConnectionError


# --------------------------------------------------------------------------
# small pure helpers
# --------------------------------------------------------------------------

def _num(value):
    """Return value as a finite float, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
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
        _warn_once(('unit', kind, key), 'Unknown %s unit %r from Ecowitt gateway; showing default unit', kind, unit)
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
    return float(match.group(1)), match.group(2).strip()


def hours_since_epoch(stamp, now=None):
    """Elapsed hours since a Unix timestamp, truncated to 2 decimals, or None."""
    value = _num(stamp)

    if value is None or value <= 0:
        return None

    if value > 1e11:
        value /= 1000.0

    now_ts = (now or datetime.now(timezone.utc)).timestamp()

    # Reject timestamps in the future.
    if value > now_ts:
        return None

    # Truncate rather than round to prevent premature restart.
    elapsed_seconds = now_ts - value
    return int(elapsed_seconds / 36) / 100.0

def _dv(driver, uom, name):
    return {'driver': driver, 'value': 0, 'uom': uom, 'name': name}


# --------------------------------------------------------------------------
# simulation harness
# --------------------------------------------------------------------------

def is_simulating():
    return bool(_S['simulate']) or not _S['host']


def inject_sim_strike(now=None):
    """Add one fake lightning strike. Returns False (and does nothing) when not simulating."""
    if not is_simulating():
        return False
    strike = _S['sim_strike']
    strike['distance'] = SIM_STRIKE_DISTANCES[strike['count'] % len(SIM_STRIKE_DISTANCES)]
    strike['count'] += 1
    strike['ts'] = int((now or datetime.now(timezone.utc)).timestamp())
    LOGGER.info('Simulated lightning strike #%d at %s km', strike['count'], strike['distance'])
    return True


def sim_livedata():
    """Deterministic fake /get_livedata_info reply. Shape is an UNVERIFIED guess."""
    t = _S['tick']
    temp = round(60 + 15 * math.sin(t / 30.0), 1)
    hum = int(55 + 20 * math.cos(t / 40.0))
    wdir = (t * 7) % 360
    wspeed = round(max(0.0, 6 + 5 * math.sin(t / 7.0)), 1)
    strike = _S['sim_strike']
    has_strike = strike['ts'] is not None
    return {
        'common_list': [
            {'id': '0x02', 'val': str(temp), 'unit': 'F'},
            {'id': '0x07', 'val': '%d%%' % hum},
            {'id': '0x0A', 'val': str(wdir)},
            {'id': '0x0B', 'val': '%s mph' % wspeed},
        ],
        'lightning': [{
            'distance': ('%s km' % strike['distance']) if has_strike else '--',
            'timestamp': str(strike['ts']) if has_strike else '--',
            'count': str(strike['count']),
        }],
    }


# --------------------------------------------------------------------------
# gateway client and parser
# --------------------------------------------------------------------------

def fetch_livedata(host):
    """GET http://<host>/get_livedata_info and return the decoded JSON object."""
    url = 'http://%s%s' % (host, LIVEDATA_PATH)
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:
            body = resp.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError, ValueError) as ex:
        raise NetError('request to %s failed: %s' % (url, ex))
    try:
        data = json.loads(body)
    except ValueError as ex:
        raise NetError('bad JSON from %s: %s' % (url, ex))
    if not isinstance(data, dict):
        raise NetError('unexpected reply from %s (not a JSON object)' % url)
    return data


def normalize(raw):
    """Turn a livedata reply into neutral readings. Missing/blank values stay None."""
    out = {'has_ws90': False, 'has_wh57': False,
           'temp': None, 'hum': None, 'wdir': None, 'wspeed': None,
           'strike_count': None, 'strike_dist': None, 'strike_ts': None}
    if not isinstance(raw, dict):
        return out
    for entry in raw.get('common_list') or []:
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

    lightning = raw.get('lightning')
    if isinstance(lightning, list):
        lightning = lightning[0] if lightning else None
    if isinstance(lightning, dict):
        out['has_wh57'] = True
                # Lightning count must be a non-negative whole number.
        count = _num(lightning.get('count'))

        if count is not None and count >= 0 and count.is_integer():
            out['strike_count'] = int(count)

        # Distance may contain a measurement unit.
        dist, unit = parse_reading(lightning.get('distance'))
        out['strike_dist'] = (dist, unit) if dist is not None else None

        # Timestamp must be strictly numeric.
        out['strike_ts'] = _num(lightning.get('timestamp'))
    return out


# --------------------------------------------------------------------------
# nodes
# --------------------------------------------------------------------------

def _set_measure(node, driver, reading, kind):
    """Write a (value, unit) reading, selecting the UOM from its unit when it has one."""
    if not reading or reading[0] is None:
        return
    value = round(reading[0], 2)
    uom = uom_for(kind, reading[1])
    if uom is None:
        node.setDriver(driver, value)
    else:
        node.setDriver(driver, value, uom=uom)


class EcowittGateway(Node):
    """GW1100 gateway: online/offline."""

    id = 'ecowittgateway'
    drivers = [_dv('ST', 25, 'Gateway Status')]

    def update(self, readings):
        self.setDriver('ST', 1)


class EcowittWS90(Node):
    """WS90 weather sensor array (temperature, humidity, wind)."""

    id = 'ecowittws90'
    drivers = [
        _dv('ST', 25, 'Sensor Status'),
        _dv('CLITEMP', 17, 'Temperature'),
        _dv('CLIHUM', 22, 'Humidity'),
        _dv('SPEED', 48, 'Wind Speed'),
        _dv('WINDDIR', 76, 'Wind Direction'),
    ]

    def update(self, readings):
        if not readings.get('has_ws90'):
            self.setDriver('ST', 0)
            return

        self.setDriver('ST', 1)
        _set_measure(self, 'CLITEMP', readings.get('temp'), 'temp')
        _set_measure(self, 'CLIHUM', readings.get('hum'), 'hum')
        _set_measure(self, 'SPEED', readings.get('wspeed'), 'speed')
        _set_measure(self, 'WINDDIR', readings.get('wdir'), 'dir')


class EcowittWH57(Node):
    """WH57 lightning detector."""

    id = 'ecowittwh57'
    drivers = [
        _dv('ST', 25, 'Sensor Status'),
        {'driver': 'ERR', 'value': 1, 'uom': 25, 'name': 'Lightning Monitoring Status'},
        _dv('LTNG_COUNT', 56, 'Lightning Strikes'),
        _dv('DISTANC', 83, 'Last Strike Distance'),
        _dv('DUR', 20, 'Hours Since Last Strike'),
    ]

    def update(self, readings):
        if not readings.get('has_wh57'):
            self.setDriver('ERR', 1)
            self.setDriver('ST', 0)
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

        # Update the lightning count only when valid.
        if count_valid:
            self.setDriver('LTNG_COUNT', count)

        # Preserve previous distance and duration when unavailable.
        _set_measure(self, 'DISTANC', readings.get('strike_dist'), 'dist')

        if hours is not None:
            self.setDriver('DUR', hours)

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
    simulate = sim_text not in ('false', '0', 'no', 'off')
    changed = (host != _S['host']) or (simulate != _S['simulate'])
    _S['host'] = host
    _S['simulate'] = simulate
    if changed:
        _S['net_fail'] = 0
        _S['logged_raw'] = False
        _notice(poly, NOTICE_KEY)
    if is_simulating():
        _notice(poly, SIM_NOTICE_KEY,
                'SIMULATION MODE: the values shown are simulated, not from a real Ecowitt gateway.')
    else:
        _notice(poly, SIM_NOTICE_KEY)
    if not simulate and not host:
        _notice(poly, CONFIG_NOTICE_KEY,
                'simulation is false but gateway_host is empty. Enter the gateway address; staying in simulation until then.')
    else:
        _notice(poly, CONFIG_NOTICE_KEY)
    if changed and _S['started']:
        threading.Thread(target=refresh, args=(poly, primary), daemon=True).start()
    return changed


def start(poly, primary):
    _S['started'] = True
    threading.Thread(target=refresh, args=(poly, primary), daemon=True).start()


def stop():
    _S['started'] = False


def mark_offline():
    for node in list(_S['nodes'].values()):
        try:
            if getattr(node, 'id', None) == 'ecowittwh57':
                node.setDriver('ERR', 1)

            node.setDriver('ST', 0)
        except Exception as ex:
            LOGGER.debug('Could not mark %s offline: %s', getattr(node, 'address', '?'), ex)


def _ensure_nodes(poly, primary, readings):
    """Create any node whose hardware appears in the readings; return {role: node}."""
    for role, address, name, cls, present in NODE_SPECS:
        if role in _S['nodes'] or not present(readings):
            continue
        node = cls(poly, primary, poly.getValidAddress(address), poly.getValidName(name))
        poly.addNode(node)
        _S['nodes'][role] = node
        LOGGER.info('Added %s node %s (%s)', cls.id, address, name)
    return _S['nodes']


def refresh(poly, primary):
    """Read the gateway (or the simulation) once and update every node."""
    if not _S['started']:
        return
    if not _S['refresh_lock'].acquire(False):
        return
    try:
        try:
            if is_simulating():
                _S['tick'] += 1
                raw = sim_livedata()
            else:
                raw = fetch_livedata(_S['host'])
                if not _S['logged_raw']:
                    _S['logged_raw'] = True
                    LOGGER.info('First get_livedata_info reply: %s', json.dumps(raw)[:4000])
        except NetError as ex:
            _S['net_fail'] += 1
            LOGGER.warning('Ecowitt gateway problem (%d): %s', _S['net_fail'], ex)
            mark_offline()
            if _S['net_fail'] >= 3:
                _notice(poly, NOTICE_KEY, 'Cannot reach the Ecowitt gateway at %s; will keep retrying.' % _S['host'])
            return
        _S['net_fail'] = 0
        _notice(poly, NOTICE_KEY)
        readings = normalize(raw)
        nodes = _ensure_nodes(poly, primary, readings)
        for role, node in nodes.items():
            try:
                node.update(readings)
            except Exception as ex:
                LOGGER.error('Could not update Ecowitt node %s: %s', role, ex, exc_info=True)
    except Exception as ex:
        LOGGER.error('Ecowitt refresh failed: %s', ex, exc_info=True)
    finally:
        _S['refresh_lock'].release()
