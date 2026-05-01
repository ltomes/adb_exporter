"""Unit tests for exporter.py.

Focused on the log-drain pipeline. The drain task runs as a fire-and-forget
asyncio coroutine launched via ``run_coroutine_threadsafe`` — nobody awaits
its future, so an unhandled exception silently kills the task while the rest
of the process keeps serving metrics fine. These tests pin down the dedup
semantics, the Loki push payload shape, the failure-mode logging, and the
loop's resilience to exceptions, plus the liveness metric that makes a dead
drain externally observable.

Run with ``just test`` (or ``python -m pytest -v`` inside a python:3.11-slim
container with the project's runtime + pytest installed).
"""

import asyncio
import json
import logging
import urllib.error
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import exporter


def _run(coro):
    """Run a coroutine to completion in a fresh event loop."""
    return asyncio.new_event_loop().run_until_complete(coro)


def _make_collector(name="dev0", host="10.0.0.1", drain=True):
    return exporter.AdbDeviceCollector(
        name=name, host=host, port=5555, key_path="/dev/null", drain=drain
    )


def _logcat_output(crash="", boot="", error=""):
    """Build a fake logcat output matching the drain_logs command structure."""
    return f"{crash}\n---LOGCAT_SEP---\n{boot}\n---LOGCAT_SEP---\n{error}"


# ---------------------------------------------------------------------------
# drain_logs: dedup semantics
# ---------------------------------------------------------------------------

class TestDrainDedup:
    def test_first_call_sends_all_lines(self):
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output(error="line A\nline B\nline C"))

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode())
        error_stream = next(s for s in sent["streams"] if s["stream"]["category"] == "error")
        sent_lines = [v[1] for v in error_stream["values"]]
        assert sent_lines == ["line A", "line B", "line C"]
        assert c._last_log_line["error"] == "line C"

    def test_second_identical_buffer_pushes_nothing(self):
        """Buffer hasn't moved — drain should send no streams (early return)."""
        c = _make_collector()
        buf = _logcat_output(error="line A\nline B\nline C")
        c._shell = AsyncMock(return_value=buf)

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))  # first call: pushes
            mock_urlopen.reset_mock()
            _run(c.drain_logs("http://loki:3100"))  # second call: nothing new

        mock_urlopen.assert_not_called()

    def test_buffer_grows_only_new_lines_pushed(self):
        c = _make_collector()
        c._shell = AsyncMock(side_effect=[
            _logcat_output(error="A\nB\nC"),
            _logcat_output(error="A\nB\nC\nD\nE"),
        ])

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))
            mock_urlopen.reset_mock()
            _run(c.drain_logs("http://loki:3100"))

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode())
        sent_lines = [v[1] for v in sent["streams"][0]["values"]]
        assert sent_lines == ["D", "E"]
        assert c._last_log_line["error"] == "E"

    def test_buffer_rotated_marker_gone_resends_everything(self):
        """If logcat rotated past our marker, we have to send what's there
        (some duplication on rotation is acceptable; total loss is not)."""
        c = _make_collector()
        c._shell = AsyncMock(side_effect=[
            _logcat_output(error="A\nB\nC"),
            _logcat_output(error="X\nY\nZ"),  # marker "C" not present
        ])

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))
            mock_urlopen.reset_mock()
            _run(c.drain_logs("http://loki:3100"))

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode())
        sent_lines = [v[1] for v in sent["streams"][0]["values"]]
        assert sent_lines == ["X", "Y", "Z"]
        assert c._last_log_line["error"] == "Z"

    def test_marker_tracked_independently_per_category(self):
        c = _make_collector()
        c._shell = AsyncMock(side_effect=[
            _logcat_output(crash="crash1", error="err1"),
            _logcat_output(crash="crash1", error="err1\nerr2"),
        ])

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))
            mock_urlopen.reset_mock()
            _run(c.drain_logs("http://loki:3100"))

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode())
        # Only error category should be in the second push; crash unchanged
        cats = {s["stream"]["category"] for s in sent["streams"]}
        assert cats == {"error"}
        assert c._last_log_line == {"crash": "crash1", "error": "err2"}


# ---------------------------------------------------------------------------
# drain_logs: payload shape and labels
# ---------------------------------------------------------------------------

class TestDrainPayload:
    def test_stream_labels_match_contract(self):
        """Loki streams must be labeled exactly {job, device, host, category}.
        Grafana dashboards and alerts depend on these label names."""
        c = _make_collector(name="dev0", host="10.0.0.1")
        c._shell = AsyncMock(return_value=_logcat_output(crash="boom"))

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode())
        stream = sent["streams"][0]
        assert stream["stream"] == {
            "job": "adb_exporter",
            "device": "dev0",
            "host": "10.0.0.1",
            "category": "crash",
        }

    def test_push_url_and_headers(self):
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output(error="oops"))

        with patch("urllib.request.urlopen") as mock_urlopen, \
             patch.object(exporter, "LOKI_TENANT_ID", "ms"):
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))

        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "http://loki:3100/loki/api/v1/push"
        # urllib normalizes header keys to title case
        headers = {k.lower(): v for k, v in req.headers.items()}
        assert headers["content-type"] == "application/json"
        assert headers["x-scope-orgid"] == "ms"

    def test_separator_lines_are_filtered_out(self):
        """The literal '---LOGCAT_SEP---' echo must never reach Loki."""
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output(error="real line"))

        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))

        sent = json.loads(mock_urlopen.call_args[0][0].data.decode())
        all_lines = [v[1] for s in sent["streams"] for v in s["values"]]
        assert "---LOGCAT_SEP---" not in all_lines
        assert "real line" in all_lines


