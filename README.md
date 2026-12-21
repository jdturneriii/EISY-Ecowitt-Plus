# Ecowitt Plus for eisy / IoX

Reads an **Ecowitt GW1100** gateway with a **WS90** weather sensor and a **WH57** lightning detector over the gateway's **local HTTP/JSON API**. No cloud account.

**Status: development (0.1.0).** Live weather parsing and monitoring use captures from a GW1100B running firmware 2.4.6. The live implementation has automated regression tests; deployment and end-to-end testing with real hardware are still required.

## Settings

* **simulation** - `true` (default) runs the built-in simulated station; `false` reads the real gateway.
* **gateway_host** - IP address or hostname of the GW1100 (used when simulation is `false`).

* **lightning_min_signal** - integer 1–4 (default 4). Minimum registered WH57 communication grade required for Valid lightning monitoring. Grade 0 or unavailable never qualifies. Changing the threshold resets continuous monitoring but preserves strike history. Invalid values prevent Valid monitoring, without disabling weather polling.
* **simulation_validity** - `false` (default) keeps simulated monitoring Invalid; `true` permits Valid status in simulation after verification conditions are met. Ignored in live mode. Use only with isolated test loads.

A notice banner is shown whenever the plugin is simulating. If `simulation` is `false` but `gateway_host` is empty, polling is unavailable; there is no simulation fallback. Invalid simulation settings also disable polling.

## Nodes

| Node | Properties |
|---|---|
| GW1100 Gateway | Gateway Status (Online/Offline), Indoor Temperature, Indoor Humidity, Absolute Pressure, Relative Pressure |
| WS90 Weather Sensor | Status, Temperature, Humidity, Feels Like, VPD, Dew Point, Wind Speed, Gust Speed, Day Wind Max, Solar Irradiance, UV Index, Wind Direction, 10 Min Avg Wind Direction, Rain Event, Rain Rate, Rain 24 Hours, Rain Day, Rain Week, Rain Month, Rain Year, Battery Level, Signal Level |
| WH57 Lightning Detector | Status, Lightning Strikes, Last Strike Distance, Hours Since Last Strike, Continuous Monitoring Hours, Lightning Monitoring Status, Battery Level, Signal Level |

Hours Since Last Strike appears in the program editor as **Duration**, to two decimals. The **Simulate Lightning Strike** controller button adds a fake strike in simulation mode (distances cycle 5, 12, 20, 8) so lightning programs can be tested.

## Local gateway interface

* `/get_livedata_info` provides WS90 measurements, the gateway indoor readings (`wh25`: `intemp`, `inhumi`, `abs`, `rel`), and the WH57 count, distance and local strike date/time.
* `/get_sensors_info?page=1` provides the registered WS90 (`wh90`, type 48) and WH57 (type 26) battery and communication grades. The gateway can retain lightning measurements, battery and RSSI after sensor communication stops.
* `/get_device_info` provides the gateway timezone (`tz_name`) and current local date/time. The plugin uses the named timezone to convert the strike timestamp to UTC, checks the two reported timestamp formats agree, and rejects future, ambiguous or nonexistent timestamps and gateway clocks differing by more than 120 seconds (the gateway reports its clock to minute precision).
* The outdoor readings are labelled WS90; other outdoor arrays are not identified or supported here. Gateway firmware other than the captured version has not been verified.

## Not yet included

Traditional tipping-bucket rain gauges, RSSI in dBm, multi-gateway support, and write/settings calls.

## Property ids and programs

IoX loads programs before plugins start. Standard IDs are used: `CLITEMP`, `CLIHUM`, `SPEED`, `WINDDIR`, `PULSCNT`, `DISTANC`, `DUR`, `TIME`, `ERR`, `ATMPRES`, `BARPRES`, `BATLVL` and `RFSS`. The original lightning IDs have been checked in simulation on eisy, including reboot. The added property definitions require an updated IoX profile and live validation. The WS90 also uses native IDs `DEWPT`, `GUST`, `SOLRAD`, `UV`, `RAINRT`, `PRECIP` and the built-in generic controls `GV0`–`GV8` for measurements without a dedicated standard name. No custom status IDs are necessary.

| WS90 additional property | IoX ID | Local HTTP field |
|---|---|---|
| Feels Like | GV0 | common_list: 3 |
| VPD | GV1 | common_list: 5 or 0x05 (kPa only) |
| Dew Point | DEWPT | common_list: 0x03 |
| Gust Speed | GUST | common_list: 0x0C |
| Day Wind Max | GV2 | common_list: 0x19 |
| Solar Irradiance | SOLRAD | common_list: 0x15 (W/m² only) |
| UV Index | UV | common_list: 0x17 |
| 10 Min Avg Wind Direction | GV3 | common_list: 0x6D |
| Rain Event | GV4 | piezoRain: 0x0D |
| Rain Rate | RAINRT | piezoRain: 0x0E |
| Rain 24 Hours | GV5 | piezoRain: 0x7C |
| Rain Day | PRECIP | piezoRain: 0x10 |
| Rain Week | GV6 | piezoRain: 0x11 |
| Rain Month | GV7 | piezoRain: 0x12 |
| Rain Year | GV8 | piezoRain: 0x13 |

