# CLAUDE.md

Guidance for Claude Code (claude.ai/code) working in this repository.

## What this is

A single-file Python 3.12 Prometheus exporter (`exporter.py`) that scrapes Android devices over ADB TCP and serves `/metrics` on port 9101. Optionally drains logcat to Loki. No APK is installed on the devices — all metrics are read via shell commands over the ADB protocol using `adb-shell`.

## Build & run

There are no tests or lint config. The "build" is the Docker image.

```bash
docker compose -f docker-compose.example.yml up -d --build
docker compose -f docker-compose.example.yml logs -f
```

Config is entirely env vars; see `.env.example`. The ADB private key must be pre-authorized on each device (interactive prompt on first connect) — the exporter cannot approve it headlessly.

## Architecture — three things to know before editing

1. **Single batched shell per scrape.** `AdbDeviceCollector.collect()` issues one `shell()` call that concatenates ~13 commands separated by `echo '---SEP---'`, then splits the result and dispatches each chunk to a `_parse_*` method. Adding a metric means: append a command (with its `---SEP---` marker) in the same order, add a `_parse_X` method, and append a corresponding `lines.extend(...)` at the new index. **Order is positional**, not keyed.

2. **asyncio loop on a background thread, blocking HTTP server on the main thread.** `main()` spawns an event loop in a daemon thread; `MetricsHandler.do_GET` marshals coroutines onto it via `asyncio.run_coroutine_threadsafe`. Don't call async code directly from the handler, and don't block indefinitely inside coroutines — a stuck device would hang `/metrics`.

3. **Sticky connections with lazy reconnect.** `AdbDeviceCollector` keeps `self._device` across scrapes; `_shell` clears it on any exception so the next call reconnects. A device being offline must never raise out of `collect_all()` — it should produce `android_up{device=...} 0` and nothing else. `MetricsCollector.collect_all` swallows per-device exceptions for the same reason.

The Loki log drain (`drain_logs`) runs as a periodic task on the same event loop and uses `urllib.request` synchronously with a 5s timeout; acceptable because it's cadence-bounded, but aware it briefly blocks the loop.

## Coupled files

- `dashboard.json` — Grafana dashboard that queries these metrics. If you rename or add a metric, update its panel queries. The datasource UID is templated as `PROMETHEUS_DS_UID` and must be replaced on import.
