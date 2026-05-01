"""Prometheus exporter for Android devices via ADB.

Connects to Android devices over ADB and exposes system metrics
for Prometheus to scrape. No APK install needed on the devices.

Features:
  - CPU, memory, disk, network, battery, load average metrics
  - Wake/sleep state, foreground app, boot reason tracking
  - Optional: ship logcat (crash / boot / error) to Loki; no log files
    are written to disk
"""

import asyncio
import base64
import logging
import os
import re
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

_LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
)
_LOGGER = logging.getLogger(__name__)

# Config from environment
DEVICES_ENV = os.environ.get("ADB_DEVICES", "")  # "name:host:port:keypath,..."
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "9101"))
SCRAPE_TIMEOUT = int(os.environ.get("SCRAPE_TIMEOUT", "10"))

# Log drain config
LOG_DRAIN_ENABLED = os.environ.get("LOG_DRAIN", "false").lower() in ("true", "1", "yes")
LOG_DRAIN_POLL_INTERVAL = int(os.environ.get("LOG_DRAIN_POLL_INTERVAL", "60"))  # seconds
LOKI_URL = os.environ.get("LOKI_URL", "http://loki:3100")  # Loki push endpoint
LOKI_TENANT_ID = os.environ.get("LOKI_TENANT_ID", "")  # multi-tenant Loki / Grafana Cloud
LOKI_BASIC_AUTH = os.environ.get("LOKI_BASIC_AUTH", "")  # "user:password"
LOKI_BEARER_TOKEN = os.environ.get("LOKI_BEARER_TOKEN", "")  # mutually exclusive with basic auth
LOKI_PUSH_TIMEOUT = float(os.environ.get("LOKI_PUSH_TIMEOUT", "5"))  # seconds; bounds the blocking urlopen call

# Per-poll cap on lines pulled from each logcat buffer. Crash and event buffers are
# sparse; main error buffer is high-volume — tune per device traffic. In-process
# dedup means raising these only costs memory on the device->wire hop.
LOGCAT_TAIL_CRASH = int(os.environ.get("LOGCAT_TAIL_CRASH", "200"))
LOGCAT_TAIL_BOOT = int(os.environ.get("LOGCAT_TAIL_BOOT", "50"))
LOGCAT_TAIL_ERROR = int(os.environ.get("LOGCAT_TAIL_ERROR", "200"))
# Kernel buffer drain — only used on devices whose capability probe (see
# AdbDeviceCollector._probe_capabilities) finds `logcat -b kernel` readable
# by the shell uid. Many stock OEM builds (e.g. Nvidia Shield) leave it empty.
LOGCAT_TAIL_KERNEL = int(os.environ.get("LOGCAT_TAIL_KERNEL", "200"))


def _loki_headers() -> dict[str, str]:
    """Build headers for Loki push requests from configured auth env."""
    headers = {"Content-Type": "application/json"}
    if LOKI_TENANT_ID:
        headers["X-Scope-OrgID"] = LOKI_TENANT_ID
    if LOKI_BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {LOKI_BEARER_TOKEN}"
    elif LOKI_BASIC_AUTH:
        encoded = base64.b64encode(LOKI_BASIC_AUTH.encode()).decode()
        headers["Authorization"] = f"Basic {encoded}"
    return headers


_LABEL_TRANS = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": " ", "\r": " "})


def _sanitize_label(value: str) -> str:
    """Escape a string for safe inclusion in a Prometheus label value.

    Prometheus exposition format requires `\\`, `"` and `\\n` to be escaped.
    Untrusted device output (package names, boot reasons, etc.) flows into
    label values, so this guards against metric-line injection.
    """
    return value.translate(_LABEL_TRANS)


def parse_devices(env: str) -> list[dict]:
    """Parse ADB_DEVICES env var into device configs.

    Format: name:host:port:keypath:drain,name:host:port:keypath:drain
    The drain field is optional (true/false). Defaults to the global LOG_DRAIN setting.
    """
    devices = []
    for entry in env.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) < 3:
            _LOGGER.warning("Skipping malformed device entry: %s", entry)
            continue
        drain_str = parts[4].strip().lower() if len(parts) > 4 else ""
        if drain_str in ("true", "1", "yes"):
            drain = True
        elif drain_str in ("false", "0", "no"):
            drain = False
        else:
            drain = LOG_DRAIN_ENABLED  # fall back to global setting
        devices.append({
            "name": parts[0],
            "host": parts[1],
            "port": int(parts[2]) if len(parts) > 2 else 5555,
            "key_path": parts[3] if len(parts) > 3 else "/keys/adbkey",
            "drain": drain,
        })
    return devices


