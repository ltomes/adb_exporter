# adb_exporter

[![build and publish](https://github.com/ltomes/adb_exporter/actions/workflows/release.yml/badge.svg)](https://github.com/ltomes/adb_exporter/actions/workflows/release.yml)
[![release](https://img.shields.io/github/v/release/ltomes/adb_exporter?sort=semver)](https://github.com/ltomes/adb_exporter/releases)
[![license](https://img.shields.io/github/license/ltomes/adb_exporter)](LICENSE)

A Prometheus exporter that scrapes Android devices over ADB TCP and exposes system metrics on `/metrics`. **No APK is installed on the device** — every metric is read with shell commands over the ADB protocol, so the same exporter works against phones, tablets, set-top boxes (Shield, Fire TV, etc.), Chromecast with Google TV, and other Android-based hardware.

Optionally ships per-device logcat (crash / boot / error streams) to Loki.

![Android Devices (ADB) Grafana dashboard](examples/grafana/grafana-dashboard.png)

## Metrics exposed

Each metric is labeled with `device="<name>"` (and `host="<ip>"` where useful):

| Metric | Source |
|---|---|
| `android_up` | reachability (1/0) |
| `android_cpu_jiffies_total{mode}` | `/proc/stat` |
| `android_cpu_freq_mhz{cpu}` | `/sys/devices/system/cpu/*/cpufreq/scaling_cur_freq` |
| `android_load1`, `android_load5`, `android_load15` | `/proc/loadavg` |
| `android_memory_bytes{type}` | `/proc/meminfo` |
| `android_disk_bytes_{total,used,available}{mount}` | `df /data` |
| `android_network_{receive,transmit}_{bytes,packets}_total{interface}` | `/proc/net/dev` |
| `android_battery_level`, `_temperature_celsius`, `_voltage_mv`, `_status`, `_health` | `dumpsys battery` |
| `android_temperature_celsius{sensor}`, `android_thermal_status{sensor}`, `android_cooling_device{name}` | `dumpsys thermalservice` |
| `android_uptime_seconds`, `android_awake`, `android_foreground_app{package}` | `/proc/uptime`, `dumpsys power`, `dumpsys activity` |
| `android_boot_reason{reason}`, `android_boot_id{boot_id}` | `getprop`, `/proc/sys/kernel/random/boot_id` |

## Quickstart

### 1. Enable ADB over network on each device

On the Android device:

- Enable **Developer options** (tap *Build number* seven times in Settings → About).
- Turn on **USB debugging**.
- Set **ADB over network** / **Wireless debugging** to on (location varies by Android version).
- Note the device's IP address.

### 2. Generate an ADB keypair

Install the Android platform-tools (which provide `adb`) on any workstation, then:

```bash
mkdir -p keys
adb keygen ./keys/adbkey
```

This produces `keys/adbkey` (private) and `keys/adbkey.pub` (public). ADB uses a custom public-key format, so `adb keygen` is the reliable way to create it — don't try to substitute `openssl` or `ssh-keygen`.

### 3. Authorize the key on each device (one-time, interactive)

The exporter cannot accept the on-device authorization prompt — it must be approved before headless scraping works. From a workstation that has `adb` installed and the same key in `~/.android/`:

```bash
cp keys/adbkey keys/adbkey.pub ~/.android/
adb kill-server
adb connect <device-ip>:5555
# Approve the "Allow USB debugging?" dialog on the device.
# Tick "Always allow from this computer" before approving.
adb devices   # should show "device", not "unauthorized"
```

After this, the exporter can connect headlessly using the same key.

### 4. Configure and run

```bash
cp .env.example .env
$EDITOR .env                # set ADB_DEVICES and any optional vars

# The container runs as the distroless nonroot user (UID 65532). Make the
# ADB key readable by that UID before first start:
sudo chown 65532:65532 keys/adbkey keys/adbkey.pub

docker compose -f docker-compose.example.yml up -d --build
curl http://localhost:9101/metrics
```

### 5. Scrape from Prometheus

A drop-in job is in [`examples/prometheus/scrape.yml`](examples/prometheus/scrape.yml):

```yaml
scrape_configs:
  - job_name: adb_exporter
    scrape_interval: 30s
    scrape_timeout: 15s
    static_configs:
      - targets: ['adb-exporter:9101']
```

Starter alert rules live in [`examples/prometheus/alerts.yml`](examples/prometheus/alerts.yml) (device down, battery low, thermal, unexpected reboot, disk full).

## Configuration

All configuration is via environment variables (see `.env.example` for full descriptions):

| Variable | Default | Notes |
|---|---|---|
| `ADB_DEVICES` | *required* | `name:host:port:keypath[:drain]`, comma-separated |
| `LISTEN_PORT` | `9101` | Metrics port inside the container |
| `HOST_PORT` | `9101` | Port published on the host (compose only) |
| `SCRAPE_TIMEOUT` | `10` | Per-scrape timeout, seconds |
| `LOG_LEVEL` | `INFO` | Exporter log verbosity — `DEBUG` for ADB troubleshooting |
| `LOG_DRAIN` | `false` | Global default for shipping logcat to Loki |
| `LOG_DRAIN_POLL_INTERVAL` | `60` | Seconds between log drains |
| `LOKI_URL` | `http://loki:3100` | Loki push base URL |
| `LOKI_TENANT_ID` | *(unset)* | Sets `X-Scope-OrgID` for multi-tenant Loki / Grafana Cloud |
| `LOKI_BASIC_AUTH` | *(unset)* | `user:password` for HTTP basic auth |
| `LOKI_BEARER_TOKEN` | *(unset)* | Bearer token; takes precedence over basic auth |

The fifth field of each `ADB_DEVICES` entry (`drain`) overrides `LOG_DRAIN` per device.

## Loki log drain (optional)

When `LOG_DRAIN=true`, the exporter periodically calls `logcat -d` for the `crash` and `events` (`boot_progress_start`) buffers and the most recent 100 error lines, then pushes them to Loki as separate streams labeled:

```
{job="adb_exporter", device="<name>", host="<ip>", category="crash|boot|error"}
```

No log files are written to disk.

![Exporter logs visible in Grafana Logs Explorer](examples/grafana/grafana-logs.png)

### Enabling the drain

```bash
# 1. Flip the flag (or set the 5th field per-device in ADB_DEVICES).
LOG_DRAIN=true
LOKI_URL=http://loki:3100
```

For **self-hosted Loki with `auth_enabled: true`** (which only enforces header presence, not credentials), `LOKI_TENANT_ID` alone is enough:

```bash
LOKI_URL=http://loki:3100
LOKI_TENANT_ID=homelab
```

For **Grafana Cloud** or any Loki fronted by a reverse proxy that requires real auth, also set one of `LOKI_BEARER_TOKEN` / `LOKI_BASIC_AUTH`:

```bash
LOKI_URL=https://logs-prod-us-central1.grafana.net
LOKI_TENANT_ID=123456
LOKI_BASIC_AUTH=123456:glc_eyJ...   # Grafana Cloud uses instance-id:api-key
```

Bearer takes precedence over basic auth if both are set. Restart the container after changing these; the drain loop will log `Log drain enabled: poll=60s, loki=...` on boot. Set `LOG_LEVEL=DEBUG` to see per-cycle `Pushed N log lines` confirmations.

## Grafana dashboard

`dashboard.json` is a ready-to-import dashboard. Before importing, replace the placeholder datasource UID:

```bash
sed -i 's/PROMETHEUS_DS_UID/<your-prom-datasource-uid>/g' dashboard.json
```

You can find the UID at *Grafana → Connections → Data sources → (your Prometheus) → URL bar*.

### Provisioning (optional)

If you run Grafana with file-based provisioning, two starter files are in [`examples/grafana/`](examples/grafana/):

- `datasource.yml` — Prometheus datasource with UID `prometheus`
- `dashboards.yml` — dashboard provider pointing at `/var/lib/grafana/dashboards`

Bake the dashboard with that fixed UID and place it where the provider points:

```bash
sed 's/PROMETHEUS_DS_UID/prometheus/g' dashboard.json > /var/lib/grafana/dashboards/adb_exporter.json
```

## Security notes

- The container image is [distroless](https://github.com/GoogleContainerTools/distroless) — no shell, no package manager, no busybox. The example compose file additionally sets `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, and `pids_limit`. The exporter writes nothing to disk, holds no state, and needs zero Linux capabilities.
- **`/metrics` is unauthenticated.** Standard for Prometheus exporters — keep the port on a trusted network or front it with a reverse proxy that requires auth if you expose it.
- The ADB key is the only credential. Treat `keys/adbkey` like an SSH private key. Anyone with it can issue arbitrary shell commands as `shell` on every authorized device. Consider one key per device if you have devices of varying trust.
- Device-reported strings (package names, boot reasons, thermal sensor names) are sanitized before being emitted as Prometheus label values, so a compromised device cannot inject synthetic metric lines.

## License

MIT — see [LICENSE](LICENSE).
