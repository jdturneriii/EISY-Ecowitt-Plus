# Ecowitt Plus for eisy / IoX

Reads an **Ecowitt GW1100** gateway with a **WS90** weather sensor and a **WH57** lightning detector over the gateway's **local HTTP/JSON API**. No cloud account.

**Status: development (0.1.0).** Persistent lightning history and continuous monitoring have been tested in simulation. Live sensor freshness and IoX runtime behavior remain unverified.

## Settings

* **simulation** - `true` (default) runs the built-in simulated station; `false` reads the real gateway.
* **gateway_host** - IP address or hostname of the GW1100 (used when simulation is `false`).

* **simulation_validity** - `false` (default) keeps monitoring Invalid; `true` permits Valid status only in simulation after verification conditions are met. Use only with isolated test loads.

A notice banner is shown whenever the plugin is simulating. If `simulation` is `false` but `gateway_host` is empty, polling is unavailable; there is no simulation fallback. Invalid simulation settings also disable polling.

## Nodes

| Node | Properties |
|---|---|
| GW1100 Gateway | Gateway Status (Online/Offline) |
| WS90 Weather Sensor | Status, Temperature, Humidity, Wind Speed, Wind Direction |
| WH57 Lightning Detector | Status, Lightning Strikes, Last Strike Distance, Hours Since Last Strike, Continuous Monitoring Hours, Lightning Monitoring Status |

Hours Since Last Strike appears in the program editor as **Duration**, to two decimals. The **Simulate Lightning Strike** controller button adds a fake strike in simulation mode (distances cycle 5, 12, 20, 8) so lightning programs can be tested.

## What is and is not verified

* The gateway's local interface is an HTTP GET on `/get_livedata_info` returning JSON (also `get_sensors_info`, `get_version`). It is not an officially documented stable API in all firmware versions and may change.
* The WH57 field names `lightning`, `lightning_num` and `lightning_time` come from community material about the gateway's push protocol; the WS90 reports rain with a `_piezo` suffix there.
* **The exact JSON layout of `/get_livedata_info` for the WS90 and WH57 has not been confirmed against a real gateway.** The simulated payload and the parser are a best guess: the `common_list` item ids (`0x02` outdoor temperature, `0x07` outdoor humidity, `0x0A` wind direction, `0x0B` wind speed) and a `lightning` list with `distance`, `count` and `timestamp` fields. The parser reads defensively and logs the first real reply (INFO) so it can be reconciled when the hardware arrives.
* The outdoor readings are labelled WS90 because that is the hardware expected; the plugin does not yet check `get_sensors_info` to confirm which outdoor sensor array is paired.

## Not yet included

Rain (piezo), solar radiation, UV, pressure, dew point, feels like, gust, battery and signal levels, multi-gateway support, and write/settings calls.

## Property ids and programs

IoX loads programs before plugins start. Standard IDs are used: `CLITEMP`, `CLIHUM`, `SPEED`, `WINDDIR`, `PULSCNT`, `DISTANC`, `DUR`, `TIME`, and `ERR`. Reboot compatibility and actual program evaluation must still be verified on eisy.

## Lightning monitoring and persistence

* `DUR`: hours since the latest retained strike evidence, truncated to two decimals. Unknown history does not authorize restart.
* `TIME`: uninterrupted simulated monitoring hours, measured using a monotonic clock. A new strike does not itself reset continuity.
* `ERR`: 0 = Valid, 1 = Invalid. Live monitoring remains Invalid until actual sensor freshness can be verified. Simulation validity is opt-in and requires known accepted strike history, successful persistence, positive continuous monitoring time and completed measurement updates.
* Polling is normally every 30 seconds. A gap over 90 seconds or clock discrepancy over 5 seconds interrupts continuity. Continuity is not restored across process restarts.
* History is stored under `persist/` in separate `lightning_live.json` and `lightning_simulation.json` files. Pending strike evidence retained in memory during storage failure cannot be guaranteed to survive a crash.

IoX owns equipment control and the restart threshold. For isolated simulation testing, require both DUR and TIME to meet the chosen threshold, ERR Valid, an independent freshness watchdog and the automatic-shutdown flag. A stopped plugin cannot invalidate its own stale values. Do not connect simulated programs to real equipment or rely on this detector as sole lightning protection. Actual IoX message delivery, watchdog behavior and hardware freshness must be validated before live use.

## Units

Supported units follow what the gateway reports. Measurements requiring a recognized unit are skipped when that unit is missing or unknown.

## Requirements

None beyond the platform (the Python standard library is used for HTTP).

## License Notice

This plugin's development referenced the following source(s), whose license is not on the standard permissive allowlist. Review their license terms before relying on or redistributing this plugin:

- [GitHub - Millardiang/weewx-ecowittGateway · GitHub](https://github.com/Millardiang/weewx-ecowittGateway) -- license: GPL-3.0

See LICENSE.md for full third-party attribution.
