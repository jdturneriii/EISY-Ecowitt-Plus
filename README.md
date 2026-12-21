# Ecowitt Plus for eisy / IoX

Reads an **Ecowitt GW1100** gateway with a **WS90** weather sensor and a **WH57** lightning detector over the gateway's **local HTTP/JSON API**. No cloud account.

**Status: development (0.1.0).** Live parsing and monitoring use captures from a GW1100B running firmware 2.4.6. The live implementation has automated regression tests; deployment and end-to-end testing with real hardware are still required.

## Settings

* **simulation** - `true` (default) runs the built-in simulated station; `false` reads the real gateway.
* **gateway_host** - IP address or hostname of the GW1100 (used when simulation is `false`).

* **simulation_validity** - `false` (default) keeps simulated monitoring Invalid; `true` permits Valid status in simulation after verification conditions are met. Ignored in live mode. Use only with isolated test loads.

A notice banner is shown whenever the plugin is simulating. If `simulation` is `false` but `gateway_host` is empty, polling is unavailable; there is no simulation fallback. Invalid simulation settings also disable polling.

## Nodes

| Node | Properties |
|---|---|
| GW1100 Gateway | Gateway Status (Online/Offline) |
| WS90 Weather Sensor | Status, Temperature, Humidity, Wind Speed, Wind Direction |
| WH57 Lightning Detector | Status, Lightning Strikes, Last Strike Distance, Hours Since Last Strike, Continuous Monitoring Hours, Lightning Monitoring Status |

Hours Since Last Strike appears in the program editor as **Duration**, to two decimals. The **Simulate Lightning Strike** controller button adds a fake strike in simulation mode (distances cycle 5, 12, 20, 8) so lightning programs can be tested.

## Local gateway interface

* `/get_livedata_info` provides WS90 measurements and the WH57 count, distance and local strike date/time.
* `/get_sensors_info?page=1` provides the registered WH57 communication score (signal, 0–4). The gateway can retain lightning measurements, battery and RSSI after sensor communication stops.
* `/get_device_info` provides the gateway timezone (`tz_name`) and current local date/time. The plugin uses the named timezone to convert the strike timestamp to UTC, checks the two reported timestamp formats agree, and rejects future, ambiguous or nonexistent timestamps and gateway clocks differing by more than 120 seconds (the gateway reports its clock to minute precision).
* The outdoor readings are labelled WS90; other outdoor arrays are not identified or supported here. Gateway firmware other than the captured version has not been verified.

## Not yet included

Rain (piezo), solar radiation, UV, pressure, dew point, feels like, gust, battery and signal levels, multi-gateway support, and write/settings calls.

## Property ids and programs

IoX loads programs before plugins start. Standard IDs are used: `CLITEMP`, `CLIHUM`, `SPEED`, `WINDDIR`, `PULSCNT`, `DISTANC`, `DUR`, `TIME`, and `ERR`. These IDs have been checked in simulation on eisy, including reboot. Live program evaluation still needs hardware testing.

## Lightning monitoring and persistence

* `DUR`: hours since the latest retained strike evidence, truncated to two decimals. When no strike time is known, the initial display is zero and monitoring remains Invalid. A retained strike time can still be displayed during a communication interruption.
* `PULSCNT`: daily count as supplied by the gateway. A decrease can be a daily reset. A newer strike timestamp can occur with an unchanged daily count. A missing lightning section does not erase the retained count or timestamp.
* `TIME`: uninterrupted qualifying monitoring hours, measured with a monotonic clock. A new strike does not itself reset continuity.
* `ERR`: 0 = Valid, 1 = Invalid. In live mode, Valid requires a registered WH57 with signal 4, a trustworthy gateway clock, a known matching strike time, accepted persisted history and positive uninterrupted monitoring time. Simulation validity remains explicitly opt-in.
* Live WH57 Sensor Status is Online when its communication score is 1–4; 0, missing, or unknown is Offline. A score of 1–3 is not sufficient for Valid monitoring. Signal is a gateway communication score, not a direct timestamp of the last received RF packet. It may take minutes to detect loss of communication.
* Polling is normally every 30 seconds. Invalid observations, network errors, a gap over 90 seconds or clock discrepancy over 5 seconds interrupt continuity. Continuity is not restored across process restarts.
* History is stored under `persist/` in separate `lightning_live.json` and `lightning_simulation.json` files. Pending strike evidence retained in memory during storage failure cannot be guaranteed to survive a crash.

IoX owns equipment control and the restart threshold. The plugin does not contain a six-hour restart timer. For isolated testing, require both DUR and TIME to meet the chosen threshold, ERR Valid, the independent freshness watchdog, the automatic-shutdown flag and the manual restart-enable switch. A stopped plugin cannot invalidate its own stale values.

Signal 4 and valid timestamps do not prove that every strike was detected or that monitoring is uninterrupted between polls. Continue testing with isolated loads only; do not rely on this detector as sole lightning protection. Real hardware and live IoX automation must be verified before use.

## Units

Supported units follow what the gateway reports. Measurements requiring a recognized unit are skipped when that unit is missing or unknown.

## Requirements

The Python standard library is used for HTTP and timezone conversion. The Python environment must provide IANA timezone data (system zoneinfo or the tzdata package).

## License Notice

This plugin's development referenced the following source(s), whose license is not on the standard permissive allowlist. Review their license terms before relying on or redistributing this plugin:

- [GitHub - Millardiang/weewx-ecowittGateway · GitHub](https://github.com/Millardiang/weewx-ecowittGateway) -- license: GPL-3.0

See LICENSE.md for full third-party attribution.