# ---------------------------------------------------------------------------
# drain_logs: failure modes — none should kill the loop or hide the failure
# ---------------------------------------------------------------------------

class TestDrainFailureModes:
    def test_drain_disabled_is_noop(self):
        c = _make_collector(drain=False)
        c._shell = AsyncMock(return_value=_logcat_output(error="x"))

        with patch("urllib.request.urlopen") as mock_urlopen:
            _run(c.drain_logs("http://loki:3100"))

        c._shell.assert_not_called()
        mock_urlopen.assert_not_called()

    def test_empty_shell_result_returns_silently(self):
        c = _make_collector()
        c._shell = AsyncMock(return_value="")

        with patch("urllib.request.urlopen") as mock_urlopen:
            _run(c.drain_logs("http://loki:3100"))

        mock_urlopen.assert_not_called()
        assert c._last_drain_success_ts == 0.0

    def test_only_separators_no_real_lines_pushes_nothing(self):
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output())

        with patch("urllib.request.urlopen") as mock_urlopen:
            _run(c.drain_logs("http://loki:3100"))

        mock_urlopen.assert_not_called()

    def test_loki_http_error_is_caught_and_logged(self, caplog):
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output(error="x"))

        err = urllib.error.HTTPError(
            "http://loki:3100/loki/api/v1/push", 429,
            "rate limited", {}, MagicMock(read=lambda: b"too many requests"),
        )
        with patch("urllib.request.urlopen", side_effect=err), caplog.at_level(logging.WARNING):
            _run(c.drain_logs("http://loki:3100"))

        assert c._last_drain_success_ts == 0.0  # not bumped on failure
        assert any("HTTP 429" in r.message or "429" in r.message for r in caplog.records)

    def test_loki_connection_refused_is_caught(self, caplog):
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output(error="x"))

        with patch("urllib.request.urlopen", side_effect=OSError("connection refused")), \
             caplog.at_level(logging.WARNING):
            _run(c.drain_logs("http://loki:3100"))

        assert c._last_drain_success_ts == 0.0
        assert any("connection refused" in r.message.lower() for r in caplog.records)

    def test_successful_push_bumps_drain_success_timestamp(self):
        c = _make_collector()
        c._shell = AsyncMock(return_value=_logcat_output(error="x"))

        with patch("urllib.request.urlopen") as mock_urlopen, \
             patch("time.time", return_value=12345.6):
            mock_urlopen.return_value.__enter__ = MagicMock(return_value=MagicMock(status=204))
            mock_urlopen.return_value.__exit__ = MagicMock(return_value=False)
            _run(c.drain_logs("http://loki:3100"))

        assert c._last_drain_success_ts == 12345.6


# ---------------------------------------------------------------------------
# _log_drain_loop: must survive any single-iteration exception
# ---------------------------------------------------------------------------

class TestDrainLoopResilience:
    """An unhandled exception inside the drain loop body must not kill the
    task. The loop is launched fire-and-forget via run_coroutine_threadsafe,
    so a dead task surfaces no error anywhere — the loop must catch and
    continue."""

    def test_loop_continues_after_drain_raises(self, caplog):
        call_count = {"n": 0}

        async def flaky_drain(loki_url):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("simulated transient failure")
            # second iteration succeeds — proves the loop is still alive
            return

        fake_collector = MagicMock()
        fake_collector.drain_all_logs = flaky_drain

        async def driver():
            with patch.object(exporter, "_collector", fake_collector), \
                 patch.object(exporter, "LOG_DRAIN_POLL_INTERVAL", 0):
                task = asyncio.create_task(exporter._log_drain_loop())
                # Yield control enough times for two iterations
                for _ in range(20):
                    await asyncio.sleep(0)
                    if call_count["n"] >= 2:
                        break
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        with caplog.at_level(logging.ERROR):
            _run(driver())

        assert call_count["n"] >= 2, "loop died after first exception"
        assert any("crashed" in r.message.lower() for r in caplog.records)


# ---------------------------------------------------------------------------
# collect(): drain liveness metric must be exposed for alerting
# ---------------------------------------------------------------------------

class TestDrainLivenessMetric:
    def test_metric_exposed_when_drain_enabled(self):
        c = _make_collector(drain=True)
        c._last_drain_success_ts = 1700000000.5
        c._shell = AsyncMock(return_value="")

        out = _run(c.collect())
        # collect() returns "android_up{...} 0" when shell is empty — drain
        # metric is only appended on the success path. So we exercise the full
        # path with a minimal valid shell payload.
        c._shell = AsyncMock(return_value="\n".join(["cpu  0 0 0 0 0 0 0 0"] + ["---SEP---"] * 12))
        out = _run(c.collect())
        assert 'android_log_drain_last_success_timestamp{device="dev0"} 1700000000.5' in out

    def test_metric_absent_when_drain_disabled(self):
        c = _make_collector(drain=False)
        c._shell = AsyncMock(return_value="\n".join(["cpu  0 0 0 0 0 0 0 0"] + ["---SEP---"] * 12))
        out = _run(c.collect())
        assert "android_log_drain_last_success_timestamp" not in out