class AdbDeviceCollector:
    """Collects metrics from a single Android device via ADB."""

    def __init__(self, name: str, host: str, port: int, key_path: str, drain: bool = False):
        self.name = name
        self.host = host
        self.port = port
        self.key_path = key_path
        self.drain_enabled = drain
        self._device = None
        self._connected = False
        self._last_dmesg_ts: float = 0.0
        self._last_log_line: dict[str, str | None] = {}
        self._last_drain_success_ts: float = 0.0
        # Capability flags. Set by _probe_capabilities() after each successful
        # connect; preserved across reconnect failures so the metric doesn't
        # flap. Kernel-log readability varies by OEM build, not by uptime.
        self._kernel_log_available: bool = False

    async def connect(self) -> bool:
        try:
            from adb_shell.adb_device_async import AdbDeviceTcpAsync
            from adb_shell.auth.sign_pythonrsa import PythonRSASigner

            signer = PythonRSASigner.FromRSAKeyPath(self.key_path)
            self._device = AdbDeviceTcpAsync(self.host, self.port)
            await self._device.connect(rsa_keys=[signer], auth_timeout_s=10)
            self._connected = True
            _LOGGER.info("Connected to %s (%s:%d)", self.name, self.host, self.port)
            await self._probe_capabilities()
            return True
        except Exception as err:
            _LOGGER.warning("Connection to %s failed: %s", self.name, err)
            self._connected = False
            self._device = None
            return False

    async def _probe_capabilities(self) -> None:
        """Probe the device for optional log-source capabilities.

        Currently detects whether ``logcat -b kernel`` is readable to the
        shell uid (gid ``log``). Some OEM builds — confirmed on Nvidia Shield
        — leave the kernel buffer empty/closed off, while others (e.g. various
        MediaTek devices) expose it without root. Re-runs on each successful
        connect; preserves the prior value if the probe shell call fails so
        the capability metric doesn't flap during transient connection drops.
        """
        out = await self._shell("logcat -b kernel -d -T 1 2>&1")
        if out is None:
            return  # shell failed — keep prior known state
        text = out.strip()
        # Empty output is treated as "not available" — devices with the buffer
        # wired up always have boot-time kernel chatter present, so a truly
        # empty result reliably indicates the buffer is closed to this uid.
        self._kernel_log_available = bool(
            text
            and "Permission denied" not in text
            and "unknown buffer" not in text
            and "unrecognized" not in text
        )

    async def _shell(self, cmd: str) -> str | None:
        if not self._connected or not self._device:
            if not await self.connect():
                return None
        try:
            return await asyncio.wait_for(
                self._device.shell(cmd), timeout=SCRAPE_TIMEOUT
            )
        except Exception:
            # Includes asyncio.TimeoutError — drop the connection so the
            # next call reconnects rather than reusing a wedged one.
            self._connected = False
            self._device = None
            return None

    async def collect(self) -> str:
        """Collect all metrics and return Prometheus text format."""
        result = await self._shell(
            "cat /proc/stat | head -1; "
            "echo '---SEP---'; "
            "cat /proc/meminfo | head -10; "
            "echo '---SEP---'; "
            "cat /proc/uptime; "
            "echo '---SEP---'; "
            "dumpsys battery 2>/dev/null | grep -E 'level|temperature|status|health|voltage'; "
            "echo '---SEP---'; "
            "df /data 2>/dev/null | tail -1; "
            "echo '---SEP---'; "
            "cat /proc/net/dev 2>/dev/null | grep -E 'wlan0|eth0'; "
            "echo '---SEP---'; "
            "cat /proc/loadavg; "
            "echo '---SEP---'; "
            "dumpsys power 2>/dev/null | grep mWakefulness; "
            "echo '---SEP---'; "
            "dumpsys activity activities 2>/dev/null | grep mResumedActivity; "
            "echo '---SEP---'; "
            "getprop sys.boot.reason 2>/dev/null; "
            "echo '---SEP---'; "
            "cat /proc/sys/kernel/random/boot_id 2>/dev/null; "
            "echo '---SEP---'; "
            "dumpsys thermalservice 2>/dev/null; "
            "echo '---SEP---'; "
            "cat /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq 2>/dev/null"
        )

        if not result:
            return self._up_metric(0)

        parts = result.split("---SEP---")
        lines = [self._up_metric(1)]
        dev = _sanitize_label(self.name)

        if len(parts) > 0:
            lines.extend(self._parse_cpu(dev, parts[0].strip()))
        if len(parts) > 1:
            lines.extend(self._parse_memory(dev, parts[1].strip()))
        if len(parts) > 2:
            lines.extend(self._parse_uptime(dev, parts[2].strip()))
        if len(parts) > 3:
            lines.extend(self._parse_battery(dev, parts[3].strip()))
        if len(parts) > 4:
            lines.extend(self._parse_disk(dev, parts[4].strip()))
        if len(parts) > 5:
            lines.extend(self._parse_network(dev, parts[5].strip()))
        if len(parts) > 6:
            lines.extend(self._parse_loadavg(dev, parts[6].strip()))
        if len(parts) > 7:
            lines.extend(self._parse_wakefulness(dev, parts[7].strip()))
        if len(parts) > 8:
            lines.extend(self._parse_foreground_app(dev, parts[8].strip()))
        if len(parts) > 9:
            lines.extend(self._parse_boot_reason(dev, parts[9].strip()))
        if len(parts) > 10:
            lines.extend(self._parse_boot_id(dev, parts[10].strip()))

        # Thermal
        if len(parts) > 11:
            lines.extend(self._parse_thermal(dev, parts[11].strip()))

        # CPU frequency
        if len(parts) > 12:
            lines.extend(self._parse_cpu_freq(dev, parts[12].strip()))

        # Log drain liveness — alert on staleness via Prometheus.
        if self.drain_enabled:
            lines.append(
                f'android_log_drain_last_success_timestamp{{device="{dev}"}} '
                f'{self._last_drain_success_ts}'
            )

        # Capability metric: informational, exposed regardless of drain config
        # so fleet queries can see which devices' kernel buffer is readable.
        lines.append(
            f'android_kernel_log_available{{device="{dev}"}} '
            f'{1 if self._kernel_log_available else 0}'
        )

        return "\n".join(lines) + "\n"

    def _up_metric(self, value: int) -> str:
        dev = _sanitize_label(self.name)
        host = _sanitize_label(self.host)
        return f'android_up{{device="{dev}",host="{host}"}} {value}'

    def _parse_cpu(self, dev: str, text: str) -> list[str]:
        m = re.match(r"cpu\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", text)
        if not m:
            return []
        labels = ["user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal"]
        lines = []
        for i, label in enumerate(labels):
            jiffies = int(m.group(i + 1))
            lines.append(f'android_cpu_jiffies_total{{device="{dev}",mode="{label}"}} {jiffies}')
        return lines

    def _parse_memory(self, dev: str, text: str) -> list[str]:
        lines = []
        for line in text.split("\n"):
            m = re.match(r"(\w+):\s+(\d+)\s+kB", line)
            if m:
                key = m.group(1)
                val_bytes = int(m.group(2)) * 1024
                metric_name = key.lower()
                lines.append(f'android_memory_bytes{{device="{dev}",type="{metric_name}"}} {val_bytes}')
        return lines

    def _parse_uptime(self, dev: str, text: str) -> list[str]:
        parts = text.split()
        if len(parts) >= 1:
            return [f'android_uptime_seconds{{device="{dev}"}} {parts[0]}']
        return []

    def _parse_battery(self, dev: str, text: str) -> list[str]:
        # Match only lines starting with the exact key — `dumpsys battery`
        # also emits `Max charging voltage:` etc. which collided with voltage:.
        fields = {
            "level": ("android_battery_level", None),
            "temperature": ("android_battery_temperature_celsius", lambda v: int(v) / 10.0),
            "voltage": ("android_battery_voltage_mv", None),
            "status": ("android_battery_status", None),
            "health": ("android_battery_health", None),
        }
        seen: set[str] = set()
        lines = []
        for raw in text.split("\n"):
            line = raw.strip()
            m = re.match(r"(\w+):\s*(\d+)$", line)
            if not m:
                continue
            key, val = m.group(1), m.group(2)
            if key not in fields or key in seen:
                continue
            seen.add(key)
            metric, xform = fields[key]
            out = xform(val) if xform else val
            lines.append(f'{metric}{{device="{dev}"}} {out}')
        return lines

    def _parse_disk(self, dev: str, text: str) -> list[str]:
        parts = text.split()
        if len(parts) >= 4:
            try:
                total = int(parts[1]) * 1024
                used = int(parts[2]) * 1024
                avail = int(parts[3]) * 1024
                return [
                    f'android_disk_bytes_total{{device="{dev}",mount="/data"}} {total}',
                    f'android_disk_bytes_used{{device="{dev}",mount="/data"}} {used}',
                    f'android_disk_bytes_available{{device="{dev}",mount="/data"}} {avail}',
                ]
            except (ValueError, IndexError):
                pass
        return []

    def _parse_network(self, dev: str, text: str) -> list[str]:
        lines = []
        for line in text.split("\n"):
            line = line.strip()
            m = re.match(r"(\w+):\s+(\d+)\s+(\d+)\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+(\d+)\s+(\d+)", line)
            if m:
                iface = _sanitize_label(m.group(1))
                rx_bytes = m.group(2)
                rx_packets = m.group(3)
                tx_bytes = m.group(4)
                tx_packets = m.group(5)
                lines.extend([
                    f'android_network_receive_bytes_total{{device="{dev}",interface="{iface}"}} {rx_bytes}',
                    f'android_network_receive_packets_total{{device="{dev}",interface="{iface}"}} {rx_packets}',
                    f'android_network_transmit_bytes_total{{device="{dev}",interface="{iface}"}} {tx_bytes}',
                    f'android_network_transmit_packets_total{{device="{dev}",interface="{iface}"}} {tx_packets}',
                ])
        return lines

    def _parse_loadavg(self, dev: str, text: str) -> list[str]:
        parts = text.split()
        if len(parts) >= 3:
            return [
                f'android_load1{{device="{dev}"}} {parts[0]}',
                f'android_load5{{device="{dev}"}} {parts[1]}',
                f'android_load15{{device="{dev}"}} {parts[2]}',
            ]
        return []

    def _parse_wakefulness(self, dev: str, text: str) -> list[str]:
        awake = 1 if "Awake" in text else 0
        return [f'android_awake{{device="{dev}"}} {awake}']

    def _parse_foreground_app(self, dev: str, text: str) -> list[str]:
        m = re.search(r"(\S+)/", text)
        if m:
            pkg = _sanitize_label(m.group(1))
            return [f'android_foreground_app{{device="{dev}",package="{pkg}"}} 1']
        return []

    def _parse_boot_reason(self, dev: str, text: str) -> list[str]:
        reason = _sanitize_label(text.strip())
        if reason:
            return [f'android_boot_reason{{device="{dev}",reason="{reason}"}} 1']
        return []

    def _parse_boot_id(self, dev: str, text: str) -> list[str]:
        boot_id = _sanitize_label(text.strip())
        if boot_id:
            return [f'android_boot_id{{device="{dev}",boot_id="{boot_id}"}} 1']
        return []

    def _parse_thermal(self, dev: str, text: str) -> list[str]:
        """Parse thermalservice dump for Temperature and CoolingDevice entries.

        dumpsys thermalservice emits two Temperature sections:
          "Cached temperatures:"           -> stale/last-broadcast values
          "Current temperatures from HAL:" -> live HAL readings  <-- use this
        And a "Current cooling devices from HAL:" section for CoolingDevice.
        Only emit metrics from the live-HAL sections.
        """
        lines = []
        section = None  # "temp" | "cool" | None
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped.startswith("Current temperatures from HAL"):
                section = "temp"
                continue
            if stripped.startswith("Current cooling devices from HAL"):
                section = "cool"
                continue
            # Any other header-style line (non-indented, ends with ':') resets.
            if stripped.endswith(":") and not line.startswith(("\t", " ")):
                section = None
                continue

            if section == "temp":
                m = re.search(
                    r"Temperature\{mValue=([\d.]+),\s*mType=(\d+),\s*mName=(\w+),\s*mStatus=(\d+)\}",
                    stripped,
                )
                if m:
                    value = float(m.group(1))
                    name = _sanitize_label(m.group(3).lower())
                    status = int(m.group(4))
                    if value != 0.0:
                        lines.append(
                            f'android_temperature_celsius{{device="{dev}",sensor="{name}"}} {value}'
                        )
                        lines.append(
                            f'android_thermal_status{{device="{dev}",sensor="{name}"}} {status}'
                        )
            elif section == "cool":
                m = re.search(
                    r"CoolingDevice\{mValue=([\d.]+),\s*mType=(\d+),\s*mName=(\w+)\}",
                    stripped,
                )
                if m:
                    value = float(m.group(1))
                    name = _sanitize_label(m.group(3).lower())
                    lines.append(
                        f'android_cooling_device{{device="{dev}",name="{name}"}} {value}'
                    )
        return lines

    def _parse_cpu_freq(self, dev: str, text: str) -> list[str]:
        lines = []
        for i, line in enumerate(text.strip().split("\n")):
            line = line.strip()
            if line:
                try:
                    freq_mhz = int(line) / 1000
                    lines.append(
                        f'android_cpu_freq_mhz{{device="{dev}",cpu="{i}"}} {freq_mhz}'
                    )
                except ValueError:
                    pass
        return lines

    # -- Log drain: push to Loki with per-device labels --

    async def drain_logs(self, loki_url: str) -> None:
        """Pull new crash and error logs and push to Loki with device-specific labels.

        Each log category (crash, boot, error) is sent as a separate stream
        with labels {job="adb_exporter", device="<name>", category="<type>"}.

        Uses logcat's count-based tail (`-T N`) rather than timestamp-based (`-t TS`)
        because the latter requires the exporter and device clocks to share a timezone,
        and silently returns zero lines when they don't. We dedupe across polls by
        remembering the last line seen per category.
        """
        if not self.drain_enabled:
            return

        # logcat -T N = last N entries from the buffer. Per-poll caps are tunable
        # via env (see LOGCAT_TAIL_*); in-process dedup is against last-seen marker.
        # Kernel section is only included for devices whose capability probe
        # found the buffer readable — saves a round-trip on devices like Shield
        # where the buffer is closed to the shell uid.
        sections: list[tuple[str, str]] = []
        if self._kernel_log_available:
            sections.append(("kernel", f'logcat -d -b kernel -T {LOGCAT_TAIL_KERNEL} 2>/dev/null'))
        sections.extend([
            ("crash", f'logcat -d -b crash -T {LOGCAT_TAIL_CRASH} 2>/dev/null'),
            ("boot", f'logcat -d -b events -s "boot_progress_start" -T {LOGCAT_TAIL_BOOT} 2>/dev/null'),
            ("error", f'logcat -d -T {LOGCAT_TAIL_ERROR} *:E 2>/dev/null'),
        ])
        cmd = '; echo "---LOGCAT_SEP---"; '.join(sub for _, sub in sections)

        result = await self._shell(cmd)
        if not result:
            _LOGGER.debug("drain %s: empty shell result", self.name)
            return

        parts = result.split("---LOGCAT_SEP---")
        categories = [
            (name, parts[i].strip() if i < len(parts) else "")
            for i, (name, _) in enumerate(sections)
        ]

        streams = []
        now_ns = str(int(time.time() * 1e9))

        for category, text in categories:
            lines = [l.strip() for l in text.split("\n") if l.strip() and not l.startswith("---")]
            if not lines:
                continue

            # Dedup against last line seen for this category. If marker is in the new
            # batch, send only what comes after it; otherwise send everything (rotation
            # or first run). Always update the marker to the newest line.
            last_seen = self._last_log_line.get(category)
            if last_seen and last_seen in lines:
                idx = len(lines) - 1 - lines[::-1].index(last_seen)
                lines = lines[idx + 1:]
            self._last_log_line[category] = (lines or [last_seen])[-1] if (lines or last_seen) else None

            if not lines:
                continue

            values = [[now_ns, line] for line in lines]
            streams.append({
                "stream": {
                    "job": "adb_exporter",
                    "device": self.name,
                    "host": self.host,
                    "category": category,
                },
                "values": values,
            })

        if not streams:
            _LOGGER.debug("drain %s: no new lines since last poll", self.name)
            return

        import json
        import urllib.request
        payload = json.dumps({"streams": streams}).encode()
        url = f"{loki_url}/loki/api/v1/push"

        try:
            req = urllib.request.Request(url, data=payload, headers=_loki_headers())
            with urllib.request.urlopen(req, timeout=LOKI_PUSH_TIMEOUT) as resp:
                status = resp.status
            total = sum(len(s["values"]) for s in streams)
            if status >= 300:
                _LOGGER.warning("Loki push %s returned HTTP %d (%d lines dropped)", self.name, status, total)
            else:
                self._last_drain_success_ts = time.time()
                _LOGGER.info("Pushed %d log lines from %s to Loki", total, self.name)
        except urllib.error.HTTPError as err:
            body = ""
            try:
                body = err.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            _LOGGER.warning("Loki push %s HTTP %s: %s", self.name, err.code, body)
        except Exception as err:
            _LOGGER.warning("Failed to push logs for %s to Loki: %s", self.name, err)


