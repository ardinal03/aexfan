# AEXFan IPC Protocol (NDJSON v1)

Local Unix Domain Socket: `/run/aexfan/control.sock`
- Permissions: `0660 root:aexdeck-fan`
- Peer verification: `SO_PEERCRED` (allows `root`, daemon owner UID, or members of `aexdeck-fan` without `sudo`).
- Framing: **NDJSON** (one compact strict JSON object terminated by `\n`; `NaN`/`Infinity` constants are rejected).

## Commands (Request -> Response)

### 1. `status`
Request:
```json
{"v":1,"cmd":"status"}
```
Response:
```json
{
  "v": 1,
  "ok": true,
  "data": {
    "version": "1.0.0",
    "pid": 1234,
    "profile": "balanced",
    "profile_code": "B",
    "last_ac_profile": "balanced",
    "fan_mode": "curve",
    "max_remaining_sec": null,
    "backend": "ec",
    "supports_curve": true,
    "failsafe_active": false,
    "ac_online": true,
    "temps": {"cpu": 56.2, "dgpu": 44.0, "igpu": 49.0, "chassis": 48.0},
    "max_temp_c": 56.2,
    "hotspot_sensor": "cpu",
    "latched_temp_c": 56.2,
    "cpu_watts": 14.2,
    "gpu_watts": 6.4,
    "gpu_runtime_status": "active",
    "rpms": {"fan1": 2400, "fan2": 2400},
    "target_pct": 35.0,
    "fan2_target_pct": 35.0,
    "hwmon_mode": "auto (2)",
    "platform_profile": "balanced",
    "cpu_governor": "schedutil",
    "cpu_boost": true,
    "load_1m": 0.84,
    "ts": 1766329200
  }
}
```

### 2. `set_profile`
Allowed values: `silent`, `balanced`, `performance` (alias: `perf`).
```json
{"v":1,"cmd":"set_profile","profile":"performance"}
```

### 3. `set_fan_mode`
Allowed values: `curve`, `bios` (alias: `auto`), `max`. Optional `duration_sec` (`15..3600`) for timed `max` cool-down that auto-returns to `curve`:
```json
{"v":1,"cmd":"set_fan_mode","mode":"max","duration_sec":180}
```

### 4. `get_config`
Returns safe read-only active fan curves and thermal thresholds (used by the AEXFan GNOME UI curve preview):
```json
{"v":1,"cmd":"get_config"}
```
Response:
```json
{
  "v": 1,
  "ok": true,
  "data": {
    "default_profile": "balanced",
    "battery_profile": "silent",
    "auto_profile_on_battery": true,
    "ec_curve_enabled": true,
    "ec_max_rpm": 5500,
    "gpu_d3_fan2_ratio": 0.75,
    "curve_hysteresis_c": 5.0,
    "curve_min_step_pct": 4.0,
    "high_temp_c": 85.0,
    "low_temp_c": 75.0,
    "emergency_temp_c": 92.0,
    "control_use_chassis_temp": false,
    "poll_interval_sec": 2.0,
    "curves": {
      "silent": [[45.0, 0.0], [85.0, 65.0]],
      "balanced": [[45.0, 0.0], [90.0, 100.0]],
      "performance": [[40.0, 25.0], [86.0, 100.0]]
    }
  }
}
```

### 5. `reload`
Reloads `/etc/aexfan/config.json` live:
```json
{"v":1,"cmd":"reload"}
```

### 6. `subscribe` (Live Push Stream for AEXDeck / Tray / GNOME UI)
Send once on a persistent connection:
```json
{"v":1,"cmd":"subscribe"}
```
Daemon immediately replies with `{"v":1,"ok":true,"event":"status","data":{...}}` and then pushes `{"v":1,"event":"status","data":{...}}` on every poll tick or state transition.

## Go Client Snippet (for AEXDeck)
```go
conn, err := net.DialTimeout("unix", "/run/aexfan/control.sock", 2*time.Second)
if err != nil {
    return err
}
defer conn.Close()
_, _ = conn.Write([]byte(`{"v":1,"cmd":"set_profile","profile":"performance"}` + "\n"))
line, _ := bufio.NewReader(conn).ReadBytes('\n')
// parse JSON response
```