The 10-minute wind direction and 24-hour rain mappings match the captured gateway field ordering and need a live comparison with the web interface (especially distinguishable nonzero rain totals). The gateway provides the calculated weather values and rain totals; the plugin does not independently calculate or accumulate them. Rain readings come only from `piezoRain`. Older firmware reporting heat index in the VPD field, or lux in the solar irradiance field, is not mislabelled as kPa or W/m². Missing/invalid optional readings retain the last reported value; the existing WS90 availability rule is unchanged.

## Battery and signal diagnostics

* Battery Level (`BATLVL`): native integer code 0–5 (5 is the highest battery grade); 6 is the gateway's DC-power code if reported. No percentage conversion.
* Signal Level (`RFSS`): native integer communication grade 0–4, not RSSI in dBm. Zero is a genuine reported loss-of-communication grade.
* Both use -1 for an unavailable, unregistered or unrecognized value (including battery code 9 and "--"). Battery readings may be cached even when signal falls to zero or becomes unavailable; a battery grade alone does not establish sensor freshness.
* The gateway weather fields and diagnostics use the existing poll requests. The WH57 default validity threshold is still 4 and can be configured via `lightning_min_signal`. WS90 status rules, watchdog and equipment restart logic are unchanged.

## Lightning monitoring and persistence

* `DUR`: hours since the latest retained strike evidence, truncated to two decimals. When no strike time is known, the initial display is zero and monitoring remains Invalid. A retained strike time can still be displayed during a communication interruption.
* `PULSCNT`: daily count as supplied by the gateway. A decrease can be a daily reset. A newer strike timestamp can occur with an unchanged daily count. A missing lightning section does not erase the retained count or timestamp.
* `TIME`: uninterrupted qualifying monitoring hours, measured with a monotonic clock. A new strike does not itself reset continuity.
* `ERR`: 0 = Valid, 1 = Invalid. In live mode, Valid requires a registered WH57 with a positive signal at or above the configured minimum (default 4), a trustworthy gateway clock, a known matching strike time, accepted persisted history and positive uninterrupted monitoring time. Simulation validity remains explicitly opt-in.
* Live WH57 Sensor Status is Online when its communication score is 1–4; 0, missing, or unknown is Offline. A score below the configured minimum is not sufficient for Valid monitoring. A change to the minimum resets continuity without discarding strike history. Signal is a gateway communication score, not a direct timestamp of the last received RF packet. It may take minutes to detect loss of communication.
* Polling is normally every 30 seconds. Invalid observations, network errors, a gap over 90 seconds or clock discrepancy over 5 seconds interrupt continuity. Continuity is not restored across process restarts.
* History is stored under `persist/` in separate `lightning_live.json` and `lightning_simulation.json` files. Pending strike evidence retained in memory during storage failure cannot be guaranteed to survive a crash.

IoX owns equipment control and the restart threshold. The plugin does not contain a six-hour restart timer. For isolated testing, require both DUR and TIME to meet the chosen threshold, ERR Valid, the independent freshness watchdog, the automatic-shutdown flag and the manual restart-enable switch. A stopped plugin cannot invalidate its own stale values.

Even signal 4 and valid timestamps do not prove that every strike was detected or that monitoring is uninterrupted between polls. Continue testing with isolated loads only; do not rely on this detector as sole lightning protection. Real hardware and live IoX automation must be verified before use.

## Units

Supported units follow what the gateway reports. Indoor temperature supports °F and °C; absolute and relative pressure support inHg, hPa, mb, kPa and mmHg, with two decimal places. WS90 VPD is reported to three decimal places in kPa; solar irradiance uses W/m²; UV is an integer index. Rain amounts use inches or mm, and rain rate uses in/hr or mm/hr. Missing or invalid indoor and optional outdoor measurements leave the last displayed value unchanged. Measurements requiring a recognized unit are skipped when that unit is missing or unknown.

## Requirements

The Python standard library is used for HTTP and timezone conversion. The Python environment must provide IANA timezone data (system zoneinfo or the tzdata package).

## License Notice

This plugin's development referenced the following source(s), whose license is not on the standard permissive allowlist. Review their license terms before relying on or redistributing this plugin:

- [GitHub - Millardiang/weewx-ecowittGateway · GitHub](https://github.com/Millardiang/weewx-ecowittGateway) -- license: GPL-3.0

See LICENSE.md for full third-party attribution.