class MetricsCollector:
    """Manages all device collectors."""

    def __init__(self, devices: list[dict]):
        self.collectors = [
            AdbDeviceCollector(**d) for d in devices
        ]

    async def collect_all(self) -> str:
        tasks = [c.collect() for c in self.collectors]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        lines = []
        for r in results:
            if isinstance(r, str):
                lines.append(r)
            else:
                _LOGGER.error("Collection error: %s", r)
        return "\n".join(lines)

    async def drain_all_logs(self, loki_url: str) -> None:
        tasks = [c.drain_logs(loki_url) for c in self.collectors]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                _LOGGER.error("Log drain error: %s", r)


# Global collector
_collector: MetricsCollector | None = None
_loop: asyncio.AbstractEventLoop | None = None


class MetricsHandler(BaseHTTPRequestHandler):
    """HTTP handler for /metrics endpoint."""

    def do_GET(self):
        if self.path == "/metrics":
            future = asyncio.run_coroutine_threadsafe(
                _collector.collect_all(), _loop
            )
            try:
                body = future.result(timeout=SCRAPE_TIMEOUT)
            except Exception as e:
                _LOGGER.error("Scrape failed: %s", e)
                body = ""

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass


async def _log_drain_loop():
    """Periodically drain error/crash logs from all devices to Loki.

    Each iteration is wrapped in try/except. The drain task is launched via
    ``run_coroutine_threadsafe`` and nobody awaits its future, so an unhandled
    exception would otherwise kill the task silently — the metrics endpoint
    keeps working, but logs stop flowing with no warning. The
    ``android_log_drain_last_success_timestamp`` metric closes the loop:
    alert on staleness to catch the case where the loop is alive but
    every push is failing.
    """
    _LOGGER.info(
        "Log drain enabled: poll=%ds, loki=%s (per-device labeled streams)",
        LOG_DRAIN_POLL_INTERVAL, LOKI_URL,
    )
    while True:
        try:
            await asyncio.sleep(LOG_DRAIN_POLL_INTERVAL)
            await _collector.drain_all_logs(LOKI_URL)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("Log drain loop iteration crashed; continuing")


def main():
    global _collector, _loop

    devices = parse_devices(DEVICES_ENV)
    if not devices:
        _LOGGER.error("No devices configured. Set ADB_DEVICES env var.")
        _LOGGER.error("Format: name:host:port:keypath,name:host:port:keypath")
        return

    _LOGGER.info("Configured devices: %s", [
        f'{d["name"]} (drain={"on" if d["drain"] else "off"})' for d in devices
    ])

    _collector = MetricsCollector(devices)

    # Run asyncio event loop in background
    _loop = asyncio.new_event_loop()

    import threading
    t = threading.Thread(target=_loop.run_forever, daemon=True)
    t.start()

    # Initial connections
    for c in _collector.collectors:
        future = asyncio.run_coroutine_threadsafe(c.connect(), _loop)
        try:
            future.result(timeout=15)
        except Exception as e:
            _LOGGER.warning("Initial connect to %s failed: %s", c.name, e)

    # Start dmesg drain if enabled
    if LOG_DRAIN_ENABLED:
        asyncio.run_coroutine_threadsafe(_log_drain_loop(), _loop)

    _LOGGER.info("Listening on :%d/metrics", LISTEN_PORT)
    server = HTTPServer(("0.0.0.0", LISTEN_PORT), MetricsHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
