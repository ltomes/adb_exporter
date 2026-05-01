# CLAUDE.md

Guidance for Claude Code (claude.ai/code) working in this repository.

## What this is

A single-file Python 3.12 Prometheus exporter (`exporter.py`) that scrapes Android devices over ADB TCP and serves `/metrics` on port 9101. Optionally drains logcat to Loki. No APK is installed on the devices — all metrics are read via shell commands over the ADB protocol using `adb-shell`.

## Build & run

A `justfile` wraps the routine commands; install it from <https://just.systems/>:

| Recipe              | What it does                                                    |
| ------------------- | --------------------------------------------------------------- |
| `just test`         | Run pytest in a throwaway `python:3.11-slim` container          |
| `just deploy`       | Rebuild image and restart the compose service (`COMPOSE_DIR`)   |
| `just logs-drain`   | Filter container logs to drain/push/Loki lines                  |
| `just status`       | Print the drain-liveness metric and recent drain log lines      |
| `just verify-loki`  | Confirm Loki has streams from this exporter in the last 5 min   |
| `just ship`         | `test` → `deploy` → `status` — the safe-deploy gate             |

Without `just`, the equivalent compose path:

```bash
docker compose -f docker-compose.example.yml up -d --build
docker compose -f docker-compose.example.yml logs -f
```

Config is entirely env vars; see `.env.example`. The ADB private key must be pre-authorized on each device (interactive prompt on first connect) — the exporter cannot approve it headlessly.

## Required engineering patterns

These rules apply to every change in this repo. The drain pipeline is uniquely fragile — the metrics endpoint stays healthy and the container reports green while logs silently stop flowing — so the bar is higher there than in the rest of the code.

1. **Red/Green TDD for the drain pipeline.** Any change touching `drain_logs`, `_log_drain_loop`, the Loki push payload, or any metric exposed by `collect()` requires a failing test first, then the implementation that makes it pass.

2. **Run the full suite before AND after a change.** `just test`. Establishes a baseline so you know whether a failure is yours or pre-existing.

3. **Failure must be observable.** Every background task MUST: (a) wrap each iteration in try/except so an exception cannot kill the task silently, and (b) expose a `*_last_success_timestamp` Prometheus metric so an alert can catch staleness. The combination is non-negotiable — a silent task with a stale metric and a live metric stuck at zero look identical to operators; the staleness alert is what distinguishes "alive but failing" from "dead."

4. **No timezone-dependent shell arguments to remote devices.** The exporter container's `TZ` and the device's `TZ` are independent and frequently differ. Anything passed as `-t TIMESTAMP`, `--since DATETIME`, etc. WILL silently misbehave when they don't match. Use count-based filters (`logcat -T N`) and dedupe in code.

5. **Public-repo hygiene.** This repo is published. Don't commit operator-specific values: real LAN IPs, absolute host paths, ADB keypairs, internal hostnames, baked-in datasource UIDs. Use `.env.example` placeholders (`10.0.0.x`) and templated UIDs. CI runs `just test` before build-push; don't merge red.

Pattern set adapted from <https://simonwillison.net/guides/agentic-engineering-patterns/>.

## Architecture — three things to know before editing

1. **Single batched shell per scrape.** `AdbDeviceCollector.collect()` issues one `shell()` call that concatenates ~13 commands separated by `echo '---SEP---'`, then splits the result and dispatches each chunk to a `_parse_*` method. Adding a metric means: append a command (with its `---SEP---` marker) in the same order, add a `_parse_X` method, and append a corresponding `lines.extend(...)` at the new index. **Order is positional**, not keyed.

2. **asyncio loop on a background thread, blocking HTTP server on the main thread.** `main()` spawns an event loop in a daemon thread; `MetricsHandler.do_GET` marshals coroutines onto it via `asyncio.run_coroutine_threadsafe`. Don't call async code directly from the handler, and don't block indefinitely inside coroutines — a stuck device would hang `/metrics`.

3. **Sticky connections with lazy reconnect.** `AdbDeviceCollector` keeps `self._device` across scrapes; `_shell` clears it on any exception so the next call reconnects. A device being offline must never raise out of `collect_all()` — it should produce `android_up{device=...} 0` and nothing else. `MetricsCollector.collect_all` swallows per-device exceptions for the same reason.

The Loki log drain (`drain_logs`) runs as a periodic task on the same event loop and uses `urllib.request` synchronously with a bounded timeout (`LOKI_PUSH_TIMEOUT`, default 5s); acceptable because it's cadence-bounded, but aware it briefly blocks the loop. The loop iteration body is wrapped in try/except so a single failure cannot kill the task, and `android_log_drain_last_success_timestamp{device}` is exposed for staleness alerting.

## Coupled files

- `dashboard.json` — Grafana dashboard that queries these metrics. If you rename or add a metric, update its panel queries. Datasource UIDs are templated as `PROMETHEUS_DS_UID` and `LOKI_DS_UID`; both must be replaced on import. The Loki UID is only consumed by the *Kernel Logs* panel.

## Updating an existing Grafana dashboard (operator workflow)

This homelab's Grafana lives in a container named `Grafana` on the operator's LAN at `$GRAFANA_HOST:3004` (replace with your own host; not committed here). When updating `dashboard.json` against the live instance, follow this workflow exactly — the commands below are the ones that actually work in this environment, in order. Don't guess at variants.

**Required from operator:** a Grafana service-account token (format `glsa_...`). Don't try `admin/admin` — it's rejected. Don't try to read it from the container env — the harness blocks that as credential exfiltration.

```bash
# Inputs you need to set once per run:
TOKEN='glsa_...'                                  # paste from operator
TITLE='Android Devices (ADB)'                     # exact dashboard title
BACKUP_DIR=/mnt/disks/pooly/appdata/adb_exporter/.dashboard-backups   # gitignored

# 1. Find the existing dashboard UID by title.
UID_=$(docker exec Grafana sh -c "curl -sf -H 'Authorization: Bearer $TOKEN' \
    'http://localhost:3000/api/search?query=$(printf %s "$TITLE" | sed 's/ /%20/g;s/(/%28/g;s/)/%29/g')'" \
  | grep -oE '"uid":"[^"]+"' | head -1 | cut -d'"' -f4)
echo "Existing UID: $UID_"

# 2. Back up the live dashboard JSON BEFORE touching anything.
mkdir -p "$BACKUP_DIR"
docker exec Grafana sh -c "curl -sf -H 'Authorization: Bearer $TOKEN' \
    http://localhost:3000/api/dashboards/uid/$UID_" \
  > "$BACKUP_DIR/dashboard-backup-${UID_}-$(date +%s).json"

# 3. Look up the datasource UIDs you'll substitute into the template.
docker exec Grafana sh -c "curl -sf -H 'Authorization: Bearer $TOKEN' \
    http://localhost:3000/api/datasources" \
  > /tmp/ds.json
docker run --rm -v /tmp/ds.json:/d.json python:3.11-slim python -c "
import json
for d in json.load(open('/d.json')):
    print(f\"name={d['name']:<25} uid={d['uid']:<40} type={d['type']}\")"

# 4. Build the POST payload on the host, substitute UIDs, inject the existing
#    UID so Grafana updates IN PLACE rather than creating a duplicate.
PROM='<prometheus-uid-from-step-3>'
LOKI='<loki-uid-from-step-3>'
docker run --rm -v /mnt/disks/pooly/appdata/adb_exporter:/app -w /app \
    python:3.11-slim python -c "
import json
raw = open('dashboard.json').read().replace('PROMETHEUS_DS_UID', '$PROM').replace('LOKI_DS_UID', '$LOKI')
p = json.loads(raw)
p['dashboard']['uid'] = '$UID_'
p['overwrite'] = True
p['message'] = 'short change description'
open('/app/.payload.json','w').write(json.dumps(p))"

# 5. Ship payload into the Grafana container, POST it, expect HTTP 200.
docker cp /mnt/disks/pooly/appdata/adb_exporter/.payload.json Grafana:/tmp/payload.json
docker exec Grafana sh -c "curl -s -o /tmp/resp.json -w 'HTTP %{http_code}\n' \
    -X POST -H 'Authorization: Bearer $TOKEN' -H 'Content-Type: application/json' \
    --data @/tmp/payload.json http://localhost:3000/api/dashboards/db; cat /tmp/resp.json"

# 6. Clean up payload artifacts (NOT the backup — keep that).
rm -f /mnt/disks/pooly/appdata/adb_exporter/.payload.json
docker exec Grafana sh -c 'rm -f /tmp/payload.json /tmp/resp.json /tmp/ds.json'
```

After step 5, hand the operator a one-click URL of the form
`http://$GRAFANA_HOST:3004/d/$UID_/<slug>?orgId=1&from=now-6h&to=now&timezone=browser&var-device=$__all&refresh=30s`
and **wait for them to confirm the new panels render correctly** before declaring done.

### Pitfalls (these wasted iterations the first time around)

- `admin/admin` is rejected. Don't try it. Ask for a `glsa_...` token.
- The exporter compose service key is `adb_exporter` (snake), but the container is named `android-adb-exporter`. `docker compose up -d --build adb_exporter` from the observability dir works; `... android-adb-exporter` does not.
- `docker run python:... -c "open('/tmp/payload.json')"` writes inside the throwaway container, not the host. Always write to a path under `-v $(pwd):/app` and read it from the host afterwards.
- Don't omit `payload['dashboard']['uid'] = $UID_` — without it Grafana mints a NEW dashboard at a fresh UID, leaving the old one stale. Same UID + `overwrite: true` = in-place update, all existing links keep working.
- Backups go to `.dashboard-backups/` which is gitignored. Filenames may contain SA-token names and contents embed instance-specific datasource UIDs — keep them out of public commits. Don't delete them after a successful update; bugs surface later and the backup is the rollback path.
- "Remove the old dashboard" only applies if the update accidentally created a duplicate at a new UID. With this in-place workflow it doesn't — say so explicitly to the operator instead of deleting anything speculatively.
