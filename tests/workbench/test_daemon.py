"""Tests for the workbench daemon HTTP API."""

import json
import logging
import os
import sqlite3
import time
import urllib.error
import zipfile
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch, MagicMock

import pytest

from clawjournal.redaction.pii import review_session_pii_hybrid
from clawjournal.workbench.daemon import (
    ScanBusyError,
    Scanner,
    WorkbenchHandler,
    _scan_process_lock,
    run_server,
    _SHARE_COOLDOWN_SECONDS,
    _apply_upload_pii_redactions,
    _build_share_zip,
    _finalized_share_zip,
    _reload_child_command,
    _missing_ingest_url_error,
    _next_scan_delay,
    _recurring_offer_available,
    _warn_if_frontend_stale,
    trigger_scoring_warmup,
)
from clawjournal.workbench.daemon import MAX_SCAN_BACKOFF, SCAN_INTERVAL
from clawjournal.scoring.backends import format_codex_runtime_error
from clawjournal.workbench.index import add_policy, open_index, set_hold_state, upsert_sessions


@pytest.mark.parametrize(
    "elapsed,expected",
    [
        (0.0, SCAN_INTERVAL),
        (1.0, SCAN_INTERVAL),
        (SCAN_INTERVAL, SCAN_INTERVAL),
        (SCAN_INTERVAL + 0.5, SCAN_INTERVAL + 0.5),
        (123.0, 123.0),
        (MAX_SCAN_BACKOFF * 2, MAX_SCAN_BACKOFF),
    ],
)
def test_next_scan_delay_backs_off_for_slow_passes(elapsed, expected):
    """A pass slower than the interval idles at least as long as it ran."""
    assert _next_scan_delay(elapsed) == expected


def test_next_scan_delay_halves_duty_cycle_up_to_the_backoff_cap():
    """Scanning stays at or below half the loop's wall-clock, up to the cap.

    A 123s pass on a 60s interval previously idled a flat 60s, leaving the
    daemon scanning ~67% of the time — enough to pin a core indefinitely.
    """
    for elapsed in (30.0, 60.0, 123.0, 400.0, float(MAX_SCAN_BACKOFF)):
        cycle = elapsed + _next_scan_delay(elapsed)
        assert elapsed / cycle <= 0.5


def test_next_scan_delay_lets_duty_cycle_rise_past_the_backoff_cap():
    """Past the cap the duty cycle climbs again, by design.

    Idling proportionally forever would let a pathologically slow corpus fall
    arbitrarily far behind, so the cap deliberately wins over the duty-cycle
    target. This pins that trade so it is not mistaken for the guarantee above.
    """
    elapsed = float(MAX_SCAN_BACKOFF) * 3
    assert _next_scan_delay(elapsed) == MAX_SCAN_BACKOFF
    assert elapsed / (elapsed + _next_scan_delay(elapsed)) > 0.5


def test_recurring_offer_uses_current_protocol_version():
    assert _recurring_offer_available({
        "recurring_upload_api_version": 2,
        "recurring_cadence_days": 1,
        "recurring_enrollment_open": True,
    }) is True
    assert _recurring_offer_available({
        "recurring_upload_api_version": 1,
        "recurring_cadence_days": 1,
        "recurring_enrollment_open": True,
    }) is False
    assert _recurring_offer_available({
        "recurring_upload_api_version": 2,
        "recurring_cadence_days": 1,
        "recurring_enrollment_open": False,
    }) is False
    assert _recurring_offer_available({
        "recurring_upload_api_version": 2,
        "recurring_cadence_days": 7,
        "recurring_enrollment_open": True,
    }) is False


def test_successful_v2_manual_share_caches_offer_available(server, monkeypatch):
    """End-to-end wiring: a successful manual share against a v2 hosted service
    must cache auto_upload_capability_available=True so the Workbench enable
    offer appears. Guards against a regression to the pre-v2 hardcoded
    ``recurring_upload_api_version == 1`` check in the share-success handler."""
    from clawjournal.workbench import daemon as daemon_module

    # A capability document shaped like the live v2 /.well-known response.
    live_v2_capabilities = {
        "recurring_upload_api_version": 2,
        "recurring_cadence_days": 1,
        "recurring_enrollment_open": True,
        "supported_recurring_client_versions": ["2"],
        "maximum_bundle_size": 52428800,
    }
    monkeypatch.setattr(
        daemon_module, "submit_share_to_hosted",
        lambda *_a, **_k: {"ok": True, "receipt_id": "cj_receipt_1"},
    )
    monkeypatch.setattr(
        daemon_module, "_fetch_hosted_share_capabilities",
        lambda *_a, **_k: dict(live_v2_capabilities),
    )
    saved: list[dict] = []
    monkeypatch.setattr(daemon_module, "load_config", lambda: {})
    monkeypatch.setattr(
        daemon_module, "save_config", lambda config: saved.append(dict(config)) or True
    )
    # Clear the shared cooldown so this submission is not rate-limited by an
    # earlier test.
    WorkbenchHandler._last_share_time = 0.0

    status, body = _post(server, "/api/shares/share-xyz/upload", {
        "accept_terms": True,
        "ownership_certification": True,
        "consent_version": "consent-v1",
        "retention_policy_version": "retention-v1",
    })

    assert status == 200
    assert body.get("ok") is True
    assert saved, "the share-success handler must persist the offer cache"
    assert saved[-1]["auto_upload_capability_available"] is True


@pytest.fixture
def index_setup(tmp_path, monkeypatch):
    """Set up an index DB in a temp directory and seed it."""
    monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
    monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
    monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
    monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")
    monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", tmp_path / "nonexistent_dist")
    monkeypatch.setattr("clawjournal.workbench.daemon._SHARE_INGEST_URL", "https://test-ingest.example.com")
    monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "")
    monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
    # Mock PII review in share tests — no AI backend available in test env
    monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", lambda session, **kw: ([], "full") if kw.get("return_coverage") else [])

    conn = open_index()
    sessions = [
        {
            "session_id": f"sess-{i}",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "start_time": f"2025-01-0{i+1}T00:00:00+00:00",
            "end_time": f"2025-01-0{i+1}T00:10:00+00:00",
            "messages": [
                {"role": "user", "content": f"Task {i}: fix the bug", "tool_uses": []},
                {"role": "assistant", "content": "Done.", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1, "assistant_messages": 1,
                "tool_uses": 0, "input_tokens": 100, "output_tokens": 50,
            },
        }
        for i in range(3)
    ]
    upsert_sessions(conn, sessions)
    conn.close()
    return tmp_path


@pytest.fixture
def server(index_setup):
    """Start a test HTTP server."""
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), WorkbenchHandler)
    port = srv.server_address[1]
    thread = Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield port
    srv.shutdown()


@pytest.fixture
def server_with_scanner(index_setup):
    """Start a test HTTP server with a controllable background scanner."""
    from http.server import ThreadingHTTPServer

    scanner = SimpleNamespace(calls=[], status="started")

    def trigger_auto_score(**kwargs):
        scanner.calls.append(kwargs)
        return {"status": scanner.status, **kwargs}

    scanner.trigger_auto_score = trigger_auto_score
    srv = ThreadingHTTPServer(("127.0.0.1", 0), WorkbenchHandler)
    srv._scanner = scanner
    port = srv.server_address[1]
    thread = Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield port, scanner
    srv.shutdown()


def _api_auth_headers() -> dict[str, str]:
    """Read the per-install API token from ~/.clawjournal/api_token.

    The test fixture monkeypatches `INDEX_DB` to the tmp path, and
    `open_index()` bootstraps the token file there. We read it
    directly — same path the daemon's auth check uses.
    """
    from pathlib import Path
    from clawjournal.paths import API_TOKEN_FILENAME
    from clawjournal.workbench.index import INDEX_DB
    token_path = Path(str(INDEX_DB)).parent / API_TOKEN_FILENAME
    return {"Authorization": f"Bearer {token_path.read_text().strip()}"}


def _get(port, path, *, skip_auth=False):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {} if skip_auth else _api_auth_headers()
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    body = resp.read().decode()
    return resp.status, json.loads(body) if resp.getheader("Content-Type", "").startswith("application/json") else body


def _get_raw(port, path, *, skip_auth=False):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {} if skip_auth else _api_auth_headers()
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    return resp.status, resp.getheader("Content-Type", ""), resp.read()


def _post(port, path, data=None, *, skip_auth=False):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    body = json.dumps(data or {}).encode()
    headers = {"Content-Type": "application/json"}
    if not skip_auth:
        headers.update(_api_auth_headers())
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    resp_body = resp.read().decode()
    return resp.status, json.loads(resp_body) if resp.getheader("Content-Type", "").startswith("application/json") else resp_body


def _write_with_mtime(path, content, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.utime(path, (mtime, mtime))


@pytest.mark.parametrize(
    ("result", "expected_status"),
    [
        (
            {
                "ok": True,
                "missing": [],
                "scanners": {
                    "betterleaks": {"ok": True, "status": "installed"},
                    "trufflehog": {"ok": True, "status": "already-installed"},
                },
            },
            200,
        ),
        (
            {
                "ok": False,
                "missing": ["betterleaks"],
                "error": "betterleaks: download failed",
                "scanners": {
                    "betterleaks": {"ok": False, "status": "download-failed"},
                },
            },
            503,
        ),
    ],
)
def test_install_share_scanners_endpoint(
    server,
    monkeypatch,
    result,
    expected_status,
):
    calls = []
    monkeypatch.setattr(
        "clawjournal.redaction.scanner_install.ensure_share_scanners",
        lambda **kwargs: calls.append(kwargs) or result,
    )

    status, body = _post(server, "/api/share/scanners/install")

    assert status == expected_status
    assert body == result
    assert calls == [{"prefer_managed": True}]


def _patch(port, path, data=None, *, skip_auth=False):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    body = json.dumps(data or {}).encode()
    headers = {"Content-Type": "application/json"}
    if not skip_auth:
        headers.update(_api_auth_headers())
    conn.request("PATCH", path, body=body, headers=headers)
    resp = conn.getresponse()
    resp_body = resp.read().decode()
    return resp.status, json.loads(resp_body) if resp.getheader("Content-Type", "").startswith("application/json") else resp_body


def _delete(port, path, *, skip_auth=False):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {} if skip_auth else _api_auth_headers()
    conn.request("DELETE", path, headers=headers)
    resp = conn.getresponse()
    resp_body = resp.read().decode()
    return resp.status, json.loads(resp_body) if resp.getheader("Content-Type", "").startswith("application/json") else resp_body


def test_index_recovery_gate_leaves_only_health_probe_available(server):
    from clawjournal.workbench import index_recovery

    recovery_health = {
        "status": "recovery_required",
        "message": "The test index is damaged.",
        "automatic_recovery_available": True,
    }
    index_recovery._set_health(recovery_health)
    try:
        status, features = _get(server, "/api/features")
        assert status == 200
        assert features["index_health"] == recovery_health

        requests = (
            _get(server, "/api/stats"),
            _post(server, "/api/scan"),
            _patch(server, "/api/findings"),
            _delete(server, "/api/policies/test-policy"),
        )
        for status, body in requests:
            assert status == 503
            assert body["code"] == "index_recovery_required"
    finally:
        index_recovery._set_health({
            "status": "ready",
            "message": "The test index is ready.",
        })


def test_run_server_serves_checking_health_before_releasing_database_workers(
    index_setup,
    monkeypatch,
):
    """A slow integrity check must not trip the one-shot launch timeout.

    The authenticated identity and DB-free features endpoints come up while
    inspection is blocked. Database routes and every database worker remain
    fail-closed until the check publishes ``ready``.
    """

    from http.server import ThreadingHTTPServer

    from clawjournal import config, selfupdate
    from clawjournal.paths import api_health_proof
    from clawjournal.workbench import daemon, index_recovery

    check_entered = Event()
    release_check = Event()
    serve_entered = Event()
    periodic_scanner_started = Event()
    server_created = Event()
    holder: dict[str, ThreadingHTTPServer] = {}
    run_errors: list[BaseException] = []
    worker_events: list[str] = []
    database_opened_while_checking: list[bool] = []

    class ControlledScanner:
        def __init__(self, source_filter=None):
            self.source_filter = source_filter
            self._stop_event = Event()
            self._thread = None
            self._score_thread = None
            self._scan_lock = Lock()
            self.last_updated_count = 0
            self.last_linked_count = 0

        def scan_once(self):
            worker_events.append("initial-scan")
            return {}

        def start(self):
            worker_events.append("periodic-scanner")
            periodic_scanner_started.set()

        def stop(self):
            self._stop_event.set()

    real_open_index = daemon.open_index

    def guarded_open_index(*args, **kwargs):
        if not release_check.is_set():
            database_opened_while_checking.append(True)
            raise AssertionError("database opened before startup health was ready")
        return real_open_index(*args, **kwargs)

    def blocked_initialize():
        assert index_recovery.current_index_health()["status"] == "checking"
        check_entered.set()
        if not release_check.wait(5):
            return index_recovery._set_health({
                "status": "unavailable",
                "message": "Test startup health check timed out.",
                "automatic_recovery_available": False,
            })
        return index_recovery._set_health({
            "status": "ready",
            "message": "The test index is ready.",
        })

    def make_server(address, handler):
        server = ThreadingHTTPServer(address, handler)
        real_serve_forever = server.serve_forever

        def serve_forever(*args, **kwargs):
            serve_entered.set()
            return real_serve_forever(*args, **kwargs)

        server.serve_forever = serve_forever
        holder["server"] = server
        server_created.set()
        return server

    monkeypatch.setattr(daemon, "Scanner", ControlledScanner)
    monkeypatch.setattr(daemon, "ThreadingHTTPServer", make_server)
    monkeypatch.setattr(
        daemon,
        "_try_serve_ipv6_loopback",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(daemon, "initialize_index_health", blocked_initialize)
    monkeypatch.setattr(daemon, "open_index", guarded_open_index)
    monkeypatch.setattr(daemon, "_warn_if_frontend_stale", lambda **_kwargs: None)
    monkeypatch.setattr(
        daemon,
        "_start_auto_upload_enrollment_worker",
        lambda: worker_events.append("auto-upload-enrollment"),
    )
    monkeypatch.setattr(
        daemon,
        "trigger_scoring_warmup",
        lambda _scanner: worker_events.append("scoring-warmup"),
    )
    monkeypatch.setattr(selfupdate, "_package_repo_root", lambda: None)
    monkeypatch.setattr(config, "load_config", lambda: {})

    def run() -> None:
        try:
            daemon.run_server(port=0, open_browser=False)
        except BaseException as exc:  # surface background assertion failures
            run_errors.append(exc)

    run_thread = Thread(target=run, daemon=True)
    run_thread.start()
    try:
        assert server_created.wait(2)
        assert check_entered.wait(2)
        assert serve_entered.wait(2)
        server = holder["server"]
        port = server.server_address[1]

        challenge = "a" * 32
        status, identity = _get(
            port,
            f"/.well-known/clawjournal?challenge={challenge}",
            skip_auth=True,
        )
        assert status == 200
        assert identity["service"] == "clawjournal"
        token = _api_auth_headers()["Authorization"].removeprefix("Bearer ")
        assert identity["proof"] == api_health_proof(token, challenge)

        status, features = _get(port, "/api/features")
        assert status == 200
        assert features["index_health"]["status"] == "checking"

        for status, body in (
            _get(port, "/api/stats"),
            _post(port, "/api/scan"),
        ):
            assert status == 503
            assert body["index_health"]["status"] == "checking"

        assert worker_events == []
        assert database_opened_while_checking == []

        release_check.set()
        assert periodic_scanner_started.wait(3)

        deadline = time.monotonic() + 3
        while True:
            status, features = _get(port, "/api/features")
            if status == 200 and features["index_health"]["status"] == "ready":
                break
            assert time.monotonic() < deadline
            time.sleep(0.01)

        assert worker_events[:3] == [
            "auto-upload-enrollment",
            "initial-scan",
            "scoring-warmup",
        ]
        assert "periodic-scanner" in worker_events
        assert database_opened_while_checking == []
    finally:
        release_check.set()
        if serve_entered.is_set() and "server" in holder:
            holder["server"].shutdown()
        run_thread.join(timeout=5)
        if "server" in holder:
            holder["server"].server_close()
        index_recovery._set_health({
            "status": "ready",
            "message": "The test index is ready.",
        })

    assert not run_thread.is_alive()
    assert run_errors == []


def test_external_recovery_marker_blocks_and_then_resumes_cached_daemon(
    server,
    index_setup,
):
    from clawjournal.workbench import index as index_module
    from clawjournal.workbench import index_recovery

    database = Path(index_module.INDEX_DB)
    backup = index_setup / "index-backups" / "external-recovery"
    backup.mkdir(parents=True)
    (backup / "index.db").write_bytes(database.read_bytes())
    marker = index_setup / index_recovery.RECOVERY_MARKER_FILENAME
    index_recovery._write_marker(
        database,
        {"version": 1, "backup_path": str(backup), "stage": "backed_up"},
    )
    index_recovery._set_health({
        "status": "ready",
        "message": "Stale ready state from this daemon.",
    })
    try:
        status, features = _get(server, "/api/features")
        assert status == 200
        assert features["index_health"]["status"] == "recovery_required"
        assert features["index_health"]["interrupted_recovery"] is True

        status, body = _get(server, "/api/stats")
        assert status == 503
        assert body["code"] == "index_recovery_required"

        marker.unlink()
        status, features = _get(server, "/api/features")
        assert status == 200
        assert features["index_health"]["status"] == "ready"
        status, _body = _get(server, "/api/stats")
        assert status == 200
    finally:
        marker.unlink(missing_ok=True)
        index_recovery._set_health({
            "status": "ready",
            "message": "The test index is ready.",
        })


def test_index_rebuild_endpoint_still_requires_bearer_auth(server):
    status, _body = _post(
        server,
        "/api/index/rebuild",
        skip_auth=True,
    )

    assert status == 401


def test_index_rebuild_endpoint_runs_once_and_resumes_scanner(
    server_with_scanner,
    monkeypatch,
):
    from clawjournal.workbench import daemon, index_recovery

    port, scanner = server_with_scanner
    resumed = Event()
    scanner._stop_event = Event()
    scanner.start = resumed.set

    def rebuild_damaged_index():
        return index_recovery._set_health({
            "status": "ready",
            "message": "The test index was rebuilt.",
            "backup_path": "test-backup",
        })

    scanner.rebuild_damaged_index = rebuild_damaged_index
    monkeypatch.setattr(
        daemon,
        "trigger_scoring_warmup",
        lambda _scanner: {"status": "disabled"},
    )
    index_recovery._set_health({
        "status": "recovery_required",
        "message": "The test index is damaged.",
        "automatic_recovery_available": True,
    })
    try:
        status, body = _post(port, "/api/index/rebuild")

        assert status == 202
        assert body["ok"] is True
        assert resumed.wait(2)
        assert index_recovery.current_index_health()["status"] == "ready"
    finally:
        thread = daemon._index_recovery_thread
        if thread is not None:
            thread.join(timeout=2)
        index_recovery._set_health({
            "status": "ready",
            "message": "The test index is ready.",
        })


def test_index_rebuild_keeps_workers_stopped_when_result_is_not_ready(
    server_with_scanner,
    monkeypatch,
):
    from clawjournal.workbench import daemon, index_recovery

    port, scanner = server_with_scanner
    finished = Event()
    resumed = Event()
    scanner._stop_event = Event()
    scanner.start = resumed.set

    def rebuild_damaged_index():
        try:
            return index_recovery._set_health({
                "status": "unavailable",
                "message": "The rebuilt index could not be opened.",
                "automatic_recovery_available": False,
            })
        finally:
            finished.set()

    scanner.rebuild_damaged_index = rebuild_damaged_index
    monkeypatch.setattr(
        daemon,
        "trigger_scoring_warmup",
        lambda _scanner: pytest.fail("warmup must remain stopped"),
    )
    index_recovery._set_health({
        "status": "recovery_required",
        "message": "The test index is damaged.",
        "automatic_recovery_available": True,
    })
    try:
        status, body = _post(port, "/api/index/rebuild")

        assert status == 202
        assert body["ok"] is True
        assert finished.wait(2)
        thread = daemon._index_recovery_thread
        if thread is not None:
            thread.join(timeout=2)
        assert not resumed.is_set()
        assert index_recovery.current_index_health()["status"] == "unavailable"
    finally:
        index_recovery._set_health({
            "status": "ready",
            "message": "The test index is ready.",
        })


def test_rebuild_skips_when_another_process_already_recovered(
    monkeypatch,
):
    from clawjournal import auto_upload, config
    from clawjournal.workbench import daemon

    scanner = Scanner()
    expected = {"status": "ready", "message": "Already recovered."}
    monkeypatch.setattr(
        auto_upload,
        "whole_run_lock",
        lambda **_kwargs: nullcontext(True),
    )
    monkeypatch.setattr(
        daemon,
        "_scan_process_lock",
        lambda **_kwargs: nullcontext(True),
    )
    monkeypatch.setattr(
        config,
        "auto_upload_egress_lock",
        lambda: nullcontext(),
    )
    monkeypatch.setattr(
        daemon,
        "inspect_index_health",
        lambda: {"status": "ready"},
    )
    monkeypatch.setattr(
        daemon,
        "initialize_index_health",
        lambda: expected,
    )
    monkeypatch.setattr(
        daemon,
        "guided_rebuild",
        lambda *_args, **_kwargs: pytest.fail("healthy index was rebuilt"),
    )

    assert scanner.rebuild_damaged_index() == expected


def test_rebuild_uses_automatic_upload_lock_order(monkeypatch):
    from clawjournal import auto_upload, config
    from clawjournal.workbench import daemon

    events: list[str] = []

    class RecordingContext:
        def __init__(self, name, result=None):
            self.name = name
            self.result = result

        def __enter__(self):
            events.append(f"enter:{self.name}")
            return self.result

        def __exit__(self, *_args):
            events.append(f"exit:{self.name}")

    def whole_run_lock(*, blocking=False):
        assert blocking is True
        return RecordingContext("whole_run", True)

    scanner = Scanner()
    scanner._scan_lock = RecordingContext("local_scan")
    monkeypatch.setattr(auto_upload, "whole_run_lock", whole_run_lock)
    monkeypatch.setattr(
        daemon,
        "_scan_process_lock",
        lambda **_kwargs: RecordingContext("process_scan", True),
    )
    monkeypatch.setattr(
        config,
        "auto_upload_egress_lock",
        lambda: RecordingContext("egress"),
    )
    monkeypatch.setattr(
        daemon,
        "inspect_index_health",
        lambda: {"status": "recovery_required"},
    )
    monkeypatch.setattr(
        daemon,
        "guided_rebuild",
        lambda *_args, **_kwargs: events.append("rebuild") or {"status": "ready"},
    )

    assert scanner.rebuild_damaged_index() == {"status": "ready"}
    assert events == [
        "enter:whole_run",
        "enter:local_scan",
        "enter:process_scan",
        "enter:egress",
        "rebuild",
        "exit:egress",
        "exit:process_scan",
        "exit:local_scan",
        "exit:whole_run",
    ]


def test_rebuild_stops_when_automatic_upload_lock_is_unavailable(monkeypatch):
    from clawjournal import auto_upload
    from clawjournal.workbench import daemon

    scanner = Scanner()
    monkeypatch.setattr(
        auto_upload,
        "whole_run_lock",
        lambda **_kwargs: nullcontext(False),
    )
    monkeypatch.setattr(
        daemon,
        "_scan_process_lock",
        lambda **_kwargs: pytest.fail("scan lock must not be entered"),
    )
    monkeypatch.setattr(
        daemon,
        "guided_rebuild",
        lambda *_args, **_kwargs: pytest.fail("rebuild must not start"),
    )

    with pytest.raises(ScanBusyError, match="could not be paused"):
        scanner.rebuild_damaged_index()


def test_rebuild_ignores_serve_source_filter_for_complete_rescan(monkeypatch):
    from clawjournal import auto_upload, config
    from clawjournal.workbench import daemon

    scanner = Scanner(source_filter="claude")
    observed_filters: list[str | None] = []
    scanner._scan_once_report = lambda **_kwargs: (
        observed_filters.append(scanner.source_filter) or {"ok": True}
    )
    monkeypatch.setattr(
        auto_upload,
        "whole_run_lock",
        lambda **_kwargs: nullcontext(True),
    )
    monkeypatch.setattr(
        daemon,
        "_scan_process_lock",
        lambda **_kwargs: nullcontext(True),
    )
    monkeypatch.setattr(
        config,
        "auto_upload_egress_lock",
        lambda: nullcontext(),
    )
    monkeypatch.setattr(
        daemon,
        "inspect_index_health",
        lambda: {"status": "recovery_required"},
    )
    monkeypatch.setattr(
        daemon,
        "guided_rebuild",
        lambda callback: callback(),
    )

    assert scanner.rebuild_damaged_index() == {"ok": True}
    assert observed_filters == [None]
    assert scanner.source_filter == "claude"


def test_index_recovery_worker_blocks_graceful_reexec(monkeypatch):
    from clawjournal.workbench import daemon

    monkeypatch.setattr(
        daemon,
        "_index_recovery_thread",
        SimpleNamespace(is_alive=lambda: True),
    )

    assert daemon._background_workers_active() is True


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/auto-upload/status"),
        ("get", "/api/auto-upload/enable-progress/missing-profile"),
        ("get", "/api/auto-upload/preview"),
        ("post", "/api/auto-upload/preview"),
        ("post", "/api/auto-upload/enable"),
        ("post", "/api/auto-upload/run"),
        ("post", "/api/auto-upload/pause"),
        ("post", "/api/auto-upload/resume"),
        ("post", "/api/auto-upload/disable"),
    ],
)
def test_auto_upload_endpoints_require_api_auth(server, method, path):
    request = _get if method == "get" else _post

    status, body = request(server, path, skip_auth=True)

    assert status == 401
    assert body == ""


def test_auto_upload_status_preview_and_control_routes(server, monkeypatch):
    from clawjournal import auto_upload

    preview_calls = []
    pause_calls = []
    monkeypatch.setattr(
        auto_upload,
        "status",
        lambda: {"ok": True, "mode": "off", "overlay": None},
    )
    monkeypatch.setattr(
        auto_upload,
        "preview",
        lambda *, refresh: preview_calls.append(refresh)
        or {"ok": True, "refresh": refresh},
    )
    monkeypatch.setattr(
        auto_upload,
        "pause",
        lambda: pause_calls.append(True) or {"ok": True, "mode": "paused"},
    )

    status_code, body = _get(server, "/api/auto-upload/status")
    assert status_code == 200
    assert body["mode"] == "off"

    status_code, body = _get(server, "/api/auto-upload/preview")
    assert status_code == 200
    assert body["refresh"] is False

    status_code, body = _post(server, "/api/auto-upload/preview")
    assert status_code == 200
    assert body["refresh"] is True

    status_code, body = _post(server, "/api/auto-upload/pause")
    assert status_code == 200
    assert body["mode"] == "paused"
    assert preview_calls == [False, True]
    assert pause_calls == [True]


def test_auto_upload_enable_forwards_authorization_profile_hash(server, monkeypatch):
    from clawjournal import auto_upload

    calls = []
    monkeypatch.setattr(
        auto_upload,
        "enable",
        lambda **kwargs: calls.append(kwargs)
        or {"ok": True, "mode": "enabled", "health": "ready"},
    )

    status_code, body = _post(
        server,
        "/api/auto-upload/enable",
        {
            "agent": "codex",
            "accepted_authorization_version": "auth-v1",
            "accepted_retention_version": "ret-v1",
            "accepted_ownership_certification_version": "own-v1",
            "accepted_authorization_profile_hash": "profile-sha256",
        },
    )

    assert status_code == 200
    assert body["mode"] == "enabled"
    assert calls == [
        {
            "agent": "codex",
            "accepted_authorization_version": "auth-v1",
            "accepted_retention_version": "ret-v1",
            "accepted_ownership_certification_version": "own-v1",
            "accepted_authorization_profile_hash": "profile-sha256",
            "challenge_only": False,
            "prepare_for_manual_share": False,
        }
    ]


def test_auto_upload_enable_reports_lock_wait_and_scan_progress(server, monkeypatch):
    from clawjournal import auto_upload

    waiting = Event()
    continue_to_scan = Event()
    scanning = Event()
    finish = Event()
    response = {}
    profile_hash = "profile-progress-v2"
    progress_id = "progress-issue165"

    def fake_enable(**kwargs):
        kwargs["scan_wait_notice"]()
        waiting.set()
        if not continue_to_scan.wait(timeout=5):
            raise AssertionError("test did not release scan-lock wait")
        kwargs["scan_progress"]("codex", 42, 118)
        scanning.set()
        if not finish.wait(timeout=5):
            raise AssertionError("test did not release scan progress")
        return {"ok": True, "mode": "enabled", "health": "ready"}

    monkeypatch.setattr(auto_upload, "enable", fake_enable)

    def post_enable():
        response["value"] = _post(
            server,
            "/api/auto-upload/enable",
            {
                "agent": "codex",
                "accepted_authorization_profile_hash": profile_hash,
                "progress_id": progress_id,
            },
        )

    thread = Thread(target=post_enable, daemon=True)
    thread.start()
    try:
        assert waiting.wait(timeout=5)
        status_code, body = _get(
            server, f"/api/auto-upload/enable-progress/{progress_id}"
        )
        assert status_code == 200
        assert body == {
            "progress_id": progress_id,
            "stage": "waiting_for_scan_lock",
            "message": "Waiting for another scan to finish before refreshing...",
            "source": None,
            "current_project": None,
            "total_projects": None,
            "updated_at": body["updated_at"],
        }

        continue_to_scan.set()
        assert scanning.wait(timeout=5)
        status_code, body = _get(
            server, f"/api/auto-upload/enable-progress/{progress_id}"
        )
        assert status_code == 200
        assert body["stage"] == "scanning"
        assert body["source"] == "codex"
        assert body["current_project"] == 42
        assert body["total_projects"] == 118
        assert body["message"] == "Refreshing Codex source logs: 42/118 projects"
    finally:
        continue_to_scan.set()
        finish.set()
        thread.join(timeout=5)

    assert response["value"][0] == 200
    status_code, body = _get(
        server, f"/api/auto-upload/enable-progress/{progress_id}"
    )
    assert status_code == 200
    assert body["stage"] == "complete"
    assert body["message"] == "Automatic upload enabled."


@pytest.mark.parametrize(
    ("label", "progress_id"),
    [
        ("path traversal", "../../etc/passwd"),
        ("over the length cap", "a" * 129),
        ("embedded whitespace", "has spaces"),
        ("non-ascii", "pr\u00f6gress"),
    ],
)
def test_auto_upload_enable_rejects_an_unusable_progress_id(
    server, monkeypatch, label, progress_id
):
    """The progress id is client-supplied and becomes a URL path segment.

    It is only ever a dict key today, but the filter is what keeps it that way,
    so it is pinned rather than left to the reader to re-derive.
    """
    from clawjournal import auto_upload

    called = []
    monkeypatch.setattr(
        auto_upload,
        "enable",
        lambda **kwargs: called.append(kwargs) or {"ok": True, "mode": "enabled"},
    )

    status, body = _post(
        server,
        "/api/auto-upload/enable",
        {
            "accepted_authorization_profile_hash": "profile-hash",
            "progress_id": progress_id,
        },
    )

    assert status == 400, label
    assert body["error"] == "Invalid progress identifier"
    # Rejected before the enrollment call, not after.
    assert called == []


def test_read_only_challenge_creates_no_progress_state(server, monkeypatch):
    """`challenge_only` cannot enroll, so it must not publish enable progress."""
    from clawjournal import auto_upload

    monkeypatch.setattr(
        auto_upload,
        "enable",
        lambda **kwargs: {"ok": True, "mode": "off", "challenge": {}},
    )

    status, _body = _post(
        server,
        "/api/auto-upload/enable",
        {
            "accepted_authorization_profile_hash": "profile-hash",
            "progress_id": "challenge-only-probe",
            "challenge_only": True,
        },
    )
    assert status == 200

    status, _body = _get(
        server, "/api/auto-upload/enable-progress/challenge-only-probe"
    )
    assert status == 404


def test_auto_upload_enable_publishes_the_refusal_reason(server, monkeypatch):
    """A refused enrollment ends in a terminal stage carrying its reason.

    Without this the poller's last word is whatever stage it happened to catch,
    so the dialog would sit on "scanning" after the attempt was already over.
    """
    from clawjournal import auto_upload

    monkeypatch.setattr(
        auto_upload,
        "enable",
        lambda **kwargs: {"ok": False, "message": "Hosted submissions are closed."},
    )

    _post(
        server,
        "/api/auto-upload/enable",
        {
            "accepted_authorization_profile_hash": "profile-hash",
            "progress_id": "refused-enrollment",
        },
    )

    status, body = _get(
        server, "/api/auto-upload/enable-progress/refused-enrollment"
    )
    assert status == 200
    assert body["stage"] == "failed"
    assert body["message"] == "Hosted submissions are closed."


def test_auto_upload_enable_forwards_manual_share_preparation(server, monkeypatch):
    from clawjournal import auto_upload

    calls = []
    monkeypatch.setattr(
        auto_upload,
        "enable",
        lambda **kwargs: calls.append(kwargs)
        or {
            "ok": False,
            "status": 409,
            "code": "authorization_required",
        },
    )

    status_code, body = _post(
        server,
        "/api/auto-upload/enable",
        {
            "agent": "all",
            "challenge_only": True,
            "prepare_for_manual_share": True,
        },
    )

    assert status_code == 409
    assert body["code"] == "authorization_required"
    assert calls == [
        {
            "agent": "all",
            "accepted_authorization_version": None,
            "accepted_retention_version": None,
            "accepted_ownership_certification_version": None,
            "accepted_authorization_profile_hash": None,
            "challenge_only": True,
            "prepare_for_manual_share": True,
        }
    ]


def test_auto_upload_enable_can_queue_background_enrollment(server, monkeypatch):
    from clawjournal import auto_upload
    from clawjournal.workbench import daemon

    calls = []
    starts = []
    monkeypatch.setattr(
        auto_upload,
        "queue_enable",
        lambda **kwargs: calls.append(kwargs)
        or {
            "ok": True,
            "mode": "off",
            "health": "ready",
            "overlay": "enrollment_pending",
        },
    )
    monkeypatch.setattr(
        daemon,
        "_start_auto_upload_enrollment_worker",
        lambda: starts.append(True) or True,
    )

    status_code, body = _post(
        server,
        "/api/auto-upload/enable",
        {
            "agent": "codex",
            "accepted_authorization_version": "auth-v1",
            "accepted_retention_version": "ret-v1",
            "accepted_ownership_certification_version": "own-v1",
            "accepted_authorization_profile_hash": "profile-sha256",
            "background": True,
        },
    )

    assert status_code == 200
    assert body["overlay"] == "enrollment_pending"
    assert calls == [
        {
            "agent": "codex",
            "accepted_authorization_version": "auth-v1",
            "accepted_retention_version": "ret-v1",
            "accepted_ownership_certification_version": "own-v1",
            "accepted_authorization_profile_hash": "profile-sha256",
        }
    ]
    assert starts == [True]


def test_manual_upload_queues_enrollment_before_returning_receipt(
    server,
    monkeypatch,
):
    from clawjournal import auto_upload
    from clawjournal.workbench import daemon

    queued_calls = []
    starts = []
    monkeypatch.setattr(
        daemon,
        "submit_share_to_hosted",
        lambda *args, **kwargs: {
            "ok": True,
            "receipt_id": "receipt-background",
            "hosted_status": "accepted",
            "shared_at": "2026-07-29T00:00:00+00:00",
            "session_count": 1,
            "bundle_hash": "bundle-hash",
            "redaction_summary": {"total_redactions": 0, "by_type": {}},
        },
    )
    monkeypatch.setattr(
        daemon,
        "_fetch_hosted_share_capabilities",
        lambda: {"recurring_upload_api_version": 2},
    )
    monkeypatch.setattr(daemon, "_recurring_offer_available", lambda value: True)
    monkeypatch.setattr(
        auto_upload,
        "queue_enable",
        lambda **kwargs: queued_calls.append(kwargs)
        or {
            "ok": True,
            "mode": "off",
            "overlay": "enrollment_pending",
            "code": "enrollment_queued",
        },
    )
    monkeypatch.setattr(
        daemon,
        "_start_auto_upload_enrollment_worker",
        lambda: starts.append(True) or True,
    )
    daemon.WorkbenchHandler._last_share_time = 0.0

    status_code, body = _post(
        server,
        "/api/shares/share-background/upload",
        {
            "accept_terms": True,
            "ownership_certification": True,
            "consent_version": "consent-v1",
            "retention_policy_version": "retention-v1",
            "automatic_upload": {
                "agent": "codex",
                "accepted_authorization_version": "auth-v1",
                "accepted_retention_version": "ret-v1",
                "accepted_ownership_certification_version": "own-v1",
                "accepted_authorization_profile_hash": "profile-sha256",
            },
        },
    )

    assert status_code == 200
    assert body["receipt_id"] == "receipt-background"
    assert body["automatic_upload"] == {
        "queued": True,
        "mode": "off",
        "code": "enrollment_queued",
        "message": None,
    }
    assert queued_calls == [
        {
            "agent": "codex",
            "accepted_authorization_version": "auth-v1",
            "accepted_retention_version": "ret-v1",
            "accepted_ownership_certification_version": "own-v1",
            "accepted_authorization_profile_hash": "profile-sha256",
        }
    ]
    assert starts == [True]


def test_auto_upload_get_status_is_local_only(server, monkeypatch):
    from clawjournal import auto_upload
    from clawjournal.workbench import daemon

    def unexpected_network(*args, **kwargs):
        raise AssertionError("GET status must not invoke network")

    monkeypatch.setattr(auto_upload, "fetch_capabilities", unexpected_network)
    monkeypatch.setattr(auto_upload, "_load_config_readonly", lambda: {})
    monkeypatch.setattr(auto_upload, "hook_diagnostics", lambda *args, **kwargs: {})
    monkeypatch.setattr(daemon.urllib.request, "urlopen", unexpected_network)

    status_code, body = _get(server, "/api/auto-upload/status")

    assert status_code == 200
    assert body["ok"] is True
    assert body["mode"] == "off"


def test_config_allowlist_does_not_report_success_when_persistence_fails(
    server, monkeypatch
):
    monkeypatch.setattr(
        "clawjournal.config.load_config", lambda: {"allowlist_entries": []}
    )
    monkeypatch.setattr("clawjournal.config.save_config", lambda _config: False)

    status_code, body = _post(
        server,
        "/api/allowlist",
        {"type": "exact", "text": "private value"},
    )

    assert status_code == 500
    assert "persistence could not be confirmed" in body["error"]


@pytest.mark.parametrize(
    ("current", "lock_available", "expected_code"),
    [
        ({"ok": True, "mode": "off", "overlay": None}, None, "not_enabled"),
        ({"ok": True, "mode": "paused", "overlay": None}, None, "paused"),
        (
            {
                "ok": True,
                "mode": "enabled",
                "health": "action_required",
                "overlay": None,
            },
            None,
            "action_required",
        ),
        ({"ok": True, "mode": "enabled", "overlay": None}, False, "already_running"),
    ],
)
def test_auto_upload_run_rejects_ineligible_state_before_spawning(
    server, monkeypatch, current, lock_available, expected_code
):
    from clawjournal import auto_upload
    from clawjournal.workbench import daemon

    def unexpected_thread(*args, **kwargs):
        raise AssertionError("ineligible run must not construct a worker thread")

    def unexpected_cycle(*args, **kwargs):
        raise AssertionError("ineligible run must not execute a cycle")

    class LockProbe:
        def __enter__(self):
            if lock_available is None:
                raise AssertionError("ineligible run must not probe the runner lock")
            return lock_available

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(auto_upload, "status", lambda: dict(current))
    monkeypatch.setattr(auto_upload, "run_cycle", unexpected_cycle)
    monkeypatch.setattr(
        auto_upload,
        "whole_run_lock",
        lambda *, blocking: LockProbe(),
    )
    monkeypatch.setattr(daemon, "_auto_upload_run_thread", None)
    monkeypatch.setattr(daemon, "threading", SimpleNamespace(Thread=unexpected_thread))

    status_code, body = _post(server, "/api/auto-upload/run")

    assert status_code == 409
    assert body["ok"] is False
    assert body["code"] == expected_code
    assert daemon._auto_upload_run_thread is None


def test_auto_upload_run_allows_hook_only_action_with_stale_overlay_if_lock_free(
    server, monkeypatch
):
    from clawjournal import auto_upload
    from clawjournal.workbench import daemon

    threads = []

    class AvailableLock:
        def __enter__(self):
            return True

        def __exit__(self, *args):
            return False

    class DeferredThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False
            threads.append(self)

        def is_alive(self):
            return self.started

        def start(self):
            self.started = True

    monkeypatch.setattr(
        auto_upload,
        "status",
        lambda: {
            "ok": True,
            "mode": "enabled",
            "health": "action_required",
            "run_now_allowed": True,
            "overlay": "running",
        },
    )
    monkeypatch.setattr(
        auto_upload,
        "whole_run_lock",
        lambda *, blocking: AvailableLock(),
    )
    monkeypatch.setattr(daemon, "_auto_upload_run_thread", None)
    monkeypatch.setattr(daemon, "threading", SimpleNamespace(Thread=DeferredThread))

    status_code, body = _post(server, "/api/auto-upload/run")

    assert status_code == 200
    assert body["overlay"] == "running"
    assert len(threads) == 1
    assert threads[0].started is True


def _seed_timeline(index_setup):
    from urllib.parse import quote

    from clawjournal.events.cost.schema import ensure_cost_schema
    from clawjournal.events.incidents.schema import ensure_incidents_schema
    from clawjournal.events.schema import ensure_schema as ensure_events_schema
    from clawjournal.events.view import ensure_view_schema

    conn = open_index()
    try:
        ensure_events_schema(conn)
        ensure_view_schema(conn)
        ensure_cost_schema(conn)
        ensure_incidents_schema(conn)

        vendor_file = index_setup / "timeline_vendor.jsonl"
        vendor_file.write_text(
            '{"type":"user_message","message":{"content":"debug the failing cache auth flow"}}\n'
            '{"type":"tool_call","tool_name":"Bash","command":"pytest tests/test_auth.py"}\n'
            '{"type":"tool_result","output":"401 unauthorized"}\n',
            encoding="utf-8",
        )
        root_key = "claude:demo-proj:parent-root"
        child_key = "claude:demo-proj:child-agent"
        conn.execute(
            "UPDATE sessions SET session_key = ?, display_title = ? WHERE session_id = ?",
            (root_key, "Demo timeline session", "sess-0"),
        )
        root_id = conn.execute(
            """
            INSERT INTO event_sessions (
                session_key, parent_session_key, client, started_at, ended_at, status
            ) VALUES (?, NULL, 'claude', '2026-04-22T10:00:00Z', '2026-04-22T10:08:00Z', 'closed')
            """,
            (root_key,),
        ).lastrowid
        child_id = conn.execute(
            """
            INSERT INTO event_sessions (
                session_key, parent_session_key, parent_session_id, client,
                started_at, ended_at, status
            ) VALUES (?, ?, ?, 'claude', '2026-04-22T10:04:00Z', '2026-04-22T10:05:00Z', 'closed')
            """,
            (child_key, root_key, root_id),
        ).lastrowid
        first_id = conn.execute(
            """
            INSERT INTO events (
                session_id, type, event_key, event_at, ingested_at, source,
                source_path, source_offset, seq, client, confidence, lossiness, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                root_id,
                "user_message",
                "user_message:1",
                "2026-04-22T10:00:00Z",
                "2026-04-22T10:00:01Z",
                "claude-jsonl",
                str(vendor_file),
                0,
                0,
                "claude",
                "high",
                "none",
                '{"message":{"content":"debug the failing cache auth flow"}}',
            ),
        ).lastrowid
        second_id = conn.execute(
            """
            INSERT INTO events (
                session_id, type, event_key, event_at, ingested_at, source,
                source_path, source_offset, seq, client, confidence, lossiness, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                root_id,
                "tool_call",
                "tool_call:1",
                "2026-04-22T10:00:03Z",
                "2026-04-22T10:00:04Z",
                "claude-jsonl",
                str(vendor_file),
                82,
                0,
                "claude",
                "high",
                "partial",
                '{"tool_name":"Bash","command":"pytest tests/test_auth.py"}',
            ),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO events (
                session_id, type, event_key, event_at, ingested_at, source,
                source_path, source_offset, seq, client, confidence, lossiness, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                root_id,
                "tool_result",
                "tool_result:1",
                "2026-04-22T10:00:05Z",
                "2026-04-22T10:00:06Z",
                "claude-jsonl",
                str(vendor_file),
                153,
                0,
                "claude",
                "medium",
                "none",
                '{"output":"401 unauthorized"}',
            ),
        )
        conn.execute(
            """
            INSERT INTO events (
                session_id, type, event_key, event_at, ingested_at, source,
                source_path, source_offset, seq, client, confidence, lossiness, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                child_id,
                "tool_call",
                "tool_call:child",
                "2026-04-22T10:04:01Z",
                "2026-04-22T10:04:02Z",
                "hook",
                str(vendor_file),
                200,
                0,
                "claude",
                "high",
                "none",
                '{"tool_name":"Read","path":"README.md"}',
            ),
        )
        conn.execute(
            """
            INSERT INTO token_usage (
                event_id, session_id, model, service_tier, data_source, input, output,
                cache_read, cache_write, reasoning, cost_estimate, event_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                second_id,
                root_id,
                "claude-sonnet-4",
                "standard",
                "api",
                120,
                42,
                10,
                0,
                8,
                0.0137,
                "2026-04-22T10:00:03Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO cost_anomalies (
                session_id, turn_event_id, kind, confidence, evidence_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                root_id,
                second_id,
                "cache_read_collapse",
                "medium",
                '{"before": 200, "after": 10}',
                "2026-04-22T10:00:08Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO incidents (
                session_id, kind, first_event_id, last_event_id,
                evidence_json, count, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                root_id,
                "loop_exact_repeat",
                second_id,
                second_id,
                '{"fingerprint":"pytest tests/test_auth.py"}',
                3,
                "medium",
                "2026-04-22T10:00:09Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "root_key": root_key,
        "child_key": child_key,
        "root_url": f"/timeline/{quote(root_key, safe='')}",
        "child_url": f"/timeline/{quote(child_key, safe='')}",
        "legacy_url": "/timeline/sess-0",
        "spa_session_url": "/session/sess-0",
        "first_event_id": int(first_id),
        "second_event_id": int(second_id),
    }


class TestSessionsAPI:
    def test_list_sessions(self, server):
        status, data = _get(server, "/api/sessions")
        assert status == 200
        assert len(data) == 3

    def test_list_sessions_with_limit(self, server):
        status, data = _get(server, "/api/sessions?limit=2")
        assert status == 200
        assert len(data) == 2

    def test_list_sessions_with_multiple_statuses(self, server):
        status, data = _post(server, "/api/sessions/sess-0", {"status": "shortlisted"})
        assert status == 200
        assert data["ok"] is True

        status, data = _post(server, "/api/sessions/sess-1", {"status": "blocked"})
        assert status == 200
        assert data["ok"] is True

        status, data = _get(server, "/api/sessions?status=new&status=shortlisted")
        assert status == 200
        assert {s["session_id"] for s in data} == {"sess-0", "sess-2"}

    def test_get_session_detail(self, server):
        status, data = _get(server, "/api/sessions/sess-0")
        assert status == 200
        assert data["session_id"] == "sess-0"
        assert "messages" in data

    def test_checkpoint_family_projects_as_one_complete_session(self, server):
        def checkpoint(index: int, content: str) -> dict:
            session_id = "logical-long" if index == 0 else f"logical-long_seg-{index:04d}"
            return {
                "session_id": session_id,
                "logical_session_id": "logical-long",
                "project": "logical-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "raw_source_path": "C:/tmp/logical-long.jsonl",
                "start_time": f"2025-02-01T00:0{index}:00+00:00",
                "end_time": f"2025-02-01T00:0{index + 1}:00+00:00",
                "segment_index": index,
                "segment_message_range": [index * 2, index * 2 + 1],
                "segment_reason": "bounded_checkpoint" if index == 0 else "active_tail",
                "segment_sealed": index == 0,
                "messages": [
                    {"role": "user", "content": content, "tool_uses": []},
                    {"role": "assistant", "content": f"answer {index}", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 1,
                    "tool_uses": 0,
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
            }

        conn = open_index()
        try:
            upsert_sessions(conn, [
                checkpoint(0, "opening request"),
                checkpoint(1, "unique-tail-search-needle"),
            ])
        finally:
            conn.close()

        status, rows = _get(server, "/api/sessions?project=logical-project")
        assert status == 200
        assert [(row["session_id"], row["checkpoint_count"]) for row in rows] == [
            ("logical-long", 2)
        ]

        status, detail = _get(server, "/api/sessions/logical-long_seg-0001")
        assert status == 200
        assert detail["session_id"] == "logical-long"
        assert [message["content"] for message in detail["messages"]] == [
            "opening request",
            "answer 0",
            "unique-tail-search-needle",
            "answer 1",
        ]

        status, search = _get(server, "/api/search?q=unique-tail-search-needle")
        assert status == 200
        assert [row["session_id"] for row in search] == ["logical-long"]

        status, scoring_error = _post(
            server, "/api/sessions/logical-long/score", {"backend": "auto"}
        )
        assert status == 409
        assert scoring_error["block_reason"] == "logical_scoring_not_supported"

        status, override_error = _post(
            server,
            "/api/sessions/logical-long",
            {"ai_failure_value_score": 1},
        )
        assert status == 409
        assert override_error["block_reason"] == "logical_scoring_not_supported"
        for field, value in (
            ("ai_summary", "not a conversation-level score"),
            ("ai_effort_estimate", 0.9),
        ):
            status, override_error = _post(
                server,
                "/api/sessions/logical-long",
                {field: value},
            )
            assert status == 409
            assert (
                override_error["block_reason"]
                == "logical_scoring_not_supported"
            )

        status, result = _post(
            server,
            "/api/sessions/logical-long",
            {"status": "shortlisted", "hold_state": "pending_review"},
        )
        assert status == 200
        assert result["ok"] is True
        conn = open_index()
        try:
            states = conn.execute(
                "SELECT review_status, hold_state FROM sessions "
                "WHERE logical_session_id = 'logical-long' ORDER BY segment_index"
            ).fetchall()
            assert [(row["review_status"], row["hold_state"]) for row in states] == [
                ("shortlisted", "pending_review"),
                ("shortlisted", "pending_review"),
            ]
        finally:
            conn.close()

    def test_logical_update_validates_before_changing_family(self, server):
        def checkpoint(index: int) -> dict:
            session_id = "validated-family" if index == 0 else "validated-family_seg-0001"
            return {
                "session_id": session_id,
                "logical_session_id": "validated-family",
                "project": "logical-project",
                "source": "claude",
                "raw_source_path": "C:/tmp/validated-family.jsonl",
                "segment_index": index,
                "segment_message_range": [index, index],
                "segment_reason": "bounded_checkpoint" if index == 0 else "active_tail",
                "segment_sealed": index == 0,
                "messages": [{
                    "role": "user" if index == 0 else "assistant",
                    "content": f"message {index}",
                    "tool_uses": [],
                }],
                "stats": {},
            }

        conn = open_index()
        try:
            upsert_sessions(conn, [checkpoint(0), checkpoint(1)])
        finally:
            conn.close()

        status, data = _post(
            server,
            "/api/sessions/validated-family",
            {"status": "approved", "ai_quality_score": 99},
        )
        assert status == 409
        assert data["block_reason"] == "logical_scoring_not_supported"

        status, data = _post(
            server,
            "/api/sessions/validated-family",
            {"status": "approved", "hold_state": "not-a-hold-state"},
        )
        assert status == 400
        assert "invalid hold_state" in data["error"]

        conn = open_index()
        try:
            states = conn.execute(
                "SELECT review_status, hold_state FROM sessions "
                "WHERE logical_session_id = 'validated-family' ORDER BY segment_index"
            ).fetchall()
            assert [(row["review_status"], row["hold_state"]) for row in states] == [
                ("new", "auto_redacted"),
                ("new", "auto_redacted"),
            ]
        finally:
            conn.close()

    def test_encoded_session_id_routes(self, server, monkeypatch):
        from urllib.parse import quote

        session_id = "claude-science:org-1:frame-1"
        conn = open_index()
        try:
            upsert_sessions(conn, [{
                "session_id": session_id,
                "project": "claude-science:lab",
                "source": "claude-science",
                "model": "claude-science",
                "messages": [
                    {"role": "user", "content": "Inspect the trace", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 0,
                    "tool_uses": 0,
                    "input_tokens": 1,
                    "output_tokens": 0,
                },
            }])
        finally:
            conn.close()

        encoded = quote(session_id, safe="")
        status, data = _get(server, f"/api/sessions/{encoded}")
        assert status == 200
        assert data["session_id"] == session_id

        status, data = _post(server, f"/api/sessions/{encoded}", {"status": "approved"})
        assert status == 200
        assert data["ok"] is True

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session",
            lambda conn, sid, model=None, backend="auto", **kwargs: SimpleNamespace(
                quality=4,
                reason=f"scored {sid}",
                detail_json='{"substance": 4}',
                task_type="analysis",
                outcome_label="completed",
                value_labels=[],
                risk_level=[],
                display_title="Encoded route scored",
                effort_estimate=1.0,
                summary="Scored through encoded API route",
            ),
        )
        status, data = _post(server, f"/api/sessions/{encoded}/score")
        assert status == 200
        assert data["ok"] is True

        status, detail = _get(server, f"/api/sessions/{encoded}")
        assert status == 200
        assert detail["review_status"] == "approved"
        assert detail["ai_summary"] == "Scored through encoded API route"

    def test_get_session_not_found(self, server):
        status, data = _get(server, "/api/sessions/nonexistent")
        assert status == 404

    def test_redaction_report_applies_policy_rules(self, server, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})

        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "policy-sess",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "MySecretName and PartnerDev use api.foo.internal", "tool_uses": []},
                {"role": "assistant", "content": "PartnerDev confirmed api.foo.internal is live.", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1,
                "assistant_messages": 1,
                "tool_uses": 0,
                "input_tokens": 100,
                "output_tokens": 50,
            },
        }])
        conn.close()

        assert _post(server, "/api/policies", {
            "policy_type": "redact_string",
            "value": "MySecretName",
        })[0] == 201
        assert _post(server, "/api/policies", {
            "policy_type": "redact_username",
            "value": "PartnerDev",
        })[0] == 201
        assert _post(server, "/api/policies", {
            "policy_type": "block_domain",
            "value": "*.internal",
        })[0] == 201

        status, data = _get(server, "/api/sessions/policy-sess/redaction-report")
        assert status == 200
        redacted = json.dumps(data["redacted_session"])
        assert "MySecretName" not in redacted
        assert "PartnerDev" not in redacted
        assert "foo.internal" not in redacted
        assert data["ai_coverage"] == "disabled"
        assert any(entry["type"] == "blocked_domain" for entry in data["redaction_log"])

    def test_redaction_report_ai_review_uses_bounded_configured_timeout(
        self, server, monkeypatch
    ):
        captured = {}

        def fake_review(session, **kwargs):
            captured["session_id"] = session["session_id"]
            captured["timeout_seconds"] = kwargs["timeout_seconds"]
            return []

        monkeypatch.setenv("CLAWJOURNAL_UPLOAD_PII_TIMEOUT_SECONDS", "23")
        monkeypatch.setattr(
            "clawjournal.redaction.pii.review_session_pii_with_agent", fake_review
        )

        status, data = _get(
            server, "/api/sessions/sess-0/redaction-report?ai_pii=1"
        )

        assert status == 200
        assert data["ai_coverage"] == "full"
        assert captured == {"session_id": "sess-0", "timeout_seconds": 23}

    def test_update_session_status(self, server):
        status, data = _post(server, "/api/sessions/sess-0", {"status": "approved"})
        assert status == 200
        assert data["ok"] is True

        # Verify it persisted
        status, detail = _get(server, "/api/sessions/sess-0")
        assert detail["review_status"] == "approved"

    def test_redaction_preview_rejects_an_oversized_ai_finding_before_snapshot(self, server, monkeypatch):
        value = 'Xy' * 60
        conn = open_index()
        upsert_sessions(conn, [{'session_id': 'ai-boundary-review', 'project': 'test-project',
            'source': 'codex', 'messages': [{'role': 'user', 'content': value}], 'stats': {}}])
        conn.close()
        monkeypatch.setattr('clawjournal.redaction.pii.review_session_pii_with_agent',
            lambda *a, **kw: [{'session_id': 'ai-boundary-review', 'entity_type': 'email',
                              'entity_text': value, 'source': 'ai', 'confidence': .99}])
        status, data = _get(server, '/api/sessions/ai-boundary-review/redaction-report?ai_pii=1')
        assert status == 422
        assert data['block_reason'] == 'redaction_boundary'
        assert 'review_snapshot_id' not in data
        conn = open_index()
        assert conn.execute("SELECT COUNT(*) FROM share_review_snapshots WHERE session_id = 'ai-boundary-review'").fetchone()[0] == 0
        conn.close()

    def test_bulk_route_does_not_shadow_a_session_id(self, server):
        conn = open_index()
        try:
            upsert_sessions(conn, [{
                "session_id": "bulk-status",
                "project": "test-project",
                "source": "codex",
                "messages": [],
                "stats": {},
            }])
        finally:
            conn.close()

        status, data = _post(
            server,
            "/api/sessions/bulk-status",
            {"status": "approved"},
        )

        assert status == 200
        assert data["ok"] is True
        assert _get(
            server,
            "/api/sessions/bulk-status",
        )[1]["review_status"] == "approved"

    def test_bulk_update_review_status_deduplicates_and_reports_missing(self, server):
        status, data = _post(
            server,
            "/api/session-status/bulk",
            {
                "session_ids": [
                    "sess-1",
                    "missing-session",
                    "sess-0",
                    "sess-1",
                ],
                "status": "approved",
            },
        )

        assert status == 200
        assert data == {
            "updated_ids": ["sess-1", "sess-0"],
            "missing_ids": ["missing-session"],
        }
        assert _get(server, "/api/sessions/sess-0")[1]["review_status"] == "approved"
        assert _get(server, "/api/sessions/sess-1")[1]["review_status"] == "approved"

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"session_ids": [], "status": "approved"},
            {"session_ids": ["sess-0"] * 101, "status": "approved"},
            {"session_ids": ["sess-0", 1], "status": "approved"},
            {"session_ids": ["sess-0"], "status": "new"},
            {"session_ids": ["sess-0"], "status": []},
            {"session_ids": ["sess-0"], "status": {}},
            {"session_ids": ["sess-0"], "status": None},
        ],
    )
    def test_bulk_update_review_status_validates_request(self, server, body):
        status, data = _post(server, "/api/session-status/bulk", body)

        assert status == 400
        assert "error" in data

    def test_skipped_session_stays_out_of_new_queue_after_reindex(self, server):
        status, data = _post(server, "/api/sessions/sess-0", {"status": "blocked"})
        assert status == 200
        assert data["ok"] is True

        conn = open_index()
        try:
            upsert_sessions(conn, [{
                "session_id": "sess-0",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "start_time": "2025-01-01T00:00:00+00:00",
                "end_time": "2025-01-01T00:10:00+00:00",
                "messages": [
                    {"role": "user", "content": "Task 0: fix the bug", "tool_uses": []},
                    {"role": "assistant", "content": "Done.", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 1,
                    "tool_uses": 0,
                    "input_tokens": 100,
                    "output_tokens": 50,
                },
            }])
        finally:
            conn.close()

        status, queue = _get(server, "/api/sessions?status=new")
        assert status == 200
        assert {s["session_id"] for s in queue} == {"sess-1", "sess-2"}

        status, detail = _get(server, "/api/sessions/sess-0")
        assert status == 200
        assert detail["review_status"] == "blocked"

    def test_update_session_requires_evidence_for_high_failure_value(self, server):
        status, data = _post(server, "/api/sessions/sess-0", {"ai_failure_value_score": 4})

        assert status == 400
        assert "require evidence" in data["error"]

    def test_update_session_stores_failure_evidence_for_high_failure_value(self, server):
        status, data = _post(server, "/api/sessions/sess-0", {
            "ai_failure_value_score": 4,
            "ai_failure_evidence": ["The user corrected a fabricated API call."],
        })
        assert status == 200
        assert data["ok"] is True

        status, detail = _get(server, "/api/sessions/sess-0")
        assert status == 200
        assert detail["ai_failure_value_score"] == 4
        assert json.loads(detail["ai_scoring_detail"]) == {
            "ai_failure_evidence": ["The user corrected a fabricated API call."],
        }

    def test_score_session_endpoint_updates_session(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session",
            lambda conn, session_id, model=None, backend="auto", **kwargs: SimpleNamespace(
                quality=4,
                reason="Solid debugging session",
                detail_json='{"substance": 4}',
                task_type="debugging",
                outcome_label="completed",
                value_labels=["tool_rich"],
                risk_level=[],
                display_title="Scored title",
                effort_estimate=2.0,
                summary="Good progress",
            ),
        )

        status, data = _post(server, "/api/sessions/sess-0/score", {"backend": "auto"})
        assert status == 200
        assert data["ok"] is True
        assert data["ai_quality_score"] == 4

        status, detail = _get(server, "/api/sessions/sess-0")
        assert status == 200
        assert detail["ai_quality_score"] == 4
        assert detail["ai_summary"] == "Good progress"

    def test_score_session_endpoint_applies_policy_redaction(self, server, monkeypatch):
        """Manual scoring threads workbench-policy redaction into the prompt."""
        conn = open_index()
        add_policy(conn, "redact_string", "SecretProject")
        add_policy(conn, "redact_username", "kai")
        add_policy(conn, "block_domain", "api.internal")
        conn.close()

        seen_kwargs = {}

        def fake_score(conn, session_id, **kwargs):
            seen_kwargs.update(kwargs)
            return SimpleNamespace(
                quality=4, reason="ok", detail_json="{}", task_type="t",
                outcome_label="resolved", value_labels=[], risk_level=[],
                display_title="T", effort_estimate=0.5, summary="s",
            )

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        status, data = _post(server, "/api/sessions/sess-0/score", {"backend": "auto"})
        assert status == 200
        settings = seen_kwargs["redaction_settings"]
        assert settings["custom_strings"] == ["SecretProject"]
        assert settings["extra_usernames"] == ["kai"]
        assert settings["blocked_domains"] == ["api.internal"]

    def test_score_session_endpoint_rejects_missing_transcript_blob(self, server, index_setup):
        (index_setup / "blobs" / "sess-0.json").unlink()

        status, data = _post(server, "/api/sessions/sess-0/score")
        assert status == 503
        assert "Re-run `clawjournal scan`" in data["error"]

    @staticmethod
    def _scored():
        return SimpleNamespace(
            quality=4, reason="ok", detail_json="{}", task_type="t",
            outcome_label="resolved", value_labels=[], risk_level=[],
            display_title="T", effort_estimate=0.5, summary="s",
        )

    @staticmethod
    def _confirm_codex_with_claude_fallback(monkeypatch):
        monkeypatch.delenv("CLAWJOURNAL_SCORER_BACKEND", raising=False)
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"scorer_backend": "codex"},
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.installed_fallback_chain",
            lambda primary: [primary] + [b for b in ("codex", "claude") if b != primary],
        )

    def test_score_session_endpoint_falls_back_on_unsupported_codex_model(
        self, server, monkeypatch
    ):
        """The Score button uses the confirmed backend and its fallbacks."""
        self._confirm_codex_with_claude_fallback(monkeypatch)
        calls = []

        def fake_score(conn, session_id, model=None, backend="auto", **kwargs):
            calls.append((backend, model))
            if backend == "codex":
                raise RuntimeError(format_codex_runtime_error(
                    1, "", 'ERROR: {"message":"The \'gpt-5.4-mini\' model is not '
                    'supported when using Codex with a ChatGPT account.",'
                    '"code":"model_not_found"}',
                ))
            return self._scored()

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        status, data = _post(server, "/api/sessions/sess-0/score", {"model": "gpt-5.4-mini"})
        assert status == 200
        assert data["ai_quality_score"] == 4
        # The explicit model stays with the requested backend.
        assert calls == [("codex", "gpt-5.4-mini"), ("claude", None)]

    def test_score_session_endpoint_reports_each_unusable_backend(
        self, server, monkeypatch
    ):
        self._confirm_codex_with_claude_fallback(monkeypatch)

        def fake_score(conn, session_id, model=None, backend="auto", **kwargs):
            raise RuntimeError(f"{backend} exited 1: out of credits")

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        status, data = _post(server, "/api/sessions/sess-0/score", {"backend": "auto"})
        assert status == 503
        assert data["error"] == (
            "codex: codex exited 1: out of credits; "
            "claude: claude exited 1: out of credits"
        )

    def test_score_session_endpoint_does_not_fall_back_on_judge_errors(
        self, server, monkeypatch
    ):
        self._confirm_codex_with_claude_fallback(monkeypatch)
        calls = []

        def fake_score(conn, session_id, model=None, backend="auto", **kwargs):
            calls.append(backend)
            raise RuntimeError("could not parse scoring JSON")

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        # An explicit backend in the request wins over the confirmed one.
        status, data = _post(server, "/api/sessions/sess-0/score", {"backend": "claude"})
        assert status == 503
        assert data["error"] == "could not parse scoring JSON"
        assert calls == ["claude"]


class TestStatsAPI:
    def test_stats(self, server):
        status, data = _get(server, "/api/stats")
        assert status == 200
        assert data["total"] == 3
        assert "by_status" in data
        assert "by_source" in data

    def test_stats_count_logical_family_once_and_match_filters(self, server):
        def checkpoint(index: int) -> dict:
            session_id = (
                "stats-family"
                if index == 0
                else f"stats-family_seg-{index:04d}"
            )
            return {
                "session_id": session_id,
                "logical_session_id": "stats-family",
                "project": "stats-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "start_time": f"2025-02-01T00:0{index}:00+00:00",
                "end_time": f"2025-02-01T00:0{index + 1}:00+00:00",
                "segment_index": index,
                "segment_message_range": [index, index],
                "segment_reason": (
                    "bounded_checkpoint" if index == 0 else "active_tail"
                ),
                "segment_sealed": index == 0,
                "raw_source_path": __file__,
                "messages": [
                    {"role": "user", "content": f"checkpoint {index}", "tool_uses": []}
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 0,
                    "tool_uses": 0,
                    "input_tokens": 1,
                    "output_tokens": 0,
                },
            }

        conn = open_index()
        try:
            upsert_sessions(conn, [checkpoint(0), checkpoint(1)])
            conn.execute(
                "UPDATE sessions SET review_status = 'approved', "
                "ai_task_type = 'root-only-ai-type' "
                "WHERE session_id = 'stats-family'"
            )
            conn.execute(
                "UPDATE sessions SET task_type = 'family-debugging' "
                "WHERE logical_session_id = 'stats-family'"
            )
            conn.commit()
        finally:
            conn.close()

        status, data = _get(server, "/api/stats")
        assert status == 200
        assert data["total"] == 4
        assert data["by_status"] == {"new": 4}
        assert data["by_task_type"]["family-debugging"] == 1
        assert "root-only-ai-type" not in data["by_task_type"]

        status, rows = _get(server, "/api/sessions?task_type=family-debugging")
        assert status == 200
        assert [row["session_id"] for row in rows] == ["stats-family"]


class TestScanner:
    def test_scan_once_links_subagent_hierarchy(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        seen = {}

        def fake_discover_projects(source_filter=None):
            seen["source_filter"] = source_filter
            return []

        monkeypatch.setattr("clawjournal.workbench.daemon.discover_projects", fake_discover_projects)

        called = {}

        def fake_link(conn):
            called["linked"] = True
            return 3

        monkeypatch.setattr("clawjournal.workbench.daemon.link_subagent_hierarchy", fake_link)

        scanner = Scanner(source_filter="cursor")
        results = scanner.scan_once()

        assert results == {}
        assert seen["source_filter"] == "cursor"
        assert called["linked"] is True
        assert scanner.last_linked_count == 3

    def test_scan_once_tracks_updated_and_unchanged_sessions(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [
                {"source": "codex", "dir_name": "project", "locator": None}
            ],
        )
        parsed = [{"session_id": "existing-session"}]
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.parse_project_sessions",
            lambda *args, **kwargs: parsed,
        )

        def fake_upsert(conn, sessions, *, stats=None):
            assert sessions is parsed
            assert stats is not None
            stats.update(inserted=0, updated=1, unchanged=2)
            return 0

        monkeypatch.setattr("clawjournal.workbench.daemon.upsert_sessions", fake_upsert)
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.run_findings_pipeline",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )

        scanner = Scanner(source_filter="codex")
        results = scanner.scan_once()

        assert results == {"codex": 0}
        assert scanner.last_updated_count == 1
        assert scanner.last_unchanged_count == 2
        assert scanner.last_updated_by_source == {"codex": 1}
        assert scanner.last_unchanged_by_source == {"codex": 2}

    def test_strict_scan_reports_partial_enrolled_source_failure(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [
                {
                    "source": "claude",
                    "dir_name": "PRIVATE_PROJECT_GOOD_SENTINEL",
                    "locator": None,
                },
                {
                    "source": "claude",
                    "dir_name": "PRIVATE_PROJECT_BAD_SENTINEL",
                    "locator": None,
                },
                {
                    "source": "codex",
                    "dir_name": "UNRELATED_PROJECT_SENTINEL",
                    "locator": None,
                },
            ],
        )
        parsed_projects = []

        def parse_project(dir_name, **kwargs):
            parsed_projects.append(dir_name)
            logging.getLogger("clawjournal.parsing.parser").warning(
                "lower parser project=%s", dir_name
            )
            if dir_name == "PRIVATE_PROJECT_BAD_SENTINEL":
                raise RuntimeError(
                    "PRIVATE_EXCEPTION_SENTINEL /private/project/path"
                )
            return []

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.parse_project_sessions", parse_project
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )
        caplog.set_level(logging.DEBUG)

        report = Scanner().scan_once_strict(["claude"])

        assert report["ok"] is False
        assert report["discovered_sources"] == ["claude"]
        assert report["failures"] == [
            {"source": "claude", "stage": "parse", "code": "parse_failed"}
        ]
        assert parsed_projects == [
            "PRIVATE_PROJECT_GOOD_SENTINEL",
            "PRIVATE_PROJECT_BAD_SENTINEL",
        ]
        combined = json.dumps(report) + caplog.text
        assert "PRIVATE_PROJECT" not in combined
        assert "UNRELATED_PROJECT_SENTINEL" not in combined
        assert "PRIVATE_EXCEPTION_SENTINEL" not in combined
        assert "/private/project/path" not in combined
        assert "Traceback" not in caplog.text
        assert "parse_failed" in caplog.text

    def _patch_progress_scan_environment(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db"
        )
        monkeypatch.setattr(
            "clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs"
        )
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [
                {
                    "source": "claude",
                    "dir_name": "PRIVATE_PROJECT_ONE_SENTINEL",
                    "locator": None,
                },
                {
                    "source": "claude",
                    "dir_name": "PRIVATE_PROJECT_TWO_SENTINEL",
                    "locator": None,
                },
                {
                    "source": "codex",
                    "dir_name": "EXCLUDED_PROJECT_SENTINEL",
                    "locator": None,
                },
            ],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.parse_project_sessions",
            lambda dir_name, **kwargs: [],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )

    def test_strict_scan_progress_reports_only_sources_and_counters(
        self, tmp_path, monkeypatch
    ):
        """Excluded sources don't inflate the total, and each report carries
        the source and counters only — never project names or paths."""
        self._patch_progress_scan_environment(tmp_path, monkeypatch)
        seen: list[tuple[str, int, int]] = []

        report = Scanner().scan_once_strict(
            ["claude"], progress=lambda *args: seen.append(args)
        )

        assert report["ok"] is True
        assert seen == [("claude", 1, 2), ("claude", 2, 2)]

    def test_strict_scan_survives_a_broken_progress_callback(
        self, tmp_path, monkeypatch
    ):
        """A raising progress callback is dropped after its first failure and
        must neither fail the fail-closed scan nor leak into its report."""
        self._patch_progress_scan_environment(tmp_path, monkeypatch)
        seen: list[tuple[str, int, int]] = []

        def broken(source, position, total):
            seen.append((source, position, total))
            raise RuntimeError("PRIVATE_CALLBACK_SENTINEL")

        report = Scanner().scan_once_strict(["claude"], progress=broken)

        assert report["ok"] is True
        assert report["failures"] == []
        assert seen == [("claude", 1, 2)]
        assert "PRIVATE_CALLBACK_SENTINEL" not in json.dumps(report)

    @pytest.mark.parametrize(
        ("store_error", "expected_code"),
        [
            (RuntimeError("PRIVATE_STORE_SENTINEL"), "store_failed"),
            (sqlite3.OperationalError("database is locked"), "index_busy"),
            # OperationalError also covers corruption and full disks, which
            # must not masquerade as transient contention.
            (
                sqlite3.OperationalError("database disk image is malformed"),
                "store_failed",
            ),
        ],
    )
    def test_strict_scan_labels_store_failures_distinctly(
        self, tmp_path, monkeypatch, store_error, expected_code
    ):
        """A failed index write is not a parse problem: it gets stage=store,
        and a lock timeout gets its own code so cross-process contention is
        diagnosable as contention instead of sending someone at the logs."""
        self._patch_progress_scan_environment(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.parse_project_sessions",
            lambda dir_name, **kwargs: [
                {
                    "session_id": f"session-{dir_name[-12:]}",
                    "_raw_source_fingerprint": ("a", "b", "c", "d", "e"),
                }
            ],
        )

        def failing_upsert(_conn, _sessions, stats=None):
            raise store_error

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.upsert_sessions", failing_upsert
        )

        report = Scanner().scan_once_strict(["claude"])

        assert report["ok"] is False
        assert report["failures"] == [
            {"source": "claude", "stage": "store", "code": expected_code},
            {"source": "claude", "stage": "store", "code": expected_code},
        ]
        assert "PRIVATE_STORE_SENTINEL" not in json.dumps(report)

    def test_strict_scan_fails_closed_busy_when_lock_held(
        self, tmp_path, monkeypatch
    ):
        """A refresh that cannot get the cross-process scan lock within its
        wait fails closed with a busy report — it must not contend for
        SQLite writes it would lose — and fires on_wait exactly once."""
        self._patch_progress_scan_environment(tmp_path, monkeypatch)
        waits: list[str] = []

        with _scan_process_lock(wait_seconds=None) as held:
            assert held is True
            report = Scanner().scan_once_strict(
                ["claude"],
                on_wait=lambda: waits.append("waited"),
                lock_wait_seconds=0.0,
            )

        assert report["ok"] is False
        assert report["busy"] is True
        assert report["failures"] == [
            {"source": "*", "stage": "lock", "code": "scanner_busy"}
        ]
        assert waits == ["waited"]
        # With the lock free again the same call succeeds.
        clean = Scanner().scan_once_strict(["claude"])
        assert clean["ok"] is True

    def test_background_tick_skips_while_another_process_scans(
        self, tmp_path, monkeypatch
    ):
        """The background loop must yield to a CLI scan, not contend with it;
        the next tick catches up."""
        self._patch_progress_scan_environment(tmp_path, monkeypatch)

        with _scan_process_lock(wait_seconds=None) as held:
            assert held is True
            assert Scanner()._scan_tick() is None

        assert Scanner()._scan_tick() == {}

    def test_scan_once_fails_closed_when_lock_wait_expires(
        self, tmp_path, monkeypatch
    ):
        """A normal scan must not bypass a lock held by a strict scan."""
        self._patch_progress_scan_environment(tmp_path, monkeypatch)
        scanner = Scanner()
        monkeypatch.setattr(
            scanner,
            "_scan_once_report",
            lambda **_kwargs: pytest.fail("a busy scan must not touch the index"),
        )

        with _scan_process_lock(wait_seconds=None) as held:
            assert held is True
            with pytest.raises(ScanBusyError, match="Another scan"):
                scanner.scan_once(lock_wait_seconds=0.0)

    @pytest.mark.parametrize("source", ["claude", "codex"])
    def test_strict_scan_rejects_malformed_jsonl_without_partial_upsert(
        self, tmp_path, monkeypatch, source
    ):
        monkeypatch.setattr(
            "clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db"
        )
        monkeypatch.setattr(
            "clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs"
        )
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )
        raw_file = tmp_path / f"{source}-session.jsonl"
        raw_file.write_text(
            '{"type":"session_meta","timestamp":"2026-07-15T00:00:00Z"}\n'
            '{"truncated":',
            encoding="utf-8",
        )
        if source == "claude":
            project_dir = tmp_path / "claude-project"
            project_dir.mkdir()
            raw_file.rename(project_dir / raw_file.name)
            locator = {
                "native_project_dir": project_dir,
                "local_agent_sessions": [],
            }
        else:
            locator = None
            monkeypatch.setattr(
                "clawjournal.parsing.parser._get_codex_project_index",
                lambda: {"test-project": [raw_file]},
            )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [{
                "source": source,
                "dir_name": "test-project",
                "locator": locator,
            }],
        )

        report = Scanner().scan_once_strict([source])

        assert report["ok"] is False
        assert report["failures"] == [
            {"source": source, "stage": "parse", "code": "parse_failed"}
        ]
        conn = open_index()
        try:
            assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        finally:
            conn.close()

    def test_strict_scan_logs_no_raw_session_or_findings_exception(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [
                {
                    "source": "claude",
                    "dir_name": "RAW_PROJECT_PATH_SENTINEL",
                    "locator": None,
                }
            ],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.parse_project_sessions",
            lambda *args, **kwargs: [{
                "session_id": "RAW_SESSION_ID_SENTINEL",
                "raw_source_path": "/private/raw/session.jsonl",
                "_raw_source_fingerprint": (1, 2, 3, 4, "a" * 64),
            }],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.upsert_sessions",
            lambda conn, sessions, *, stats: 1,
        )

        def fail_findings(*args, **kwargs):
            assert kwargs["safe_logging"] is True
            logging.getLogger("clawjournal.workbench.findings_pipeline").error(
                "raw id=%s path=%s",
                "RAW_SESSION_ID_SENTINEL",
                "RAW_PROJECT_PATH_SENTINEL",
            )
            raise RuntimeError("RAW_FINDINGS_EXCEPTION_SENTINEL")

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.run_findings_pipeline", fail_findings
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )
        caplog.set_level(logging.DEBUG)

        report = Scanner().scan_once_strict(["claude"])

        assert report["failures"] == [
            {"source": "claude", "stage": "findings", "code": "findings_failed"}
        ]
        assert "RAW_SESSION_ID_SENTINEL" not in caplog.text
        assert "RAW_PROJECT_PATH_SENTINEL" not in caplog.text
        assert "RAW_FINDINGS_EXCEPTION_SENTINEL" not in caplog.text
        assert "Traceback" not in caplog.text
        assert "findings_failed" in caplog.text

    def test_strict_scan_backfill_logs_only_bounded_failure(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})

        def fail_backfill(conn, *, config, safe_logging):
            assert safe_logging is True
            try:
                raise RuntimeError("RAW_BACKFILL_EXCEPTION_SENTINEL")
            except RuntimeError:
                logging.getLogger(
                    "clawjournal.workbench.findings_pipeline"
                ).exception(
                    "raw id=%s path=%s",
                    "RAW_BACKFILL_SESSION_SENTINEL",
                    "/private/backfill/project",
                )
            raise RuntimeError("RAW_OUTER_BACKFILL_SENTINEL")

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.drain_findings_backfill", fail_backfill
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )
        caplog.set_level(logging.DEBUG)

        report = Scanner().scan_once_strict(["claude"])

        assert report["ok"] is False
        assert "backfill_failed" in caplog.text
        assert "RAW_BACKFILL" not in caplog.text
        assert "RAW_OUTER_BACKFILL_SENTINEL" not in caplog.text
        assert "/private/backfill/project" not in caplog.text
        assert "Traceback" not in caplog.text


    def test_transport_zip_omits_local_export_path_but_keeps_disk_manifest(
        self, tmp_path
    ):
        sentinel = "/Users/alice/.clawjournal/shares/private-bundle"
        manifest_path = tmp_path / "manifest.json"
        manifest_path.write_text(
            json.dumps({
                "share_id": "share-1",
                "export_path": sentinel,
                "session_count": 1,
            }),
            encoding="utf-8",
        )
        (tmp_path / "sessions.jsonl").write_text("{}\n", encoding="utf-8")
        (tmp_path / "trufflehog.post-pii.json").write_text(
            "{}\n", encoding="utf-8"
        )
        (tmp_path / "secret-scan.post-pii.json").write_text(
            "{}\n", encoding="utf-8"
        )

        zip_bytes = _build_share_zip(tmp_path)

        with zipfile.ZipFile(BytesIO(zip_bytes)) as archive:
            transported_bytes = archive.read("manifest.json")
            transported = json.loads(transported_bytes)
        assert "export_path" not in transported
        assert sentinel.encode("utf-8") not in transported_bytes
        assert (
            json.loads(manifest_path.read_text(encoding="utf-8"))["export_path"]
            == sentinel
        )

    def test_finalized_share_zip_reuses_and_invalidates_cached_bytes(self, tmp_path):
        (tmp_path / "sessions.jsonl").write_text('{"value":1}\n', encoding="utf-8")
        (tmp_path / "manifest.json").write_text(
            json.dumps({"share_id": "share-1", "session_count": 1}),
            encoding="utf-8",
        )
        (tmp_path / "trufflehog.post-pii.json").write_text("{}\n", encoding="utf-8")
        (tmp_path / "secret-scan.post-pii.json").write_text("{}\n", encoding="utf-8")

        first_path, first_reused = _finalized_share_zip(tmp_path)
        first_bytes = first_path.read_bytes()
        first_mtime = first_path.stat().st_mtime_ns

        second_path, second_reused = _finalized_share_zip(tmp_path)
        assert second_path == first_path
        assert second_reused is True
        assert first_reused is False
        assert second_path.stat().st_mtime_ns == first_mtime

        (tmp_path / "sessions.jsonl").write_text(
            '{"value":2,"changed":true}\n',
            encoding="utf-8",
        )
        third_path, third_reused = _finalized_share_zip(tmp_path)
        assert third_reused is False
        assert third_path.read_bytes() != first_bytes
        with zipfile.ZipFile(third_path) as archive:
            assert b'"changed":true' in archive.read("sessions.jsonl")

    def test_strict_scan_fails_when_enrolled_source_is_not_discovered(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr(
            "clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config"
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.discover_projects",
            lambda source_filter=None: [],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.link_subagent_hierarchy", lambda conn: 0
        )

        report = Scanner().scan_once_strict(["codex"])

        assert report["ok"] is False
        assert report["missing_sources"] == ["codex"]
        assert report["failures"] == [
            {
                "source": "codex",
                "stage": "discovery",
                "code": "source_not_discovered",
            }
        ]

    def test_score_unscored_once_uses_default_agent_scoring(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        conn = open_index()
        now = datetime.now(timezone.utc)
        upsert_sessions(conn, [{
            "session_id": "sess-1",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            # Settled session (last activity well before the settle window),
            # so the auto-scorer grades it rather than deferring it as in-flight.
            "start_time": (now - timedelta(minutes=20)).isoformat(),
            "end_time": (now - timedelta(minutes=10)).isoformat(),
            "messages": [
                {"role": "user", "content": "Fix it", "tool_uses": []},
                {"role": "assistant", "content": "Done", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1, "assistant_messages": 1,
                "tool_uses": 0, "input_tokens": 100, "output_tokens": 50,
            },
        }])
        conn.close()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session",
            lambda conn, session_id, model=None, backend="auto": SimpleNamespace(
                quality=5,
                reason="Strong trace",
                detail_json='{"substance": 5}',
                task_type="debugging",
                outcome_label="resolved",
                value_labels=["tool_rich"],
                risk_level=[],
                display_title="Great trace",
                effort_estimate=0.8,
                summary="Useful fix",
                failure_value_score=5,
                recovery_labels=["user_corrected_recovery"],
                failure_attribution="agent_caused",
                failure_modes=["reasoning_fabrication"],
                learning_summary="Useful failure trace",
                scorer_backend="test",
                scorer_model="test-model",
                rubric_git_sha="test-sha",
                scored_at=now.isoformat(),
            ),
        )

        scanner = Scanner(source_filter="claude")
        scored = scanner.score_unscored_once(limit=5)
        assert scored == 1

        conn = open_index()
        row = conn.execute(
            "SELECT ai_quality_score, ai_score_reason, ai_summary FROM sessions WHERE session_id = ?",
            ("sess-1",),
        ).fetchone()
        conn.close()
        assert row["ai_quality_score"] == 5
        assert row["ai_score_reason"] == "Strong trace"
        assert row["ai_summary"] == "Useful fix"

    def test_score_unscored_once_disables_on_no_backend_error(self, tmp_path, monkeypatch):
        """A missing backend must trip the durable fixed-code circuit breaker."""
        from clawjournal.scoring.backends import NO_BACKEND_DETECTED_ERROR

        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        now = datetime.now(timezone.utc)
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "sess-nb",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "start_time": now.isoformat(),
            "messages": [{"role": "user", "content": "Fix it", "tool_uses": []}],
            "stats": {"user_messages": 1, "assistant_messages": 0, "tool_uses": 0},
        }])
        conn.close()

        def boom(conn, session_id, model=None, backend="auto"):
            raise RuntimeError(
                f"{NO_BACKEND_DETECTED_ERROR}. Install a supported agent CLI, "
                "set CLAWJOURNAL_SCORER_BACKEND, or pass --backend explicitly."
            )

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", boom)

        scanner = Scanner(source_filter="claude")
        assert scanner.score_unscored_once(limit=5) == 0
        assert scanner._auto_score_disabled_reason == "backend_missing"

    def _settled_session(self, sid, now):
        return {
            "session_id": sid, "project": "p", "source": "claude", "model": "m",
            "start_time": (now - timedelta(minutes=20)).isoformat(),
            "end_time": (now - timedelta(minutes=10)).isoformat(),
            "messages": [{"role": "user", "content": "Fix it", "tool_uses": []},
                         {"role": "assistant", "content": "Done", "tool_uses": []}],
            "stats": {"user_messages": 1, "assistant_messages": 1, "tool_uses": 0,
                      "input_tokens": 100, "output_tokens": 50},
        }

    def _ok_result(self, now):
        return SimpleNamespace(
            quality=4, reason="ok", detail_json="{}", task_type="t",
            outcome_label="resolved", value_labels=[], risk_level=[], display_title="T",
            effort_estimate=0.5, summary="s", failure_value_score=4, recovery_labels=[],
            failure_attribution="agent_caused", failure_modes=[], learning_summary="l",
            scorer_backend="claude", scorer_model="haiku", rubric_git_sha="sha",
            scored_at=now.isoformat())

    def test_score_unscored_once_falls_back_to_next_backend(self, tmp_path, monkeypatch):
        """codex out of credits -> auto-switch to the next installed backend."""
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        now = datetime.now(timezone.utc)
        conn = open_index()
        upsert_sessions(conn, [self._settled_session("sess-fb", now)])
        conn.close()

        monkeypatch.setattr("clawjournal.workbench.daemon.resolve_backend", lambda b: "codex")
        monkeypatch.setattr("clawjournal.workbench.daemon.installed_fallback_chain",
                            lambda primary: ["codex", "claude"])
        seen = []

        def fake_score(conn, session_id, model=None, backend="auto"):
            seen.append(backend)
            if backend == "codex":
                raise RuntimeError("codex exited 1: ERROR: Your workspace is out of credits.")
            return self._ok_result(now)

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner(source_filter="claude")
        assert scanner.score_unscored_once(limit=5) == 1
        assert seen == ["codex", "claude"]  # tried codex, fell back to claude
        assert scanner._auto_score_disabled_reason is None

    def test_score_unscored_once_disables_when_all_backends_unavailable(self, tmp_path, monkeypatch):
        """Every backend out of credits -> arm the circuit breaker, don't loop."""
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        now = datetime.now(timezone.utc)
        conn = open_index()
        upsert_sessions(conn, [self._settled_session("sess-all", now)])
        conn.close()

        monkeypatch.setattr("clawjournal.workbench.daemon.resolve_backend", lambda b: "codex")
        monkeypatch.setattr("clawjournal.workbench.daemon.installed_fallback_chain",
                            lambda primary: ["codex", "claude"])

        def boom(conn, session_id, model=None, backend="auto"):
            raise RuntimeError("ERROR: out of credits.")

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", boom)

        scanner = Scanner(source_filter="claude")
        assert scanner.score_unscored_once(limit=5) == 0
        assert scanner._auto_score_disabled_reason is not None

    def test_score_unscored_once_respects_since_window(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        old = datetime.now(timezone.utc) - timedelta(days=30)
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "old-sess",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "start_time": old.isoformat(),
            "end_time": (old + timedelta(minutes=10)).isoformat(),
            "messages": [
                {"role": "user", "content": "Fix it", "tool_uses": []},
                {"role": "assistant", "content": "Done", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1, "assistant_messages": 1,
                "tool_uses": 0, "input_tokens": 100, "output_tokens": 50,
            },
        }])
        conn.close()

        calls = {"count": 0}

        def fake_score(*args, **kwargs):
            calls["count"] += 1
            raise AssertionError("old sessions should not be scored")

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner(source_filter="claude")
        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        assert scanner.score_unscored_once(limit=5, since=since) == 0
        assert calls["count"] == 0

    def test_score_unscored_once_uses_failure_corpus_even_with_scan_filter(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        now = datetime.now(timezone.utc)
        conn = open_index()
        upsert_sessions(conn, [
            {
                "session_id": "cursor-sess",
                "project": "test-project",
                "source": "cursor",
                "model": "cursor",
                "start_time": now.isoformat(),
                "messages": [{"role": "user", "content": "Cursor task"}],
                "stats": {"user_messages": 1, "assistant_messages": 0, "tool_uses": 0},
            },
            {
                "session_id": "codex-sess",
                "project": "test-project",
                "source": "codex",
                "model": "gpt-5",
                "start_time": (now - timedelta(minutes=1)).isoformat(),
                "messages": [{"role": "user", "content": "Codex task"}],
                "stats": {"user_messages": 1, "assistant_messages": 0, "tool_uses": 0},
            },
        ])
        conn.close()

        scored_ids = []

        def fake_score(conn, session_id, model=None, backend="auto"):
            scored_ids.append(session_id)
            return SimpleNamespace(
                quality=4,
                reason="Good trace",
                detail_json='{"substance": 4}',
                task_type="debugging",
                outcome_label="resolved",
                value_labels=[],
                risk_level=[],
                display_title="Good trace",
                effort_estimate=0.5,
                summary="Useful trace",
                failure_value_score=4,
                recovery_labels=[],
                failure_attribution="agent_caused",
                failure_modes=[],
                learning_summary="Useful failure trace",
                scorer_backend="test",
                scorer_model="test-model",
                rubric_git_sha="test-sha",
                scored_at=now.isoformat(),
            )

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner(source_filter="cursor")
        assert scanner.score_unscored_once(limit=5) == 1
        assert scored_ids == ["codex-sess"]

    def test_score_unscored_once_respects_confirmed_source_scope(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {"source": "claude"})

        now = datetime.now(timezone.utc)
        claude = self._settled_session("claude-sess", now)
        codex = {
            **self._settled_session("codex-sess", now),
            "source": "codex",
            "model": "gpt-5",
            "start_time": (now - timedelta(minutes=5)).isoformat(),
            "end_time": (now - timedelta(minutes=4)).isoformat(),
        }
        conn = open_index()
        upsert_sessions(conn, [claude, codex])
        conn.close()

        scored_ids = []

        def fake_score(conn, session_id, **kwargs):
            scored_ids.append(session_id)
            return self._ok_result(now)

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner()
        assert scanner.score_unscored_once(limit=5) == 1
        assert scored_ids == ["claude-sess"]

    def test_score_unscored_once_does_not_widen_unsupported_confirmed_source(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {"source": "gemini"})

        now = datetime.now(timezone.utc)
        codex = {
            **self._settled_session("codex-sess", now),
            "source": "codex",
            "model": "gpt-5",
        }
        conn = open_index()
        upsert_sessions(conn, [codex])
        conn.close()

        def fake_score(*args, **kwargs):
            raise AssertionError("codex must not be scored under a gemini source scope")

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner()
        assert scanner.score_unscored_once(limit=5) == 0

    def test_score_unscored_once_skips_held_and_excluded_without_starving(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        now = datetime.now(timezone.utc)
        held = self._settled_session("held", now)
        held["start_time"] = (now - timedelta(minutes=20)).isoformat()
        held["end_time"] = (now - timedelta(minutes=10)).isoformat()
        excluded = self._settled_session("excluded", now)
        excluded["project"] = "claude:private-repo"
        excluded["start_time"] = (now - timedelta(minutes=21)).isoformat()
        excluded["end_time"] = (now - timedelta(minutes=11)).isoformat()
        ok = self._settled_session("ok", now)
        ok["start_time"] = (now - timedelta(minutes=22)).isoformat()
        ok["end_time"] = (now - timedelta(minutes=12)).isoformat()

        conn = open_index()
        upsert_sessions(conn, [held, excluded, ok])
        set_hold_state(conn, "held", "pending_review", changed_by="test", reason="test")
        add_policy(conn, "exclude_project", "private-repo")
        conn.close()

        scored_ids = []

        def fake_score(conn, session_id, **kwargs):
            scored_ids.append(session_id)
            return self._ok_result(now)

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner(source_filter="claude")
        assert scanner.score_unscored_once(limit=1) == 1
        assert scored_ids == ["ok"]

    def test_score_unscored_once_passes_policy_redaction_settings(self, tmp_path, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
        monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
        monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "clawjournal_config")
        monkeypatch.setattr("clawjournal.workbench.daemon.CONFIG_DIR", tmp_path / "clawjournal_config")

        now = datetime.now(timezone.utc)
        conn = open_index()
        upsert_sessions(conn, [self._settled_session("redact-me", now)])
        add_policy(conn, "redact_string", "SecretProject")
        add_policy(conn, "redact_username", "kai")
        add_policy(conn, "block_domain", "api.internal")
        conn.close()

        seen_kwargs = []

        def fake_score(conn, session_id, **kwargs):
            seen_kwargs.append(kwargs)
            return self._ok_result(now)

        monkeypatch.setattr("clawjournal.scoring.scoring.score_session", fake_score)

        scanner = Scanner(source_filter="claude")
        assert scanner.score_unscored_once(limit=1) == 1
        settings = seen_kwargs[0]["redaction_settings"]
        assert settings["custom_strings"] == ["SecretProject"]
        assert settings["extra_usernames"] == ["kai"]
        assert settings["blocked_domains"] == ["api.internal"]


class TestScanAPI:
    def test_scanner_coalesces_a_scan_request_while_another_scan_is_active(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db"
        )
        scanner = Scanner()
        entered = Event()
        release = Event()
        completed: list[dict[str, int]] = []

        def slow_report(*, required_sources):
            assert required_sources is None
            entered.set()
            assert release.wait(timeout=2)
            return {"new_by_source": {"codex": 1}}

        monkeypatch.setattr(scanner, "_scan_once_report", slow_report)
        thread = Thread(target=lambda: completed.append(scanner.scan_once()))
        thread.start()
        assert entered.wait(timeout=2)

        assert scanner.scan_once_if_idle() is None

        release.set()
        thread.join(timeout=2)
        assert completed == [{"codex": 1}]

    def test_endpoint_reports_new_updated_and_unchanged_by_source(
        self, server_with_scanner, monkeypatch
    ):
        port, scanner = server_with_scanner
        scanner.scan_once_if_idle = lambda: {"codex": 0, "claude": 2}
        scanner.last_updated_by_source = {"codex": 1}
        scanner.last_unchanged_by_source = {"codex": 4, "claude": 3}
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.trigger_scoring_warmup",
            lambda active_scanner: {"status": "disabled"},
        )

        status, data = _post(port, "/api/scan")

        assert status == 200
        assert data["new_sessions"] == {"codex": 0, "claude": 2}
        assert data["updated_sessions"] == {"codex": 1}
        assert data["unchanged_sessions"] == {"codex": 4, "claude": 3}

    def test_endpoint_coalesces_when_a_scan_is_already_running(
        self, server_with_scanner
    ):
        port, scanner = server_with_scanner
        scanner.scan_once_if_idle = lambda: None

        status, data = _post(port, "/api/scan")

        assert status == 202
        assert data == {
            "ok": True,
            "status": "already_running",
            "new_sessions": {},
            "updated_sessions": {},
            "unchanged_sessions": {},
        }


class TestDesktopAPI:
    def test_health_probe_identifies_clawjournal_without_disclosing_token(self, server):
        from pathlib import Path
        from clawjournal.paths import API_TOKEN_FILENAME, api_health_proof
        from clawjournal.workbench.index import INDEX_DB

        challenge = "01" * 16
        status, data = _get(
            server,
            f"/.well-known/clawjournal?challenge={challenge}",
            skip_auth=True,
        )
        assert status == 200
        token = (
            Path(str(INDEX_DB)).parent / API_TOKEN_FILENAME
        ).read_text().strip()
        assert data == {
            "ok": True,
            "service": "clawjournal",
            "proof": api_health_proof(token, challenge),
        }

        status, body = _get(server, "/.well-known/clawjournal", skip_auth=True)
        assert status == 400
        assert body == {"error": "invalid challenge"}

        status, body = _get(server, "/api/stats", skip_auth=True)
        assert status == 401
        assert body == ""

    def test_open_notification_is_authenticated_and_scheduled_off_thread(
        self, server, monkeypatch
    ):
        calls: list[str] = []
        monkeypatch.setattr(
            "clawjournal.desktop.note_opened_async",
            lambda: calls.append("scheduled") or True,
        )

        status, data = _post(server, "/api/desktop/opened")
        assert status == 200
        assert data == {"ok": True, "scheduled": True}
        assert calls == ["scheduled"]

        status, body = _post(server, "/api/desktop/opened", skip_auth=True)
        assert status == 401
        assert body == ""
        assert calls == ["scheduled"]


class TestScoringWarmupAPI:
    def test_endpoint_returns_disabled_without_scanner(self, server):
        status, data = _post(server, "/api/scoring/warmup")

        assert status == 200
        assert data["status"] == "disabled"

    def test_endpoint_requires_confirmation_for_detected_backend(self, server_with_scanner, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.detect_available_backend", lambda: "codex")
        monkeypatch.setattr("clawjournal.workbench.daemon.require_backend_command", lambda backend: backend)
        port, scanner = server_with_scanner

        status, data = _post(port, "/api/scoring/warmup")

        assert status == 200
        assert data["status"] == "needs_confirmation"
        assert data["backend"] == "codex"
        assert scanner.calls == []

    def test_endpoint_starts_after_confirmation_and_persists_backend(self, server_with_scanner, monkeypatch):
        config: dict[str, object] = {}
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: dict(config))
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda cfg: config.update(cfg))
        monkeypatch.setattr("clawjournal.workbench.daemon.detect_available_backend", lambda: "codex")
        monkeypatch.setattr("clawjournal.workbench.daemon.require_backend_command", lambda backend: backend)
        port, scanner = server_with_scanner

        status, data = _post(
            port,
            "/api/scoring/warmup",
            {"confirm_backend": True, "backend": "codex"},
        )

        assert status == 200
        assert data["status"] == "started"
        assert data["backend"] == "codex"
        assert data["limit"] == 20
        assert scanner.calls == [{"limit": 20, "backend": "codex"}]
        assert config["scorer_backend"] == "codex"
        assert "scorer_backend_confirmed_at" in config

    def test_endpoint_reports_already_running_from_scanner(self, server_with_scanner, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"scorer_backend": "codex"},
        )
        monkeypatch.setattr("clawjournal.workbench.daemon.require_backend_command", lambda backend: backend)
        port, scanner = server_with_scanner
        scanner.status = "already_running"

        status, data = _post(port, "/api/scoring/warmup")

        assert status == 200
        assert data["status"] == "already_running"
        assert scanner.calls == [{"limit": 20, "backend": "codex"}]

    def test_helper_starts_when_confirmed_backend_missing_but_fallback_installed(self, monkeypatch):
        calls = []
        scanner = SimpleNamespace(
            trigger_auto_score=lambda **kw: calls.append(kw) or {"status": "started", **kw}
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"scorer_backend": "codex"},
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.installed_fallback_chain",
            lambda primary: ["codex", "claude"],
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.resolve_backend",
            lambda backend: backend,
        )

        def require_backend(backend):
            if backend == "codex":
                raise RuntimeError("codex CLI not found. Install it.")
            return backend

        monkeypatch.setattr("clawjournal.workbench.daemon.require_backend_command", require_backend)

        result = trigger_scoring_warmup(scanner)

        assert result == {"status": "started", "limit": 20, "backend": "codex"}
        assert calls == [{"limit": 20, "backend": "codex"}]

    def test_helper_disables_when_no_backend_detected(self, monkeypatch):
        scanner = SimpleNamespace(trigger_auto_score=lambda **kw: {"status": "started"})
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.detect_available_backend", lambda: None)

        result = trigger_scoring_warmup(scanner)

        assert result["status"] == "disabled"


class TestDurableScoringAPI:
    def test_status_and_control_require_bearer_auth(self, server):
        assert _get(server, "/api/scoring/status", skip_auth=True)[0] == 401
        assert _post(
            server,
            "/api/scoring/control",
            {"action": "pause"},
            skip_auth=True,
        )[0] == 401

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"action": "unknown"},
            {"action": "pause", "extra": True},
            {"action": ["pause"]},
        ],
    )
    def test_control_rejects_every_non_contract_body(self, server, body):
        status, response = _post(server, "/api/scoring/control", body)

        assert status == 400
        assert set(response) == {"error"}

    def test_status_uses_complete_fallback_chain_and_discloses_no_session(
        self, server, monkeypatch
    ):
        from clawjournal.workbench import scoring_queue

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"scorer_backend": "codex"},
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.installed_fallback_chain",
            lambda _primary: ["codex", "claude"],
        )
        conn = open_index()
        try:
            scoring_queue.enqueue_session_ids(conn, ["sess-0"])
            job = scoring_queue.claim_next_job(conn, owner="worker")
            scoring_queue.update_job_stage(
                conn,
                job["job_id"],
                "worker",
                "locating_evidence",
                current=2,
                total=7,
            )
            scoring_queue.record_backend_action_required(
                conn, "codex", "backend_auth"
            )
        finally:
            conn.close()

        status, response = _get(server, "/api/scoring/status")

        assert status == 200
        assert response == {
            "enabled": True,
            "backend": "codex",
            "worker_state": "running",
            "counts": {
                "pending": 0,
                "running": 1,
                "retry_wait": 0,
                "succeeded": 0,
                "failed": 0,
            },
            "current": {
                "job_id": job["job_id"],
                "stage": "locating_evidence",
                "progress_current": 2,
                "progress_total": 7,
            },
            "next_retry_at": None,
            "action_required_code": None,
        }
        assert "sess-0" not in json.dumps(response)

    def test_pause_and_resume_round_trip_persisted_control(
        self, server, monkeypatch
    ):
        config = {"scorer_backend": "codex"}
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config", lambda: dict(config)
        )

        def save(updated):
            config.clear()
            config.update(updated)
            return True

        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", save)
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.installed_fallback_chain",
            lambda _primary: ["codex"],
        )

        status, paused = _post(
            server, "/api/scoring/control", {"action": "pause"}
        )
        assert status == 200
        assert paused["status"]["worker_state"] == "disabled"
        assert config["scoring_warmup_declined"] is True

        status, resumed = _post(
            server, "/api/scoring/control", {"action": "resume"}
        )
        assert status == 200
        assert resumed["status"]["enabled"] is True
        assert resumed["status"]["worker_state"] == "idle"
        assert "scoring_warmup_declined" not in config


class TestDurableScoringWorker:
    @staticmethod
    def _result() -> SimpleNamespace:
        now = datetime.now(timezone.utc).isoformat()
        return SimpleNamespace(
            quality=4,
            reason="ok",
            detail_json="{}",
            task_type="debugging",
            outcome_label="resolved",
            value_labels=[],
            risk_level=[],
            display_title="Scored",
            effort_estimate=0.5,
            summary="summary",
            failure_value_score=4,
            recovery_labels=[],
            failure_attribution="agent_caused",
            failure_modes=[],
            learning_summary="learning",
            scorer_backend="codex",
            scorer_model="test",
            rubric_git_sha="sha",
            scored_at=now,
        )

    @staticmethod
    def _one_backend(monkeypatch) -> None:
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.resolve_backend", lambda _backend: "codex"
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.installed_fallback_chain",
            lambda _primary: ["codex"],
        )

    def test_second_worker_cannot_claim_while_first_process_lock_is_held(
        self, index_setup, monkeypatch
    ):
        self._one_backend(monkeypatch)
        entered = Event()
        release = Event()
        calls: list[str] = []

        def fake_score(_conn, session_id, **_kwargs):
            calls.append(session_id)
            entered.set()
            assert release.wait(timeout=5)
            return self._result()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session", fake_score
        )
        first = Scanner(source_filter="claude")
        second = Scanner(source_filter="claude")
        completed: list[int] = []
        thread = Thread(
            target=lambda: completed.append(first.score_unscored_once(limit=1))
        )
        thread.start()
        assert entered.wait(timeout=5)

        assert second.score_unscored_once(limit=1) == 0
        conn = open_index()
        try:
            states = {
                row["state"]: row["count"]
                for row in conn.execute(
                    "SELECT state, COUNT(*) AS count FROM scoring_jobs GROUP BY state"
                )
            }
        finally:
            conn.close()
        assert states == {"pending": 2, "running": 1}
        assert len(calls) == 1

        release.set()
        thread.join(timeout=5)
        assert completed == [1]

    def test_revision_cas_discards_result_if_session_changes_during_call(
        self, index_setup, monkeypatch
    ):
        self._one_backend(monkeypatch)

        def fake_score(_conn, session_id, **_kwargs):
            writer = open_index()
            try:
                writer.execute(
                    "UPDATE sessions SET content_revision = 'new-revision' "
                    "WHERE session_id = ?",
                    (session_id,),
                )
                writer.commit()
            finally:
                writer.close()
            return self._result()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session", fake_score
        )

        assert Scanner(source_filter="claude").score_unscored_once(limit=1) == 0
        conn = open_index()
        try:
            session = conn.execute(
                "SELECT content_revision, ai_quality_score FROM sessions "
                "WHERE session_id = 'sess-0'"
            ).fetchone()
            job = conn.execute(
                "SELECT state, last_error_code FROM scoring_jobs "
                "WHERE session_id = 'sess-0'"
            ).fetchone()
        finally:
            conn.close()
        assert tuple(session) == ("new-revision", None)
        assert tuple(job) == ("cancelled", "stale_revision")

    @pytest.mark.parametrize(
        ("mutation", "expected_code"),
        [
            ("pause", "ineligible"),
            ("hold", "ineligible"),
            ("revision", "stale_revision"),
            ("source", "ineligible"),
            ("exclude", "ineligible"),
        ],
    )
    def test_control_change_aborts_before_next_locator_egress(
        self, index_setup, monkeypatch, mutation, expected_code
    ):
        self._one_backend(monkeypatch)
        config: dict[str, Any] = {}
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config", lambda: dict(config)
        )
        provider_calls: list[str] = []

        def fake_score(_conn, session_id, **kwargs):
            guard = kwargs["before_egress"]
            guard()
            provider_calls.append("locator-1")
            if mutation == "pause":
                config["scoring_warmup_declined"] = True
            elif mutation == "source":
                config["source"] = "codex"
            else:
                writer = open_index()
                try:
                    if mutation == "hold":
                        set_hold_state(
                            writer,
                            session_id,
                            "pending_review",
                            changed_by="test",
                            reason="test",
                        )
                    elif mutation == "exclude":
                        add_policy(writer, "exclude_project", "test-project")
                    else:
                        writer.execute(
                            "UPDATE sessions SET content_revision = 'changed-mid-score' "
                            "WHERE session_id = ?",
                            (session_id,),
                        )
                        writer.commit()
                finally:
                    writer.close()
            guard()
            provider_calls.append("locator-2")
            return self._result()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session", fake_score
        )

        assert Scanner(source_filter="claude").score_unscored_once(limit=1) == 0
        assert provider_calls == ["locator-1"]
        conn = open_index()
        try:
            job = conn.execute(
                "SELECT state, last_error_code FROM scoring_jobs "
                "WHERE session_id = 'sess-0'"
            ).fetchone()
        finally:
            conn.close()
        assert tuple(job) == ("cancelled", expected_code)

    def test_http_waiting_for_background_returns_cached_same_revision(
        self, server, monkeypatch
    ):
        from clawjournal.scoring import egress_lock

        self._one_backend(monkeypatch)
        entered = Event()
        release = Event()
        waiter_attempted = Event()
        calls: list[str] = []
        try_lock = egress_lock._try_lock
        attempts = {"count": 0}

        def observed_try_lock(file):
            attempts["count"] += 1
            if attempts["count"] >= 2:
                waiter_attempted.set()
            return try_lock(file)

        monkeypatch.setattr(egress_lock, "_try_lock", observed_try_lock)

        def fake_score(_conn, session_id, **_kwargs):
            calls.append(session_id)
            entered.set()
            assert release.wait(timeout=5)
            return self._result()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session", fake_score
        )
        scanner = Scanner(source_filter="claude")
        background = Thread(target=lambda: scanner.score_unscored_once(limit=1))
        background.start()
        assert entered.wait(timeout=5)

        responses: list[tuple[int, dict]] = []
        request = Thread(
            target=lambda: responses.append(
                _post(server, "/api/sessions/sess-0/score", {"backend": "codex"})
            )
        )
        request.start()
        assert waiter_attempted.wait(timeout=5)
        release.set()
        background.join(timeout=5)
        request.join(timeout=5)

        assert len(calls) == 1
        assert responses[0][0] == 200
        assert responses[0][1]["cached"] is True
        assert responses[0][1]["ai_quality_score"] == 4

    def test_429_cooldown_restarts_same_scanner_after_deadline(
        self, index_setup, monkeypatch
    ):
        self._one_backend(monkeypatch)
        calls = {"count": 0}

        def fake_score(_conn, _session_id, **_kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("429 Too Many Requests")
            return self._result()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session", fake_score
        )
        scanner = Scanner(source_filter="claude")
        assert scanner.score_unscored_once(limit=1, backend="codex") == 0

        # Advance durable deadlines without replacing/restarting Scanner.
        conn = open_index()
        try:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            conn.execute(
                "UPDATE scoring_jobs SET next_attempt_at = ? "
                "WHERE session_id = 'sess-0'",
                (past,),
            )
            conn.execute(
                "UPDATE scoring_backend_state SET next_attempt_at = ? "
                "WHERE backend = 'codex'",
                (past,),
            )
            conn.commit()
        finally:
            conn.close()

        assert scanner.trigger_auto_score(
            limit=1, backend="codex"
        )["status"] == "started"
        scanner._score_thread.join(timeout=5)
        assert not scanner._score_thread.is_alive()
        assert scanner.last_scored_count == 1
        assert calls["count"] == 2
        conn = open_index()
        try:
            assert conn.execute(
                "SELECT ai_quality_score FROM sessions WHERE session_id = 'sess-0'"
            ).fetchone()[0] == 4
            assert conn.execute(
                "SELECT state FROM scoring_jobs WHERE session_id = 'sess-0'"
            ).fetchone()[0] == "succeeded"
        finally:
            conn.close()

    def test_http_manual_score_atomically_completes_pending_revision_job(
        self, server, monkeypatch
    ):
        from clawjournal.workbench import scoring_queue

        self._one_backend(monkeypatch)
        conn = open_index()
        try:
            conn.execute(
                "UPDATE sessions SET ai_quality_score = 3, "
                "ai_failure_value_score = 3 WHERE session_id != 'sess-0'"
            )
            conn.commit()
            scoring_queue.enqueue_session_ids(conn, ["sess-0"])
        finally:
            conn.close()
        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session",
            lambda _conn, _session_id, **_kwargs: self._result(),
        )

        status, response = _post(
            server, "/api/sessions/sess-0/score", {"backend": "codex"}
        )

        assert status == 200
        assert response["cached"] is False
        conn = open_index()
        try:
            assert tuple(conn.execute(
                "SELECT state, lease_owner, last_error_code FROM scoring_jobs "
                "WHERE session_id = 'sess-0'"
            ).fetchone()) == ("succeeded", None, None)
        finally:
            conn.close()

    def test_share_score_persists_before_unlock_and_queue_cancels_as_complete(
        self, index_setup, monkeypatch
    ):
        from clawjournal import share_flow
        from clawjournal.workbench import scoring_queue

        self._one_backend(monkeypatch)
        conn = open_index()
        try:
            conn.execute(
                "UPDATE sessions SET ai_quality_score = 3, "
                "ai_failure_value_score = 3 WHERE session_id != 'sess-0'"
            )
            conn.commit()
            scoring_queue.enqueue_session_ids(conn, ["sess-0"])
        finally:
            conn.close()
        calls: list[str] = []

        def fake_score(_conn, session_id, **_kwargs):
            calls.append(session_id)
            return self._result()

        monkeypatch.setattr(
            "clawjournal.scoring.scoring.score_session", fake_score
        )
        result = share_flow.score_compute("sess-0", backend="codex")
        assert result["ok"] is True
        assert result["persisted"] is True

        conn = open_index()
        try:
            assert tuple(conn.execute(
                "SELECT state, last_error_code FROM scoring_jobs "
                "WHERE session_id = 'sess-0'"
            ).fetchone()) == ("succeeded", None)
        finally:
            conn.close()

        assert Scanner(source_filter="claude").score_unscored_once(limit=1) == 0
        assert calls == ["sess-0"]
        conn = open_index()
        try:
            job = conn.execute(
                "SELECT state, last_error_code FROM scoring_jobs "
                "WHERE session_id = 'sess-0'"
            ).fetchone()
        finally:
            conn.close()
        assert tuple(job) == ("succeeded", None)

    def test_retry_failed_clears_all_fallback_state_and_requeues(
        self, server, monkeypatch
    ):
        from clawjournal.workbench import scoring_queue

        config = {"scorer_backend": "codex"}
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config", lambda: dict(config)
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.save_config",
            lambda updated: config.clear() or config.update(updated) or True,
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.installed_fallback_chain",
            lambda _primary: ["codex", "claude"],
        )
        conn = open_index()
        try:
            scoring_queue.enqueue_session_ids(conn, ["sess-0"])
            conn.execute(
                "UPDATE scoring_jobs SET state = 'failed', attempt_count = 4, "
                "last_error_code = 'score_failed' WHERE session_id = 'sess-0'"
            )
            conn.commit()
            scoring_queue.record_backend_action_required(
                conn, "codex", "backend_auth"
            )
            scoring_queue.record_backend_cooldown(
                conn, "claude", "backend_rate_limited"
            )
        finally:
            conn.close()

        status, response = _post(
            server, "/api/scoring/control", {"action": "retry_failed"}
        )

        assert status == 200
        assert response["ok"] is True
        assert response["action"] == "retry_failed"
        assert response["retried"] == 1
        conn = open_index()
        try:
            assert scoring_queue.get_backend_state(conn, "codex")["state"] == "ready"
            assert scoring_queue.get_backend_state(conn, "claude")["state"] == "ready"
            assert conn.execute(
                "SELECT state FROM scoring_jobs WHERE session_id = 'sess-0'"
            ).fetchone()[0] == "pending"
        finally:
            conn.close()


class TestProjectsAPI:
    def test_projects(self, server):
        status, data = _get(server, "/api/projects")
        assert status == 200
        assert len(data) >= 1
        assert data[0]["project"] == "test-project"


class TestShareDestinationAPI:
    def test_missing_ingest_url_error_points_to_workbench_submit(self):
        message = _missing_ingest_url_error()

        assert "Share tab's Submit step" in message
        assert "bundle-export <bundle_id> --zip" in message
        assert "CLAWJOURNAL_INGEST_URL" in message

    def test_packaged_default_points_to_rayward_research(self):
        from clawjournal.workbench.daemon import _HOSTED_SHARE_URL_DEFAULT

        assert _HOSTED_SHARE_URL_DEFAULT == "https://data.rayward.ai/share"

    def test_unconfigured_share_destination(self, server, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "")

        status, data = _get(server, "/api/share-destination")

        assert status == 200
        assert data["configured"] is False
        assert data["preferred_upload_flow"] == "browser_zip"
        assert data["cli_ingest_supported"] is False
        assert data["share_page_url"] is None

    def test_configured_share_destination(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon._HOSTED_SHARE_URL",
            "https://data.rayward.ai/share",
        )
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)

        # `_handle_share_destination` fetches hosted capabilities; without a
        # mock this test would hit the real `data.rayward.ai`. Simulate an
        # unreachable hosted service so the handler degrades to its
        # "configured but capabilities unavailable" branch.
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=urllib.error.URLError("hosted unreachable"),
        ):
            status, data = _get(server, "/api/share-destination")

        assert status == 200
        assert data["configured"] is True
        assert data["daemon_upload_supported"] is False
        assert data["preferred_upload_flow"] == "browser_zip"
        assert data["cli_ingest_supported"] is False
        assert data["share_page_url"] == "https://data.rayward.ai/share"
        assert "capabilities could not be loaded" in (data.get("message") or "")

    def test_configured_share_destination_uses_hosted_capabilities(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon._HOSTED_SHARE_URL",
            "https://hosted.example.test/share",
        )
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        capabilities = {
            "submissions_open": False,
            "preferred_upload_flow": "daemon_zip",
            "cli_ingest_supported": False,
            "share_page_url": "https://hosted.example.test/share",
            "submit_page_url": "https://hosted.example.test/submit",
            "maximum_bundle_size": 12345,
            "accepted_manifest_schema_versions": ["1.0.0", "1.1.0"],
            "contact_email": "support@example.test",
            "cache_seconds": 0,
        }

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(capabilities=capabilities),
        ):
            status, data = _get(server, "/api/share-destination")

        assert status == 200
        assert data["configured"] is True
        assert data["daemon_upload_supported"] is True
        assert data["submissions_open"] is False
        assert data["preferred_upload_flow"] == "daemon_zip"
        assert data["submit_page_url"] == "https://hosted.example.test/submit"
        assert data["maximum_bundle_size"] == 12345
        assert data["accepted_manifest_schema_versions"] == ["1.0.0", "1.1.0"]
        assert data["support_contact"] == "support@example.test"

    def test_invalid_share_destination_is_disabled(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon._HOSTED_SHARE_URL",
            "data.rayward.ai/share",
        )

        status, data = _get(server, "/api/share-destination")

        assert status == 200
        assert data["configured"] is False
        assert data["share_page_url"] is None
        assert "HTTPS" in data["message"]

    def test_prefix_lookalike_localhost_share_destination_is_disabled(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon._HOSTED_SHARE_URL",
            "http://localhost.evil.test/share",
        )

        status, data = _get(server, "/api/share-destination")

        assert status == 200
        assert data["configured"] is False
        assert data["share_page_url"] is None

    @pytest.mark.parametrize(
        "share_url",
        (
            "https://data.rayward.ai:not-a-port/share",
            "https://user:password@data.rayward.ai/share",
            "https://[invalid/share",
        ),
    )
    def test_malformed_or_credentialed_share_destination_is_disabled(
        self, monkeypatch, share_url
    ):
        from clawjournal.workbench import daemon

        monkeypatch.setattr(daemon, "_HOSTED_SHARE_URL", share_url)

        configured_url, _message = daemon._validated_hosted_share_url()

        assert configured_url is None

    def test_ipv6_loopback_share_destination_is_allowed(self, monkeypatch):
        from clawjournal.workbench import daemon

        monkeypatch.setattr(
            daemon,
            "_HOSTED_SHARE_URL",
            "http://[::1]:8080/share",
        )

        share_url, _message = daemon._validated_hosted_share_url()

        assert share_url == "http://[::1]:8080/share"


class TestSharesAPI:
    def test_create_and_list(self, server):
        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0", "sess-1"],
            "note": "Test share",
        })
        assert status == 201
        assert "share_id" in data
        assert data["bundle_id"] == data["share_id"]

        status, shares = _get(server, "/api/shares")
        assert status == 200
        assert len(shares) == 1
        assert shares[0]["bundle_id"] == shares[0]["share_id"]

    def test_legacy_bundle_routes_remain_available(self, server):
        status, created = _post(server, "/api/bundles", {
            "session_ids": ["sess-0"],
            "note": "Legacy bundle route",
        })
        assert status == 201
        assert created["bundle_id"] == created["share_id"]

        share_id = created["share_id"]
        status, bundles = _get(server, "/api/bundles")
        assert status == 200
        assert bundles[0]["bundle_id"] == share_id

        status, detail = _get(server, f"/api/bundles/{share_id}")
        assert status == 200
        assert detail["bundle_id"] == share_id

    def test_create_empty_fails(self, server):
        status, data = _post(server, "/api/shares", {"session_ids": []})
        assert status == 400

    def test_create_rejects_revision_changed_after_ui_review(self, server):
        conn = open_index()
        try:
            reviewed_revision = conn.execute(
                "SELECT content_revision FROM sessions WHERE session_id = 'sess-0'"
            ).fetchone()[0]
            session = {
                "session_id": "sess-0",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [
                    {"role": "user", "content": "Task 0: extended result", "tool_uses": []},
                    {"role": "assistant", "content": "Done.", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 1,
                    "tool_uses": 0,
                    "input_tokens": 100,
                    "output_tokens": 50,
                },
            }
            upsert_sessions(conn, [session])
        finally:
            conn.close()

        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0"],
            "expected_revisions": {"sess-0": reviewed_revision},
        })

        assert status == 409
        assert data["block_reason"] == "revision_conflict"
        assert data["blockers"][0]["session_id"] == "sess-0"

    def test_create_rejects_checkpoint_added_after_queue_review(self, server):
        def checkpoint(index: int) -> dict:
            session_id = "share-long" if index == 0 else f"share-long_seg-{index:04d}"
            return {
                "session_id": session_id,
                "logical_session_id": "share-long",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "raw_source_path": "C:/tmp/share-long.jsonl",
                "start_time": f"2025-03-01T00:0{index}:00+00:00",
                "end_time": f"2025-03-01T00:0{index + 1}:00+00:00",
                "segment_index": index,
                "segment_message_range": [index * 2, index * 2 + 1],
                "segment_reason": "bounded_checkpoint" if index < 2 else "active_tail",
                "segment_sealed": index < 2,
                "messages": [
                    {"role": "user", "content": f"question {index}", "tool_uses": []},
                    {"role": "assistant", "content": f"answer {index}", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 1,
                    "tool_uses": 0,
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
            }

        root = checkpoint(0)
        tail = checkpoint(1)
        conn = open_index()
        try:
            upsert_sessions(conn, [root, tail])
            rows = conn.execute(
                "SELECT session_id, content_revision, logical_revision FROM sessions "
                "WHERE logical_session_id = 'share-long' ORDER BY segment_index"
            ).fetchall()
            expected_revisions = {
                row["session_id"]: row["content_revision"] for row in rows
            }
            reviewed_logical_revision = rows[0]["logical_revision"]
            upsert_sessions(conn, [root, tail, checkpoint(2)])
        finally:
            conn.close()

        status, data = _post(server, "/api/shares", {
            "session_ids": ["share-long", "share-long_seg-0001"],
            "expected_revisions": expected_revisions,
            "expected_logical_revisions": {
                "share-long": reviewed_logical_revision,
            },
        })

        assert status == 409
        assert data["block_reason"] == "revision_conflict"
        assert data["blockers"][0]["logical_session_id"] == "share-long"
        assert data["blockers"][0]["member_session_ids"] == [
            "share-long",
            "share-long_seg-0001",
            "share-long_seg-0002",
        ]

    def test_create_rejects_exact_revision_already_shared(self, server):
        from clawjournal.workbench.index import create_share

        conn = open_index()
        try:
            first_share = create_share(conn, ["sess-0"])
            conn.execute(
                "UPDATE shares SET status = 'shared', shared_at = ? WHERE share_id = ?",
                ("2026-07-01T00:00:00+00:00", first_share),
            )
            conn.commit()
        finally:
            conn.close()

        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0"],
        })

        assert status == 409
        assert "already shared" in data["error"]
        assert data["blockers"][0]["session_id"] == "sess-0"

    def test_create_rejects_unapproved_extension_of_shared_trace(self, server):
        from clawjournal.workbench.index import create_share

        conn = open_index()
        try:
            first_share = create_share(conn, ["sess-0"])
            conn.execute(
                "UPDATE shares SET status = 'shared', shared_at = ? WHERE share_id = ?",
                ("2026-07-01T00:00:00+00:00", first_share),
            )
            conn.commit()
            upsert_sessions(conn, [{
                "session_id": "sess-0",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [
                    {"role": "user", "content": "Task 0: extended result", "tool_uses": []},
                    {"role": "assistant", "content": "A new iteration.", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 1,
                    "tool_uses": 0,
                    "input_tokens": 120,
                    "output_tokens": 60,
                },
            }])
        finally:
            conn.close()

        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0"],
        })

        assert status == 409
        assert "fresh approval" in data["error"]
        assert data["blockers"][0]["review_status"] == "new"

    def test_create_rejects_sessions_outside_configured_source_scope(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"source": "both", "projects_confirmed": True},
        )
        conn = open_index()
        try:
            upsert_sessions(conn, [{
                "session_id": "gemini-out",
                "project": "gemini:private",
                "source": "gemini",
                "model": "gemini-cli",
                "start_time": "2025-01-04T00:00:00+00:00",
                "end_time": "2025-01-04T00:10:00+00:00",
                "messages": [{"role": "user", "content": "private", "tool_uses": []}],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 0,
                    "tool_uses": 0,
                    "input_tokens": 10,
                    "output_tokens": 0,
                },
            }])
        finally:
            conn.close()

        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0", "gemini-out"],
            "note": "Source scope test",
        })

        assert status == 409
        assert "source scope" in data["error"]
        assert [b["session_id"] for b in data["blockers"]] == ["gemini-out"]


class TestPoliciesAPI:
    def test_add_and_list(self, server):
        status, data = _post(server, "/api/policies", {
            "policy_type": "redact_string",
            "value": "my-secret",
            "reason": "API key",
        })
        assert status == 201
        # No enabled enrollment exists, so nothing was paused.
        assert data["auto_upload_paused"] is False

        status, policies = _get(server, "/api/policies")
        assert status == 200
        assert len(policies) == 1

    def test_add_missing_fields(self, server):
        status, data = _post(server, "/api/policies", {"policy_type": "redact_string"})
        assert status == 400

    def test_add_reports_auto_upload_pause(self, server):
        from clawjournal.workbench.index import save_auto_upload_enrollment

        conn = open_index()
        save_auto_upload_enrollment(
            conn,
            mode="enabled",
            health="ready",
            generation=1,
            enrolled_at="2026-08-01T00:00:00+00:00",
            client_enrollment_id="client-1",
            enrolled_sources=["claude"],
            enrolled_projects=["project-one"],
        )
        conn.close()

        status, data = _post(server, "/api/policies", {
            "policy_type": "redact_string",
            "value": "my-secret",
        })
        assert status == 201
        # A redaction-profile change pauses recurring uploads; the response
        # must say so, so the UI can surface it at the action site.
        assert data["auto_upload_paused"] is True

        status, removal = _delete(
            server, f"/api/policies/{data['policy_id']}"
        )
        assert status == 200
        # Already paused: the removal changes the profile again but does not
        # newly pause an enabled enrollment.
        assert removal["auto_upload_paused"] is False


class TestFrontendStaleWarning:
    @pytest.mark.parametrize("changed_input", [
        "index.html",
        "public/icons.svg",
        "vite.config.ts",
    ])
    def test_warns_when_build_input_outside_src_is_newer(
        self, tmp_path, monkeypatch, capsys, changed_input
    ):
        frontend = tmp_path / "frontend"
        dist = frontend / "dist"
        monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", dist)

        _write_with_mtime(dist / "index.html", "<!doctype html>", 200)
        _write_with_mtime(frontend / "src" / "App.tsx", "export {}", 100)
        _write_with_mtime(frontend / changed_input, "changed", 300)

        _warn_if_frontend_stale()

        err = capsys.readouterr().err
        assert "frontend bundle is STALE" in err
        assert "build inputs are newer than dist" in err

    def test_silent_when_src_tree_missing_like_packaged_wheel(
        self, tmp_path, monkeypatch, capsys
    ):
        frontend = tmp_path / "frontend"
        dist = frontend / "dist"
        monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", dist)

        _write_with_mtime(dist / "index.html", "<!doctype html>", 100)
        _write_with_mtime(frontend / "public" / "icons.svg", "<svg />", 200)

        _warn_if_frontend_stale()

        assert capsys.readouterr().err == ""

    def test_pinned_stale_warning_asks_for_a_restart_too(
        self, tmp_path, monkeypatch, capsys
    ):
        """Rebuilding does not reach a process serving a startup snapshot."""
        frontend = tmp_path / "frontend"
        dist = frontend / "dist"
        monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", dist)

        _write_with_mtime(dist / "index.html", "<!doctype html>", 100)
        _write_with_mtime(frontend / "src" / "App.tsx", "export {}", 200)

        _warn_if_frontend_stale(pinned=True)

        err = capsys.readouterr().err
        assert "frontend bundle is STALE" in err
        assert "restart the daemon" in err

    def test_pinned_process_does_not_call_a_mid_rebuild_dist_missing(
        self, tmp_path, monkeypatch, capsys
    ):
        """The installer empties dist/ while we serve the copy pinned from it."""
        frontend = tmp_path / "frontend"
        dist = frontend / "dist"
        dist.mkdir(parents=True)
        monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", dist)

        _write_with_mtime(frontend / "src" / "App.tsx", "export {}", 100)

        _warn_if_frontend_stale(pinned=True)
        assert capsys.readouterr().err == ""

        _warn_if_frontend_stale()
        assert "frontend bundle is MISSING" in capsys.readouterr().err


class TestReloadSupervisor:
    def test_reload_child_command_uses_module_invocation(self, monkeypatch):
        import clawjournal.workbench.daemon as daemon

        monkeypatch.setattr(daemon.sys, "executable", "/venv/bin/python")
        monkeypatch.setattr(
            daemon.sys,
            "argv",
            ["clawjournal/cli.py", "serve", "--reload", "--port", "9999"],
        )

        assert _reload_child_command() == [
            "/venv/bin/python",
            "-m",
            "clawjournal.cli",
            "serve",
            "--reload",
            "--port",
            "9999",
        ]


class TestStaticServing:
    def test_placeholder_when_no_frontend(self, server):
        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode()
        assert resp.status == 200
        assert "ClawJournal Workbench" in body

    def test_serves_built_frontend_and_spa_fallback(self, server, index_setup, monkeypatch):
        dist = index_setup / "frontend_dist"
        dist.mkdir()
        (dist / "index.html").write_text("<!DOCTYPE html><title>Built UI</title>", encoding="utf-8")
        (dist / "app.js").write_text("console.log('ok');", encoding="utf-8")
        monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", dist)
        monkeypatch.setattr(
            "clawjournal.desktop.note_opened",
            lambda: pytest.fail("an unauthenticated static GET changed desktop state"),
        )
        monkeypatch.setattr(
            "clawjournal.desktop.note_opened_async",
            lambda: pytest.fail("an unauthenticated static GET scheduled desktop work"),
        )
        seeded = _seed_timeline(index_setup)

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode()
        assert resp.status == 200
        assert "Built UI" in body

        # `/session/<id>` is owned by the SPA's client-side router — the
        # daemon must keep serving the SPA shell there, not the timeline.
        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["spa_session_url"])
        resp = conn.getresponse()
        body = resp.read().decode()
        assert resp.status == 200
        assert "Built UI" in body

        # `/timeline/<legacy_workbench_id>` is the timeline's own surface;
        # the legacy id is resolved to its canonical session_key and the
        # client is redirected to the canonical timeline URL.
        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["legacy_url"], headers=_api_auth_headers())
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 302
        assert resp.getheader("Location") == seeded["root_url"]

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["root_url"], headers=_api_auth_headers())
        resp = conn.getresponse()
        body = resp.read().decode()
        assert resp.status == 200
        assert "Session Timeline" in body
        assert "Built UI" not in body

    def test_serves_startup_snapshot_while_live_dist_is_rebuilt(
        self, index_setup, monkeypatch
    ):
        from http.server import ThreadingHTTPServer

        from clawjournal.workbench import daemon
        from clawjournal.workbench.frontend_snapshot import (
            capture_frontend_snapshot,
        )

        dist = index_setup / "frontend_dist"
        assets = dist / "assets"
        assets.mkdir(parents=True)
        (dist / "index.html").write_text(
            '<!doctype html><script src="/assets/app-old.js"></script>',
            encoding="utf-8",
        )
        (assets / "app-old.js").write_bytes(b"old frontend")
        snapshot = capture_frontend_snapshot(dist, revision="a" * 40)

        monkeypatch.setattr(daemon, "FRONTEND_DIST", dist)
        daemon._open_request_admission()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), WorkbenchHandler)
        srv._frontend_snapshot = snapshot
        thread = Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            (dist / "index.html").write_text(
                '<!doctype html><script src="/assets/app-new.js"></script>',
                encoding="utf-8",
            )
            (assets / "app-old.js").unlink()
            (assets / "app-new.js").write_bytes(b"new frontend")

            conn = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/")
            response = conn.getresponse()
            body = response.read()
            assert response.status == 200
            assert b"app-old.js" in body
            assert b"app-new.js" not in body

            conn = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/assets/app-old.js")
            response = conn.getresponse()
            assert response.status == 200
            assert response.read() == b"old frontend"
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

    def test_unpinnable_frontend_falls_back_to_the_live_build(
        self, index_setup, monkeypatch
    ):
        """Starting inside the installer's rebuild window must not blank the UI.

        Vite empties ``dist/`` before bundling, so a daemon that starts then
        has nothing to pin. It must keep the historical disk-backed serving
        rather than latch an empty snapshot and answer every request with the
        "no frontend built" placeholder for the rest of its life.
        """
        from http.server import ThreadingHTTPServer

        from clawjournal.workbench import daemon
        from clawjournal.workbench.frontend_snapshot import (
            capture_frontend_snapshot,
        )

        dist = index_setup / "frontend_dist"
        (dist / "assets").mkdir(parents=True)
        snapshot = capture_frontend_snapshot(dist, revision="a" * 40)
        assert snapshot is None

        # The build finishes moments later; dist on disk is healthy.
        (dist / "index.html").write_text(
            '<!doctype html><title>Session Timeline</title>'
            '<script src="/assets/app.js"></script>',
            encoding="utf-8",
        )
        (dist / "assets" / "app.js").write_bytes(b"real frontend")

        monkeypatch.setattr(daemon, "FRONTEND_DIST", dist)
        daemon._open_request_admission()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), WorkbenchHandler)
        srv._frontend_snapshot = snapshot
        thread = Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/")
            response = conn.getresponse()
            body = response.read()
            assert response.status == 200
            assert b"Session Timeline" in body
            assert b"ClawJournal Workbench" not in body  # not the placeholder

            conn = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/assets/app.js")
            response = conn.getresponse()
            assert response.status == 200
            assert response.read() == b"real frontend"
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)


class TestTimelineRoute:
    def test_session_timeline_renders_cost_incidents_and_subagents(self, server, index_setup):
        seeded = _seed_timeline(index_setup)

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["root_url"], headers=_api_auth_headers())
        resp = conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 200
        assert "Session Timeline" in body
        assert f'id="event-{seeded["second_event_id"]}"' in body
        assert "cache_read_collapse" in body
        assert "loop_exact_repeat" in body
        assert "Subagent session" in body
        assert "Not captured by this client" in body
        assert "Captured but lossy" in body
        assert "Captured directly" in body

    def test_child_session_route_redirects_to_parent_timeline(self, server, index_setup):
        seeded = _seed_timeline(index_setup)

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["child_url"], headers=_api_auth_headers())
        resp = conn.getresponse()
        resp.read()

        assert resp.status == 302
        assert resp.getheader("Location") == seeded["root_url"]

    def test_unknown_session_key_returns_404_with_not_found_page(self, server, index_setup):
        _seed_timeline(index_setup)

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request(
            "GET",
            "/timeline/claude:nobody:unknown",
            headers=_api_auth_headers(),
        )
        resp = conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 404
        assert "claude:nobody:unknown" in body

    def test_legacy_workbench_id_without_session_key_returns_404(
        self, server, index_setup
    ):
        _seed_timeline(index_setup)

        conn = open_index()
        try:
            conn.execute(
                "UPDATE sessions SET session_key = NULL WHERE session_id = 'sess-1'"
            )
            conn.commit()
        finally:
            conn.close()

        http_conn = HTTPConnection("127.0.0.1", server, timeout=5)
        http_conn.request("GET", "/timeline/sess-1", headers=_api_auth_headers())
        resp = http_conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 404
        assert "sess-1" in body

    def test_html_escapes_event_content_to_block_xss(self, server, index_setup):
        seeded = _seed_timeline(index_setup)

        conn = open_index()
        try:
            conn.execute(
                """
                INSERT INTO events (
                    session_id, type, event_key, event_at, ingested_at, source,
                    source_path, source_offset, seq, client, confidence,
                    lossiness, raw_json
                ) VALUES (
                    (SELECT id FROM event_sessions WHERE session_key = ?),
                    'tool_call', 'tool_call:xss', '2026-04-22T10:01:00Z',
                    '2026-04-22T10:01:01Z', 'claude-jsonl', 'vendor.jsonl',
                    900, 0, 'claude', 'high', 'none',
                    ?
                )
                """,
                (
                    seeded["root_key"],
                    '{"text":"<script>alert(1)</script>"}',
                ),
            )
            conn.commit()
        finally:
            conn.close()

        http_conn = HTTPConnection("127.0.0.1", server, timeout=5)
        http_conn.request("GET", seeded["root_url"], headers=_api_auth_headers())
        resp = http_conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 200
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body

    def test_partially_ingested_child_session_renders_in_place(self, server, index_setup):
        from urllib.parse import quote

        conn = open_index()
        try:
            from clawjournal.events.schema import ensure_schema as ensure_events_schema
            from clawjournal.events.view import ensure_view_schema

            ensure_events_schema(conn)
            ensure_view_schema(conn)
            child_key = "claude:demo-proj:orphan-child"
            missing_parent_key = "claude:demo-proj:missing-parent"
            child_id = conn.execute(
                """
                INSERT INTO event_sessions (
                    session_key, parent_session_key, client, started_at, status
                ) VALUES (?, ?, 'claude', '2026-04-22T11:00:00Z', 'active')
                """,
                (child_key, missing_parent_key),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO events (
                    session_id, type, event_key, event_at, ingested_at, source,
                    source_path, source_offset, seq, client, confidence, lossiness, raw_json
                ) VALUES (?, 'tool_call', 'tool_call:orphan', '2026-04-22T11:00:01Z',
                          '2026-04-22T11:00:02Z', 'hook', 'orphan.jsonl', 0, 0,
                          'claude', 'high', 'none', '{"tool_name":"Read","path":"README.md"}')
                """,
                (child_id,),
            )
            conn.commit()
        finally:
            conn.close()

        http_conn = HTTPConnection("127.0.0.1", server, timeout=5)
        http_conn.request(
            "GET",
            f"/timeline/{quote(child_key, safe='')}",
            headers=_api_auth_headers(),
        )
        resp = http_conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 200
        assert child_key in body
        assert missing_parent_key not in body

    def test_spa_html_sets_httponly_session_cookie(self, server):
        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()

        set_cookie = resp.getheader("Set-Cookie") or ""
        assert "clawjournal_token=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/timeline" in set_cookie

    def test_index_html_no_store_and_assets_cacheable(self, server, tmp_path, monkeypatch):
        # Point the daemon at a real built-shaped dist so the _serve_static
        # text/html branch runs (the index_setup fixture's nonexistent dist would
        # serve the placeholder instead). index.html must be no-store — it
        # references content-hashed asset names, so a cached copy pins the browser
        # to a stale bundle after a rebuild — while hashed /assets/* must stay
        # implicitly cacheable (no Cache-Control), or no-store would defeat
        # content-hash caching.
        dist = tmp_path / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html><html><body>cj</body></html>")
        (dist / "assets" / "app-abc123.js").write_text("console.log('cj')")
        monkeypatch.setattr("clawjournal.workbench.daemon.FRONTEND_DIST", dist)

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "text/html"
        assert resp.getheader("Cache-Control") == "no-store, must-revalidate"

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", "/assets/app-abc123.js")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200
        assert resp.getheader("Cache-Control") is None

    def test_timeline_route_accepts_cookie_auth(self, server, index_setup):
        seeded = _seed_timeline(index_setup)

        from clawjournal.paths import API_TOKEN_FILENAME
        from clawjournal.workbench.index import INDEX_DB
        from pathlib import Path

        token = (
            Path(str(INDEX_DB)).parent / API_TOKEN_FILENAME
        ).read_text().strip()

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request(
            "GET",
            seeded["root_url"],
            headers={"Cookie": f"clawjournal_token={token}"},
        )
        resp = conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 200
        assert "Session Timeline" in body

    def test_timeline_route_rejects_wrong_cookie_value(self, server, index_setup):
        seeded = _seed_timeline(index_setup)

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request(
            "GET",
            seeded["root_url"],
            headers={"Cookie": "clawjournal_token=not-the-real-token"},
        )
        resp = conn.getresponse()
        body = resp.read()

        assert resp.status == 401
        assert body == b""

    def test_hook_only_events_are_reordered_before_turn_assignment(
        self, server, index_setup
    ):
        seeded = _seed_timeline(index_setup)

        from clawjournal.events.view import write_hook_override

        conn = open_index()
        try:
            write_hook_override(
                conn,
                session_key=seeded["root_key"],
                event_key="user_message:hook-early",
                event_type="user_message",
                source="hook",
                confidence="high",
                lossiness="none",
                event_at="2026-04-22T09:59:59Z",
                payload_json='{"message":{"content":"hook only first turn"}}',
                origin="hook:test",
            )
        finally:
            conn.close()

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["root_url"], headers=_api_auth_headers())
        resp = conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 200
        assert body.index("hook only first turn") < body.index("pytest tests/test_auth.py")
        assert "Turn 2" in body

    def test_hook_only_anchor_ids_are_namespaced_by_session(
        self, server, index_setup
    ):
        seeded = _seed_timeline(index_setup)

        from clawjournal.events.view import write_hook_override

        conn = open_index()
        try:
            write_hook_override(
                conn,
                session_key=seeded["root_key"],
                event_key="tool_call:shared-hook",
                event_type="tool_call",
                source="hook",
                confidence="high",
                lossiness="none",
                event_at="2026-04-22T10:01:30Z",
                payload_json='{"tool_name":"Read","path":"root.txt"}',
                origin="hook:test",
            )
            write_hook_override(
                conn,
                session_key=seeded["child_key"],
                event_key="tool_call:shared-hook",
                event_type="tool_call",
                source="hook",
                confidence="high",
                lossiness="none",
                event_at="2026-04-22T10:04:30Z",
                payload_json='{"tool_name":"Read","path":"child.txt"}',
                origin="hook:test",
            )
        finally:
            conn.close()

        conn = HTTPConnection("127.0.0.1", server, timeout=5)
        conn.request("GET", seeded["root_url"], headers=_api_auth_headers())
        resp = conn.getresponse()
        body = resp.read().decode()

        assert resp.status == 200
        assert (
            'id="event-key-claude-demo-proj-parent-root-tool-call-shared-hook"'
            in body
        )
        assert (
            'id="event-key-claude-demo-proj-child-agent-tool-call-shared-hook"'
            in body
        )


class TestRunServerPortFallback:
    def test_fallback_to_free_port_on_oserror(self, index_setup):
        """If the default port is busy, run_server falls back to port 0 and opens the browser."""
        from http.server import ThreadingHTTPServer

        real_server = MagicMock()
        real_server.server_address = ("127.0.0.1", 9999)
        real_server.serve_forever.side_effect = KeyboardInterrupt

        call_count = 0

        def fake_init(addr, handler):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("Address already in use")
            return real_server

        with patch("clawjournal.workbench.daemon.ThreadingHTTPServer", side_effect=fake_init), \
             patch("clawjournal.workbench.daemon.Scanner"), \
             patch("webbrowser.open") as mock_open:
            run_server(port=8384, open_browser=True)

        mock_open.assert_called_once_with("http://localhost:9999/")


def _mock_urlopen_factory(
    upload_response=None,
    upload_error=None,
    upload_assert=None,
    capabilities=None,
    lineage_preflight=None,
):
    """Create a mock urlopen that handles the hosted research API."""
    upload_resp = upload_response or {"receipt_id": "rcpt-test-123", "status": "received"}
    cap_resp = dict(capabilities or {
        "submissions_open": True,
        "preferred_upload_flow": "browser_zip",
        "cli_ingest_supported": False,
        "share_page_url": "https://hosted.example.test/share",
        "submit_page_url": "https://hosted.example.test/share",
        "maximum_bundle_size": 52_428_800,
        "accepted_manifest_schema_versions": ["1.0.0"],
        "supported_institution_email_policy": {"domain_suffixes": [".edu", "rayward.ai"]},
        "contact_email": "contact@example.test",
        "cache_seconds": 0,
    })
    if lineage_preflight is not None:
        cap_resp.setdefault(
            "manual_lineage_preflight_url",
            "/api/manual-lineage-preflight",
        )

    def _resp(payload):
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def mock_urlopen(req, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "/.well-known/clawjournal-share.json" in url:
            return _resp(cap_resp)
        if "/api/consent" in url:
            return _resp({
                "consent_text": "Consent text",
                "retention_text": "Retention text",
                "consent_version": "consent-v1",
                "retention_policy_version": "retention-v1",
                "support_contact": "contact@example.test",
            })
        if "/api/verify-email/confirm" in url:
            return _resp({
                "upload_token": "upload-token-123",
                "upload_token_expires_at": int(time.time()) + 3600,
            })
        if "/api/verify-email" in url:
            return _resp({
                "verification_id": "verify-123",
                "expires_at": "2026-01-01T00:00:00+00:00",
            })
        if "/api/manual-lineage-preflight" in url:
            if lineage_preflight is None:
                raise ValueError("Unexpected lineage preflight request")
            request_payload = json.loads(req.data.decode("utf-8"))
            response_payload = (
                lineage_preflight(request_payload)
                if callable(lineage_preflight)
                else lineage_preflight
            )
            return _resp(response_payload)
        if "/api/submissions" in url:
            if upload_assert is not None:
                upload_assert(req)
            if upload_error:
                raise upload_error
            return _resp(upload_resp)
        raise ValueError(f"Unexpected URL: {url}")

    return mock_urlopen


def _share_config(**overrides):
    """Return a standard mock config for share tests with valid (non-expired) upload token."""
    config = {
        "verified_email": "test@university.edu",
        "verified_email_token": "test-upload-token",
        "verified_email_token_expires_at": int(time.time()) + 3600,
    }
    config.update(overrides)
    return config


def test_unambiguous_epoch_seconds_refuses_what_it_cannot_place():
    from clawjournal.workbench.daemon import (
        _AmbiguousTimestamp,
        _expiry_timestamp,
        _unambiguous_epoch_seconds,
    )

    aware = "2026-07-02T00:00:00+00:00"
    assert _unambiguous_epoch_seconds(aware) == datetime(
        2026, 7, 2, tzinfo=timezone.utc
    ).timestamp()
    assert _unambiguous_epoch_seconds("2026-07-02T00:00:00Z") == (
        _unambiguous_epoch_seconds(aware)
    )
    # Epoch seconds are UTC by definition, so there is nothing to resolve.
    assert _unambiguous_epoch_seconds(1_800_000_000) == 1_800_000_000.0
    assert _unambiguous_epoch_seconds("1800000000") == 1_800_000_000.0
    # Not supplied stays a legitimate answer; the caller decides what to do.
    assert _unambiguous_epoch_seconds(None) is None

    for unplaceable in (
        "2026-07-02T00:00:00",       # no offset — the whole point
        "2026-07-02",                # date only
        "not a timestamp",
        "",
        True,
        {"when": "now"},
    ):
        with pytest.raises(_AmbiguousTimestamp):
            _unambiguous_epoch_seconds(unplaceable)

    # Why a naive string has to be refused rather than guessed at: the same
    # characters denote a different instant in every zone that reads them, and
    # the client reading them is not the service that wrote them.
    naive = "2026-07-02T00:00:00"
    base = datetime.fromisoformat(naive)
    readings = {
        offset: base.replace(tzinfo=timezone(timedelta(hours=offset))).timestamp()
        for offset in (0, 8, -7)
    }
    assert len(set(readings.values())) == 3
    # The hazard is directional. A reader at a positive offset places the
    # instant *earlier* than a UTC writer meant, so the receiver's head looks
    # older than it is — the direction that licenses a rebase. A reader west of
    # UTC places it later, which only blocks.
    assert readings[8] < readings[0] < readings[-7]

    # `_expiry_timestamp` still picks one of those readings (the local one).
    # That is fine for an expiry this machine wrote, and is exactly why the
    # lineage guard cannot use it against a remote clock.
    assert _expiry_timestamp(naive) == base.timestamp()
    with pytest.raises(_AmbiguousTimestamp):
        _unambiguous_epoch_seconds(naive)


def test_manual_lineage_preflight_must_stay_on_hosted_origin(monkeypatch):
    from clawjournal.workbench import daemon

    monkeypatch.setattr(
        daemon,
        "_HOSTED_SHARE_URL",
        "https://hosted.example.test/share",
    )

    with pytest.raises(ValueError, match="configured origin"):
        daemon._manual_lineage_preflight_url({
            "manual_lineage_preflight_url": "https://attacker.example/api/preflight",
        })


def _mock_trufflehog_clean(monkeypatch):
    """Share-upload tests need to simulate real, clean secret scans.

    The suite-wide autouse fixture bypasses both scanners for every
    test, and the upload path (correctly) refuses bypassed shares.
    Unset both bypasses and install mock scans that report zero
    findings — the share gate consults ``scan_file_with_raws`` on both
    wrappers, so those are what get stubbed.
    """
    from clawjournal.redaction import betterleaks, trufflehog

    monkeypatch.delenv(trufflehog.SKIP_ENV_VAR, raising=False)
    monkeypatch.setattr(trufflehog, "is_available", lambda: True)

    def _clean_th_scan(path, *, results="verified,unknown,unverified"):
        return trufflehog.TruffleHogReport(
            scanned_path=str(path),
            scanned_sha256="sha256:0",
        ), []

    monkeypatch.setattr(trufflehog, "scan_file_with_raws", _clean_th_scan)
    monkeypatch.setattr(trufflehog, "_scan_text_for_raw_matches", lambda text: [])

    monkeypatch.delenv(betterleaks.SKIP_ENV_VAR, raising=False)
    monkeypatch.setattr(betterleaks, "is_available", lambda: True)
    monkeypatch.setattr(
        betterleaks,
        "scan_file_with_raws",
        lambda path: (
            betterleaks.BetterleaksReport(
                scanned_path=str(path),
                scanned_sha256="sha256:0",
            ),
            [],
        ),
    )
    monkeypatch.setattr(betterleaks, "_scan_text_for_raw_matches", lambda text: [])


def test_redaction_settings_fingerprint_covers_all_inputs():
    """Every redaction-affecting input changes the fingerprint; ai_pii does not;
    and list order within a field does not — guards against a typo dropping a
    field from the hash or making it order-sensitive."""
    from clawjournal.workbench.daemon import _redaction_settings_fingerprint

    base = {
        "custom_strings": ["a"],
        "extra_usernames": ["u"],
        "excluded_projects": ["/p"],
        "blocked_domains": ["x.com"],
        "allowlist_entries": [{"value": "v"}],
        "enabled_findings_engines": ["betterleaks", "regex_pii", "regex_secrets"],
    }
    base_fp = _redaction_settings_fingerprint(base)

    for key, changed in [
        ("custom_strings", ["a", "b"]),
        ("extra_usernames", ["u", "w"]),
        ("excluded_projects", ["/p", "/q"]),
        ("blocked_domains", ["x.com", "y.com"]),
        ("allowlist_entries", [{"value": "v2"}]),
        ("enabled_findings_engines", ["regex_pii", "regex_secrets"]),
    ]:
        assert _redaction_settings_fingerprint({**base, key: changed}) != base_fp, \
            f"changing {key} must invalidate the fingerprint"

    # ai_pii is intentionally NOT part of the fingerprint (gated separately).
    assert _redaction_settings_fingerprint({**base, "ai_pii_review_enabled": True}) == base_fp

    # Order within a list field does not change the hash.
    assert (
        _redaction_settings_fingerprint({**base, "custom_strings": ["b", "a", "c"]})
        == _redaction_settings_fingerprint({**base, "custom_strings": ["c", "a", "b"]})
    )


class TestSelfHostedRevisionConflicts:
    def _share(self, monkeypatch):
        from clawjournal.workbench.index import create_share

        _mock_trufflehog_clean(monkeypatch)
        conn = open_index()
        set_hold_state(conn, "sess-0", "released", changed_by="user")
        share_id = create_share(conn, ["sess-0"])
        monkeypatch.setattr(
            "clawjournal.workbench.daemon._ensure_self_hosted_upload_credentials",
            lambda: ("test@university.edu", "token"),
        )
        return conn, share_id

    @staticmethod
    def _conflict_response(req, *, matching: bool):
        import re

        body = req.data.decode("utf-8", errors="replace")
        match = re.search(
            r'name="bundle_hash"\r\n\r\n([0-9a-f]{64})\r\n',
            body,
        )
        assert match is not None
        confirmed_hash = match.group(1) if matching else "0" * 64
        payload = json.dumps({
            "error": "already exists",
            "idempotent": True,
            "bundle_hash": confirmed_hash,
            "gcs_uri": "gs://test/existing/sessions.jsonl",
        }).encode()
        raise urllib.error.HTTPError(
            req.full_url,
            409,
            "Conflict",
            hdrs=None,
            fp=BytesIO(payload),
        )

    def test_accepts_only_proven_same_bundle_409(self, index_setup, monkeypatch):
        from clawjournal.workbench.daemon import upload_share_to_self_hosted_ingest

        conn, share_id = self._share(monkeypatch)
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            lambda req, timeout: self._conflict_response(req, matching=True),
        )
        try:
            result = upload_share_to_self_hosted_ingest(conn, share_id)
            row = conn.execute(
                "SELECT status, shared_at FROM shares WHERE share_id = ?",
                (share_id,),
            ).fetchone()
        finally:
            conn.close()

        assert result["ok"] is True
        assert row["status"] == "shared"
        assert row["shared_at"] is not None

    def test_rejects_mismatched_409_without_marking_shared(
        self, index_setup, monkeypatch
    ):
        from clawjournal.workbench.daemon import upload_share_to_self_hosted_ingest

        conn, share_id = self._share(monkeypatch)
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            lambda req, timeout: self._conflict_response(req, matching=False),
        )
        try:
            result = upload_share_to_self_hosted_ingest(conn, share_id)
            row = conn.execute(
                "SELECT status, shared_at FROM shares WHERE share_id = ?",
                (share_id,),
            ).fetchone()
        finally:
            conn.close()

        assert result["status"] == 409
        assert tuple(row) == ("exported", None)

    @pytest.mark.parametrize("mutation", ["hold", "revision", "source"])
    def test_final_egress_gate_rechecks_mutable_gates(
        self, index_setup, monkeypatch, mutation
    ):
        from clawjournal.workbench import daemon

        conn, share_id = self._share(monkeypatch)
        original_build = daemon._build_multipart_body

        def build_then_mutate(*args, **kwargs):
            result = original_build(*args, **kwargs)
            if mutation == "hold":
                set_hold_state(
                    conn,
                    "sess-0",
                    "pending_review",
                    changed_by="test",
                    reason="inject hold immediately before egress",
                )
            elif mutation == "revision":
                conn.execute(
                    "UPDATE sessions SET content_revision = ? WHERE session_id = ?",
                    ("changed-after-review", "sess-0"),
                )
                conn.commit()
            else:
                conn.execute(
                    "UPDATE sessions SET source = ? WHERE session_id = ?",
                    ("codex", "sess-0"),
                )
                conn.commit()
            return result

        monkeypatch.setattr(daemon, "_build_multipart_body", build_then_mutate)
        egress_calls = 0

        def unexpected_egress(*args, **kwargs):
            nonlocal egress_calls
            egress_calls += 1
            raise AssertionError("self-hosted upload egress must be blocked")

        monkeypatch.setattr(daemon.urllib.request, "urlopen", unexpected_egress)
        try:
            result = daemon.upload_share_to_self_hosted_ingest(
                conn, share_id, source_filter="claude"
            )
        finally:
            conn.close()

        assert result["status"] == 409
        assert egress_calls == 0
        if mutation == "hold":
            assert result["blockers"] == [
                {
                    "session_id": "sess-0",
                    "hold_state": "pending_review",
                    "embargo_until": None,
                }
            ]
        elif mutation == "revision":
            assert result["block_reason"] == "revision_conflict"
            assert result["blocked_sessions"][0]["session_id"] == "sess-0"
        else:
            assert result["blockers"][0]["source"] == "codex"
            assert result["blockers"][0]["allowed_sources"] == "claude"


def test_upload_pii_redaction_runs_sessions_in_parallel(tmp_path, monkeypatch):
    sessions_file = tmp_path / "sessions.jsonl"
    sessions = [
        {
            "session_id": f"s{i}",
            "messages": [{"role": "user", "content": f"Alice{i} should be hidden"}],
        }
        for i in range(4)
    ]
    sessions_file.write_text(
        "\n".join(json.dumps(session) for session in sessions) + "\n",
        encoding="utf-8",
    )

    lock = Lock()
    active = 0
    max_active = 0

    def fake_review(
        session,
        *,
        ignore_llm_errors=True,
        return_coverage=False,
        timeout_seconds=180,
        **_kw,
    ):
        nonlocal active, max_active
        assert ignore_llm_errors is True
        assert return_coverage is True
        assert timeout_seconds == 23
        assert _kw.get("backend") == "codex"
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        sid = session["session_id"]
        suffix = sid.removeprefix("s")
        return ([{
            "session_id": sid,
            "message_index": 0,
            "field": "content",
            "entity_text": f"Alice{suffix}",
            "entity_type": "person_name",
            "confidence": 0.95,
            "reason": "test name",
            "replacement": "[REDACTED_NAME]",
            "source": "test",
        }], "full")

    monkeypatch.setenv("CLAWJOURNAL_UPLOAD_PII_WORKERS", "4")
    monkeypatch.setenv("CLAWJOURNAL_UPLOAD_PII_TIMEOUT_SECONDS", "23")
    monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)

    summary = _apply_upload_pii_redactions(
        sessions_file,
        ai_pii=True,
        backend="codex",
    )

    assert summary["workers"] == 4
    assert summary["agent_timeout_seconds"] == 23
    assert summary["ai_enabled"] is True
    assert summary["backend"] == "codex"
    assert summary["finding_count"] == 4
    assert summary["replacement_count"] == 4
    assert summary["coverage"] == {"full": 4, "rules_only": 0}
    assert max_active > 1

    redacted = [
        json.loads(line)
        for line in sessions_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [session["session_id"] for session in redacted] == ["s0", "s1", "s2", "s3"]
    assert all(
        session["messages"][0]["content"] == "[REDACTED_NAME] should be hidden"
        for session in redacted
    )


def test_upload_pii_redaction_defaults_to_rules_only(tmp_path, monkeypatch):
    sessions_file = tmp_path / "sessions.jsonl"
    sessions_file.write_text(
        json.dumps({
            "session_id": "rules-only",
            "messages": [{"role": "user", "content": "Email alice@example.com"}],
        }) + "\n",
        encoding="utf-8",
    )

    def fail_hybrid(*_args, **_kwargs):
        raise AssertionError("AI PII review should be opt-in")

    monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fail_hybrid)

    summary = _apply_upload_pii_redactions(sessions_file)

    assert summary["ai_enabled"] is False
    assert summary["workers"] == 0
    assert summary["agent_timeout_seconds"] == 0
    assert summary["finding_count"] == 1
    assert summary["replacement_count"] == 1
    assert summary["coverage"] == {"full": 0, "rules_only": 1}
    assert "alice@example.com" not in sessions_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("ai_pii", [False, True])
def test_upload_pii_summary_reports_backend_for_zero_row_export(tmp_path, ai_pii):
    # An all-excluded share writes an empty sessions.jsonl. Callers read
    # pii_summary["backend"] unconditionally, so the empty-sessions early
    # return must include the key or finalize raises KeyError('backend').
    sessions_file = tmp_path / "sessions.jsonl"
    sessions_file.write_text("", encoding="utf-8")

    summary = _apply_upload_pii_redactions(
        sessions_file, ai_pii=ai_pii, backend="codex"
    )

    assert summary["session_count"] == 0
    assert "backend" in summary
    assert summary["backend"] is None


@pytest.mark.parametrize("raised", ["control_changed", "wrapped_gate_error"])
def test_finalize_reraises_control_gate_instead_of_swallowing(
    tmp_path, monkeypatch, raised
):
    # A before_ai_call control gate firing during AI-PII review must propagate
    # as ControlChanged (so the runner records a clean control stop), not be
    # collapsed into a generic retryable packaging failure by the blanket except.
    #
    # The realistic shape is a *bare* ControlChanged: review_session_pii_hybrid
    # unwraps _AgentCallGateError to its .cause before it can reach finalize, so
    # _apply_upload_pii_redactions raises ControlChanged, never the wrapper.
    # (The wrapped case is exercised too, as defense in depth.)
    from clawjournal.workbench import daemon as daemon_module
    from clawjournal.redaction.pii import _AgentCallGateError
    from clawjournal.auto_upload import ControlChanged

    # This test does not take `index_setup`, so without these it opens the
    # developer's real ~/.clawjournal/index.db — writing to live data and
    # contending with a running `clawjournal serve` for the write lock.
    monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
    monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
    monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path / "config")

    export_dir = tmp_path / "share"
    export_dir.mkdir()
    (export_dir / "sessions.jsonl").write_text('{"session_id":"s1"}\n', encoding="utf-8")

    control = ControlChanged("paused mid-review")

    def gate_fires(*_args, **_kwargs):
        if raised == "control_changed":
            raise control
        raise _AgentCallGateError(control)

    monkeypatch.setattr(daemon_module, "_apply_upload_pii_redactions", gate_fires)

    with pytest.raises(ControlChanged):
        daemon_module.finalize_share_export_for_upload(
            export_dir,
            {"redaction_summary": {}},
            conn=open_index(),
            ai_pii=True,
            ai_backend="codex",
            before_ai_call=lambda: None,
        )


def test_finalized_ai_manifest_requires_complete_nested_coverage():
    from clawjournal.workbench.daemon import _manifest_is_finalized_for_upload

    base = {
        "redaction_summary": {
            "pii_review": {
                "session_count": 2,
                "ai_enabled": True,
                "backend": "codex",
                "coverage": {"full": 2, "rules_only": 0},
            },
            "trufflehog_post_pii": {
                "findings": 0,
                "bypassed": False,
                "binary_missing": False,
                "scan_error": None,
            },
        }
    }

    assert _manifest_is_finalized_for_upload(
        base,
        ai_pii=True,
        ai_backend="codex",
    )
    partial = json.loads(json.dumps(base))
    partial["redaction_summary"]["pii_review"]["coverage"] = {
        "full": 1,
        "rules_only": 1,
    }
    assert not _manifest_is_finalized_for_upload(
        partial,
        ai_pii=True,
        ai_backend="codex",
    )
    legacy = json.loads(json.dumps(base))
    del legacy["redaction_summary"]["pii_review"]["coverage"]
    assert not _manifest_is_finalized_for_upload(legacy, ai_pii=True)


def test_finalize_blocks_rules_only_fallback_when_ai_configured(
    tmp_path,
    monkeypatch,
    index_setup,
):
    from clawjournal.workbench import daemon

    (tmp_path / "sessions.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        daemon,
        "_apply_upload_pii_redactions",
        lambda *_args, **_kwargs: {
            "session_count": 1,
            "finding_count": 0,
            "replacement_count": 0,
            "coverage": {"full": 0, "rules_only": 1},
            "workers": 1,
            "agent_timeout_seconds": 180,
            "ai_enabled": True,
            "backend": "codex",
        },
    )

    error, manifest = daemon.finalize_share_export_for_upload(
        tmp_path,
        {},
        conn=open_index(),
        ai_pii=True,
        ai_backend="codex",
    )

    assert error is not None
    assert error["block_reason"] == "ai-pii-incomplete"
    assert manifest["redaction_summary"]["pii_review"]["coverage"] == {
        "full": 0,
        "rules_only": 1,
    }
    persisted = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert persisted["redaction_summary"]["pii_review"]["backend"] == "codex"


class TestVerifyEmailAPI:
    def test_request_email_verification_stores_pending_id(self, monkeypatch):
        from clawjournal.workbench.daemon import request_email_verification

        saved = {}
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda config: saved.update(config))

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            result = request_email_verification("Test@University.edu")

        assert result["verification_id"] == "verify-123"
        assert saved["pending_verification_id"] == "verify-123"
        assert saved["pending_verification_email"] == "test@university.edu"

    def test_switching_identities_clears_the_enrollment_grant(self, monkeypatch):
        """A grant issued to one verified email must not survive a new identity.

        Re-verifying the same email keeps it: nothing about the grant's
        authority changed, and destroying it would force the second email
        verification the grant exists to avoid.
        """
        from clawjournal.workbench.daemon import request_email_verification

        grant_state = {
            "recurring_enrollment_grant": "cj_enroll_one-shot",
            "recurring_enrollment_grant_expires_at": "2099-01-01T00:00:00+00:00",
            "recurring_enrollment_grant_receipt_id": "rcpt-1",
            "recurring_enrollment_grant_issuer": "https://hosted.example.test",
        }
        snapshots: list[dict] = []
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"verified_email": "old@university.edu", **grant_state},
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.save_config",
            lambda config: snapshots.append(dict(config)) or True,
        )

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            request_email_verification("old@university.edu")
            request_email_verification("new@university.edu")

        same_identity, new_identity = snapshots
        for key in grant_state:
            assert same_identity[key] == grant_state[key]
            assert key not in new_identity
        assert "verified_email_token" not in new_identity

    def test_confirm_email_verification_persists_upload_token_and_expiry(self, monkeypatch):
        from clawjournal.workbench.daemon import confirm_email_verification

        saved = {}

        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {
            "pending_verification_id": "verify-123",
            "pending_verification_email": "test@university.edu",
        })
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda config: saved.update(config))

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            result = confirm_email_verification("Test@University.edu", "123456")

        assert result["upload_token"] == "upload-token-123"
        assert saved["verified_email"] == "test@university.edu"
        assert saved["verified_email_token"] == "upload-token-123"
        assert "pending_verification_id" not in saved

    def test_verify_endpoints_do_not_return_upload_token(self, server, monkeypatch):
        state = {}

        def load_state():
            return dict(state)

        def save_state(updated):
            state.clear()
            state.update(updated)

        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", load_state)
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", save_state)

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            status, data = _post(server, "/api/share/verify-email", {"email": "Test@University.edu"})
            assert status == 200
            assert data["ok"] is True
            assert data["email"] == "test@university.edu"
            assert "upload_token" not in data
            assert state["pending_verification_id"] == "verify-123"

            status, data = _post(server, "/api/share/verify-confirm", {"code": "123456"})

        assert status == 200
        assert data["verified"] is True
        assert data["verified_email"] == "test@university.edu"
        assert "upload_token" not in json.dumps(data)
        assert state["verified_email_token"] == "upload-token-123"
        assert "pending_verification_id" not in state

    def test_verify_email_network_failure_returns_502(self, server, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            status, data = _post(server, "/api/share/verify-email", {"email": "test@university.edu"})

        assert status == 502
        assert "connection refused" in data["error"]

    def test_verify_email_preserves_hosted_rate_limit_status(self, server, monkeypatch):
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        error_resp = BytesIO(json.dumps({"error": "Too many verification attempts"}).encode())
        http_error = urllib.error.HTTPError(
            url="https://hosted.example.test/api/verify-email",
            code=429,
            msg="Too Many Requests",
            hdrs={},
            fp=error_resp,  # type: ignore[arg-type]
        )

        def fail_verify(req, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/.well-known/clawjournal-share.json" in url:
                return _mock_urlopen_factory()(req, **kwargs)
            raise http_error

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=fail_verify):
            status, data = _post(server, "/api/share/verify-email", {"email": "test@university.edu"})

        assert status == 429
        assert data["error"] == "Too many verification attempts"

    @pytest.mark.parametrize(
        "email",
        [
            "test@university.edu",
            "researcher@institute.res.in",
            "student@college.ac.in",
            # A domain no client-side list contains: only the host knows it.
            "member@newly-eligible.example.org",
        ],
    )
    def test_request_verification_defers_to_host_when_capabilities_unavailable(self, monkeypatch, email):
        """A momentarily unreachable capabilities doc must not block requesting a
        code, and must not reject an address with a client-side copy of the
        host's allowlist: such a copy drifted from the host and turned away
        eligible users. The address goes to the host, which decides."""
        from clawjournal.workbench.daemon import request_email_verification

        saved = {}
        posted = []
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda config: saved.update(config))

        def mock_urlopen(req, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/.well-known/clawjournal-share.json" in url:
                raise urllib.error.URLError("capabilities down")
            if "/api/verify-email" in url:
                posted.append(json.loads(req.data.decode())["email"])
                resp = MagicMock()
                resp.read.return_value = json.dumps({
                    "verification_id": "verify-123",
                    "expires_at": "2026-01-01T00:00:00+00:00",
                }).encode()
                resp.__enter__ = lambda s: s
                resp.__exit__ = MagicMock(return_value=False)
                return resp
            raise ValueError(f"Unexpected URL: {url}")

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=mock_urlopen):
            result = request_email_verification(email)

        assert posted == [email]
        assert result["verification_id"] == "verify-123"
        assert saved["pending_verification_id"] == "verify-123"

    @pytest.mark.parametrize(
        "email",
        ["@university.edu", "student@", "two@@university.edu", "first last@university.edu", "no-at-sign"],
    )
    def test_request_verification_rejects_malformed_email_when_capabilities_down(self, monkeypatch, email):
        """Deferring eligibility to the host must not skip the syntax checks."""
        from clawjournal.workbench.daemon import request_email_verification

        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})

        def mock_urlopen(req, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/.well-known/clawjournal-share.json" in url:
                raise urllib.error.URLError("capabilities down")
            raise AssertionError("verify-email POST should not be reached for a malformed address")

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=mock_urlopen):
            with pytest.raises(ValueError, match="valid academic email"):
                request_email_verification(email)

    def test_host_domain_rejection_surfaces_cleanly_when_capabilities_down(self, server, monkeypatch):
        """With no published policy to check locally, an ineligible address is
        turned away by the host's 400, which must reach the caller as a clean
        400 with the host's message and leave no pending verification behind."""
        saved = {}
        posted = []
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda config: saved.update(config))

        def mock_urlopen(req, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/.well-known/clawjournal-share.json" in url:
                raise urllib.error.URLError("capabilities down")
            if "/api/verify-email" in url:
                posted.append(json.loads(req.data.decode())["email"])
                raise urllib.error.HTTPError(
                    url=url,
                    code=400,
                    msg="Bad Request",
                    hdrs={},
                    fp=BytesIO(json.dumps({"error": "This email domain is not eligible."}).encode()),  # type: ignore[arg-type]
                )
            raise ValueError(f"Unexpected URL: {url}")

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=mock_urlopen):
            status, data = _post(server, "/api/share/verify-email", {"email": "someone@gmail.com"})

        assert posted == ["someone@gmail.com"]
        assert status == 400
        assert data == {"error": "This email domain is not eligible."}
        assert "pending_verification_id" not in saved

    @pytest.mark.parametrize(
        ("capabilities", "email", "allowed"),
        [
            # No capabilities, or a document without a policy: defer to the host.
            (None, "someone@gmail.com", True),
            ({"submissions_open": True}, "someone@gmail.com", True),
            ({"supported_institution_email_policy": {"explicit_collaborators_supported": False}}, "someone@gmail.com", True),
            # A published policy is the host's own list, so it still applies locally.
            ({"supported_institution_email_policy": {"domain_suffixes": [".edu"]}}, "someone@gmail.com", False),
            ({"supported_institution_email_policy": {"domain_suffixes": [".edu"]}}, "student@university.edu", True),
            ({"supported_institution_email_policy": {"domain_suffixes": ["res.in"]}}, "person@res.in.example.com", False),
        ],
    )
    def test_email_domain_allowed_applies_only_the_published_policy(self, capabilities, email, allowed):
        from clawjournal.workbench.daemon import _email_domain_allowed

        assert _email_domain_allowed(email, capabilities) is allowed

    def test_request_verification_defers_explicit_collaborator_check_to_host(self, monkeypatch):
        from clawjournal.workbench.daemon import request_email_verification

        saved = {}
        capabilities = {
            "supported_institution_email_policy": {
                "domain_suffixes": [".edu", "rayward.ai"],
                "explicit_collaborators_supported": True,
            },
        }
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda config: saved.update(config))

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(capabilities=capabilities),
        ):
            result = request_email_verification("Collaborator@Gmail.com")

        assert result["verification_id"] == "verify-123"
        assert saved["pending_verification_email"] == "collaborator@gmail.com"

    @pytest.mark.parametrize("email", ["@gmail.com", "collaborator@", "two@@gmail.com", "first last@gmail.com"])
    def test_explicit_collaborator_policy_still_rejects_malformed_email(self, email):
        from clawjournal.workbench.daemon import _email_domain_allowed

        capabilities = {
            "supported_institution_email_policy": {
                "domain_suffixes": [".edu"],
                "explicit_collaborators_supported": True,
            },
        }

        assert _email_domain_allowed(email, capabilities) is False

    def test_request_verification_clears_stale_token_on_email_switch(self, monkeypatch):
        """Requesting a code for a different email must drop the previously
        verified email's upload token, so a later submit cannot upload under
        the old identity while the UI shows the new email."""
        from clawjournal.workbench.daemon import request_email_verification

        state = {
            "verified_email": "old@university.edu",
            "verified_email_token": "old-token",
            "verified_email_token_expires_at": int(time.time()) + 3600,
        }
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: dict(state))

        def save_state(updated):
            state.clear()
            state.update(updated)

        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", save_state)

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            request_email_verification("new@university.edu")

        assert "verified_email" not in state
        assert "verified_email_token" not in state
        assert "verified_email_token_expires_at" not in state
        assert state["pending_verification_email"] == "new@university.edu"

    def test_request_verification_keeps_token_when_same_email(self, monkeypatch):
        """Re-verifying the SAME email keeps the existing token until the new
        one is confirmed (a token refresh, not an identity switch)."""
        from clawjournal.workbench.daemon import request_email_verification

        state = {
            "verified_email": "same@university.edu",
            "verified_email_token": "keep-token",
            "verified_email_token_expires_at": int(time.time()) + 3600,
        }
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: dict(state))

        def save_state(updated):
            state.clear()
            state.update(updated)

        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", save_state)

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            request_email_verification("Same@University.edu")

        assert state["verified_email_token"] == "keep-token"
        assert state["pending_verification_email"] == "same@university.edu"


class TestShareAPI:
    """Tests for the hosted research submission flow."""

    @pytest.fixture(autouse=True)
    def _trufflehog_clean_for_uploads(self, monkeypatch, index_setup):
        """The upload path refuses bypassed TruffleHog scans by design.
        All share-API tests want the clean-upload scenario, so install
        a no-op mock here rather than repeating it in every test."""
        _mock_trufflehog_clean(monkeypatch)
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "https://hosted.example.test/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)

    def test_original_preview_respects_index_health_gate(self, server, monkeypatch):
        from clawjournal.workbench import daemon
        def reject(handler):
            daemon._json_response(handler, {"error": "Index needs rebuilding"}, 503)
            return True
        monkeypatch.setattr(daemon.WorkbenchHandler, "_reject_unhealthy_index", reject)
        status, result = _post(server, "/api/shares/unavailable/originals", {})
        assert status == 503 and result["error"] == "Index needs rebuilding"

    def test_original_choice_attaches_exact_preview_to_main_upload(self, server, monkeypatch):
        from email.parser import BytesParser
        from email.policy import default
        from clawjournal.workbench.upload_originals import TERMS_VERSION, SCHEMA, digest
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config",
                            lambda: _share_config(projects_confirmed=True))
        share_id = self._create_and_export_share(server)
        status, preview = _post(server, f"/api/shares/{share_id}/originals", {})
        assert status == 200, preview
        assert preview["document"]["sessions"][0]["messages"][0]["content"].startswith("Task")
        scans = []
        monkeypatch.setattr("clawjournal.redaction.conversation_pairs._scan_original", scans.append)
        sent = []
        def check_request(req):
            message = BytesParser(policy=default).parsebytes(
                ("Content-Type: " + req.get_header("Content-type") + "\r\n\r\n").encode() + req.data)
            parts = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                     for part in message.iter_parts()}
            assert parts["include_original"] == b"true"
            assert parts["original_consent_version"].decode() == TERMS_VERSION
            original = json.loads(parts["originals"])
            assert digest(original) == preview["preview_digest"]
            import zipfile
            with zipfile.ZipFile(BytesIO(parts["bundle"])) as archive:
                name = next(name for name in archive.namelist() if name.endswith("sessions.jsonl"))
                redacted = [json.loads(line) for line in archive.read(name).splitlines()]
            assert {x["session_id"] for x in original["sessions"]} == {x["session_id"] for x in redacted}
            sent.append(parts)
        mock_open = _mock_urlopen_factory(
            capabilities={"submissions_open": True, "original_conversations": {"schema": SCHEMA, "consent_version": TERMS_VERSION}},
            upload_response={"receipt_id": "paired-receipt", "status": "received", "originals_status": "available"},
            upload_assert=check_request)
        monkeypatch.setattr("clawjournal.workbench.daemon.urllib.request.urlopen", mock_open)
        monkeypatch.setattr("clawjournal.workbench.daemon.urllib.request.build_opener", lambda *args: SimpleNamespace(open=mock_open))
        body = {**self._consent_body(), "include_original": True, "original_consent_version": TERMS_VERSION,
                "original_preview_digest": preview["preview_digest"]}
        status, result = _post(server, f"/api/shares/{share_id}/upload", body)
        assert status == 200, result
        assert result["originals_status"] == "available" and len(sent) == 1 and len(scans) == 2

    def _create_and_export_share(self, port):
        """Helper: create a share and export it, return share_id.

        Releases the underlying sessions (`hold_state='released'`) so
        the centralized upload gate in `submit_share_to_hosted` lets the share
        through. Hosted upload requires released sessions since the
        security refactor.
        """
        from clawjournal.workbench.index import open_index, set_hold_state
        conn = open_index()
        try:
            for sid in ("sess-0", "sess-1"):
                set_hold_state(conn, sid, "released", changed_by="user", reason="test")
        finally:
            conn.close()

        status, data = _post(port, "/api/shares", {
            "session_ids": ["sess-0", "sess-1"],
            "note": "Share test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, data = _post(port, f"/api/shares/{share_id}/export")
        assert status == 200
        assert data["ok"] is True
        return share_id

    def _consent_body(self):
        return {
            "accept_terms": True,
            "ownership_certification": True,
            "consent_version": "consent-v1",
            "retention_policy_version": "retention-v1",
        }

    def test_upload_refuses_when_scanners_bypassed(self, server, monkeypatch):
        """CLAWJOURNAL_SKIP_TRUFFLEHOG / CLAWJOURNAL_SKIP_BETTERLEAKS
        are dev/CI escape hatches for local bundle-export. Uploading an
        unscanned share to a remote endpoint must fail closed —
        otherwise the escape hatch is a one-flag
        ``--ship-secrets-anyway``. A single bypassed engine is enough:
        a partially scanned share is not a scanned share."""
        from clawjournal.redaction import trufflehog

        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        # Unwind the class-level clean mock: simulate an actual bypass
        # of one engine (the gate treats any bypass as a whole-gate
        # bypass).
        monkeypatch.setenv(trufflehog.SKIP_ENV_VAR, "1")

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 422, data
        assert data.get("block_reason") == "secret-scan-bypassed"
        assert "CLAWJOURNAL_SKIP_TRUFFLEHOG" in data.get("error", "")

    def test_share_success(self, server, monkeypatch):
        """Full success path: create, export, share via HTTP."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 200
        assert data["ok"] is True
        assert "gcs_uri" not in data
        assert data["receipt_id"] == "rcpt-test-123"
        assert "shared_at" in data
        assert data["bundle_hash"]
        assert "redaction_summary" in data
        assert isinstance(data["redaction_summary"]["total_redactions"], int)
        assert isinstance(data["redaction_summary"]["by_type"], dict)
        conn = open_index()
        row = conn.execute(
            "SELECT hosted_receipt_id, gcs_uri FROM shares WHERE share_id = ?",
            (share_id,),
        ).fetchone()
        conn.close()
        assert row["hosted_receipt_id"] == "rcpt-test-123"
        assert row["gcs_uri"] is None

        status, detail = _get(server, f"/api/shares/{share_id}")
        assert status == 200
        assert detail["hosted_receipt_id"] == "rcpt-test-123"
        assert detail["zip_size_bytes"] > 0
        assert "gcs_uri" not in detail

        status, share_list = _get(server, "/api/shares")
        assert status == 200
        listed = next(share for share in share_list if share["share_id"] == share_id)
        assert listed["hosted_receipt_id"] == "rcpt-test-123"
        assert "gcs_uri" not in listed

    @pytest.mark.parametrize("mutation", ["hold", "revision", "source"])
    def test_hosted_final_egress_gate_rechecks_mutable_gates(
        self, monkeypatch, mutation
    ):
        from clawjournal.workbench import daemon
        from clawjournal.workbench.index import create_share

        conn = open_index()
        set_hold_state(conn, "sess-0", "released", changed_by="user")
        share_id = create_share(conn, ["sess-0"])
        monkeypatch.setattr(daemon, "load_config", lambda: _share_config())

        original_build = daemon._build_multipart_body

        def build_then_mutate(*args, **kwargs):
            result = original_build(*args, **kwargs)
            if mutation == "hold":
                set_hold_state(
                    conn,
                    "sess-0",
                    "pending_review",
                    changed_by="test",
                    reason="inject hold immediately before egress",
                )
            elif mutation == "revision":
                conn.execute(
                    "UPDATE sessions SET content_revision = ? WHERE session_id = ?",
                    ("changed-after-review", "sess-0"),
                )
                conn.commit()
            else:
                conn.execute(
                    "UPDATE sessions SET source = ? WHERE session_id = ?",
                    ("codex", "sess-0"),
                )
                conn.commit()
            return result

        monkeypatch.setattr(daemon, "_build_multipart_body", build_then_mutate)
        base_urlopen = _mock_urlopen_factory()
        submission_calls = 0

        def urlopen(req, **kwargs):
            nonlocal submission_calls
            if "/api/submissions" in req.full_url:
                submission_calls += 1
            return base_urlopen(req, **kwargs)

        monkeypatch.setattr(daemon.urllib.request, "urlopen", urlopen)
        try:
            result = daemon.submit_share_to_hosted(
                conn,
                share_id,
                accept_terms=True,
                ownership_certification=True,
                consent_version="consent-v1",
                retention_policy_version="retention-v1",
                settings={
                    "custom_strings": [],
                    "extra_usernames": [],
                    "excluded_projects": [],
                    "blocked_domains": [],
                    "allowlist_entries": [],
                    "source_filter": "claude",
                },
            )
        finally:
            conn.close()

        assert result["status"] == 409
        assert submission_calls == 0
        if mutation == "hold":
            assert result["blockers"][0]["hold_state"] == "pending_review"
        elif mutation == "revision":
            assert result["block_reason"] == "revision_conflict"
            assert result["blocked_sessions"][0]["session_id"] == "sess-0"
        else:
            assert result["blockers"][0]["source"] == "codex"
            assert result["blockers"][0]["allowed_sources"] == "claude"

    def test_share_success_clears_cached_upload_token(self, server, monkeypatch):
        """Successful upload should clear the cached single-use token."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        config = _share_config()
        saved = {}

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: config)
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda updated: saved.update(updated))

        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 200
        assert data["ok"] is True
        assert "verified_email_token" not in saved
        assert "verified_email_token_expires_at" not in saved

    def test_share_success_caches_recurring_enrollment_grant(self, server, monkeypatch):
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        config = _share_config()
        snapshots: list[dict] = []
        expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=30)
        ).isoformat()
        upload_response = {
            "receipt_id": "rcpt-test-123",
            "status": "received",
            "recurring_enrollment_grant": "cj_enroll_one-shot",
            "recurring_enrollment_grant_expires_at": expires_at,
            "recurring_enrollment_grant_receipt_id": "rcpt-test-123",
        }
        capabilities = {
            "recurring_upload_api_version": 2,
            "recurring_cadence_days": 1,
            "recurring_enrollment_open": True,
            "manual_share_enrollment_grant_version": 1,
        }

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config", lambda: config
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.save_config",
            lambda updated: snapshots.append(dict(updated)) or True,
        )

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                upload_response=upload_response,
                capabilities=capabilities,
            ),
        ):
            status, data = _post(
                server, f"/api/shares/{share_id}/upload", self._consent_body()
            )

        assert status == 200
        assert data["ok"] is True
        assert snapshots
        persisted = snapshots[-1]
        assert persisted["recurring_enrollment_grant"] == "cj_enroll_one-shot"
        assert persisted["recurring_enrollment_grant_receipt_id"] == "rcpt-test-123"
        assert persisted["recurring_enrollment_grant_issuer"] == (
            "https://hosted.example.test"
        )
        assert "verified_email_token" not in persisted
        assert "verified_email_token_expires_at" not in persisted

    def test_cached_grant_issuer_is_stored_normalized(self, server, monkeypatch):
        """The issuer must be written in the form the enrollment path compares.

        ``_hosted_api_base`` echoes the operator's CLAWJOURNAL_SHARE_URL casing,
        while capability validation lowercases the host. Storing the raw spelling
        would leave a valid grant permanently unusable on a mixed-case install.
        """
        WorkbenchHandler._last_share_time = 0.0
        monkeypatch.setattr(
            "clawjournal.workbench.daemon._HOSTED_SHARE_URL",
            "https://Hosted.Example.TEST/share",
        )
        share_id = self._create_and_export_share(server)
        config = _share_config()
        snapshots: list[dict] = []
        expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=30)
        ).isoformat()
        upload_response = {
            "receipt_id": "rcpt-test-456",
            "status": "received",
            "recurring_enrollment_grant": "cj_enroll_one-shot",
            "recurring_enrollment_grant_expires_at": expires_at,
            "recurring_enrollment_grant_receipt_id": "rcpt-test-456",
        }

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config", lambda: config
        )
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.save_config",
            lambda updated: snapshots.append(dict(updated)) or True,
        )

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                upload_response=upload_response,
                capabilities={
                    "recurring_upload_api_version": 2,
                    "recurring_cadence_days": 1,
                    "recurring_enrollment_open": True,
                    "manual_share_enrollment_grant_version": 1,
                },
            ),
        ):
            status, _ = _post(
                server, f"/api/shares/{share_id}/upload", self._consent_body()
            )

        assert status == 200
        assert snapshots[-1]["recurring_enrollment_grant_issuer"] == (
            "https://hosted.example.test"
        )

    def test_share_rate_limiting(self, server, monkeypatch):
        """Two shares within cooldown → second gets 429."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 200

        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 429
        assert "Rate limited" in data["error"]

    def test_share_upload_timeout_is_ambiguous_and_preserves_state(self, server, monkeypatch):
        """A timeout after the bundle bytes were sent is ambiguous: the server
        may have accepted it. Don't clear the token or mark the share shared,
        and warn against a duplicate-causing blind retry."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        saved = {}
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda updated: saved.update(updated))

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_error=TimeoutError("timed out")),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 504, data
        assert data.get("ambiguous") is True
        assert "duplicate" in data["error"].lower()
        # Token not cleared (single-use; the submission may actually have landed).
        assert saved == {}
        conn = open_index()
        row = conn.execute(
            "SELECT status, hosted_receipt_id FROM shares WHERE share_id = ?",
            (share_id,),
        ).fetchone()
        conn.close()
        assert row["status"] != "shared"
        assert row["hosted_receipt_id"] is None

    def test_share_upload_connection_refused_is_safe_retry(self, server, monkeypatch):
        """A pre-send connection failure never reached the server, so it stays a
        plain 502 'try again' without the ambiguous-duplicate warning."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_error=urllib.error.URLError("connection refused")),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 502, data
        assert not data.get("ambiguous")
        assert "try again" in data["error"].lower()

    def test_share_upload_urlerror_wrapping_timeout_is_ambiguous(self, server, monkeypatch):
        """A URLError whose reason is a timeout (a timeout raised while writing
        the request body) is treated like a bare TimeoutError: ambiguous 504,
        not a safe-retry 502 — exercises the wrapped-timeout branch."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_error=urllib.error.URLError(TimeoutError("timed out"))),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 504, data
        assert data.get("ambiguous") is True
        assert "duplicate" in data["error"].lower()

    def test_failed_submit_still_starts_cooldown(self, server, monkeypatch):
        """A failed submit marks in-flight, so an immediate retry is rate-limited
        — previously the cooldown only advanced on success, leaving a retry-loop
        / concurrent-submit window open."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_error=TimeoutError("timed out")),
        ):
            status, _ = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 504

        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 429
        assert "Rate limited" in data["error"]

    def test_missing_consent_does_not_consume_cooldown(self, server, monkeypatch):
        """A malformed upload (missing consent fields) is rejected 400 BEFORE the
        rate-limit gate, so it must not start the cooldown — a corrected submit
        immediately afterwards proceeds rather than getting a 429."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        status, data = _post(server, f"/api/shares/{share_id}/upload", {})
        assert status == 400
        assert "missing" in data

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 200, data
        assert data["ok"] is True

    def _verify_email_mock_with_dev_code(self, dev_code):
        """A urlopen mock that returns ``dev_code`` from /api/verify-email."""
        base = _mock_urlopen_factory()

        def mock_urlopen(req, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/api/verify-email" in url and "/confirm" not in url:
                resp = MagicMock()
                resp.read.return_value = json.dumps({
                    "verification_id": "verify-123",
                    "expires_at": "2026-01-01T00:00:00+00:00",
                    "dev_code": dev_code,
                }).encode()
                resp.__enter__ = lambda s: s
                resp.__exit__ = MagicMock(return_value=False)
                return resp
            return base(req, **kwargs)

        return mock_urlopen

    def test_verify_email_suppresses_dev_code_on_prod_url(self, server, monkeypatch):
        """dev_code must never reach the browser against a production hosted URL,
        even if the server returns it."""
        # The class autouse fixture points _HOSTED_SHARE_URL at a prod-like https URL.
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda updated: None)

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=self._verify_email_mock_with_dev_code("000000"),
        ):
            status, data = _post(server, "/api/share/verify-email", {"email": "test@university.edu"})

        assert status == 200
        assert "dev_code" not in data

    def test_verify_email_surfaces_dev_code_on_local_url(self, server, monkeypatch):
        """On a localhost (dev) hosted URL, dev_code is surfaced for convenience."""
        monkeypatch.setattr("clawjournal.workbench.daemon._HOSTED_SHARE_URL", "http://localhost:8799/share")
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda updated: None)

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=self._verify_email_mock_with_dev_code("424242"),
        ):
            status, data = _post(server, "/api/share/verify-email", {"email": "test@university.edu"})

        assert status == 200
        assert data.get("dev_code") == "424242"

    def test_quick_share_blocks_held_session(self, server, monkeypatch):
        """quick-share leads straight to submit, so it must fail fast (409) when
        a selected session is on hold instead of packaging an unsubmittable
        bundle."""
        from clawjournal.workbench.index import open_index, set_hold_state, upsert_sessions

        WorkbenchHandler._last_share_time = 0.0
        conn = open_index()
        try:
            upsert_sessions(conn, [{
                "session_id": "qs-held",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [{"role": "user", "content": "held content", "tool_uses": []}],
                "stats": {
                    "user_messages": 1, "assistant_messages": 0,
                    "tool_uses": 0, "input_tokens": 100, "output_tokens": 0,
                },
            }])
            set_hold_state(conn, "qs-held", "pending_review", changed_by="user", reason="test")
        finally:
            conn.close()

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
        status, data = _post(server, "/api/quick-share", {"session_ids": ["qs-held"]})

        assert status == 409, data
        assert data["blockers"][0]["session_id"] == "qs-held"
        assert data["blockers"][0]["hold_state"] == "pending_review"

    def test_quick_share_rejects_exact_revision_already_shared(self, server):
        from clawjournal.workbench.index import create_share

        WorkbenchHandler._last_share_time = 0.0
        conn = open_index()
        try:
            share_id = create_share(conn, ["sess-0"])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", share_id),
            )
            conn.commit()
        finally:
            conn.close()

        status, data = _post(server, "/api/quick-share", {
            "session_ids": ["sess-0"],
        })

        assert status == 409
        assert "already shared" in data["error"]

    def test_quick_share_rejects_unapproved_extension(self, server):
        from clawjournal.workbench.index import create_share

        WorkbenchHandler._last_share_time = 0.0
        conn = open_index()
        try:
            share_id = create_share(conn, ["sess-0"])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", share_id),
            )
            conn.commit()
            upsert_sessions(conn, [{
                "session_id": "sess-0",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [
                    {"role": "user", "content": "extended iteration", "tool_uses": []},
                ],
                "stats": {
                    "user_messages": 1,
                    "assistant_messages": 0,
                    "tool_uses": 0,
                    "input_tokens": 100,
                    "output_tokens": 0,
                },
            }])
        finally:
            conn.close()

        status, data = _post(server, "/api/quick-share", {
            "session_ids": ["sess-0"],
        })

        assert status == 409
        assert "fresh approval" in data["error"]

    def test_share_duplicate_prevention(self, server, monkeypatch):
        """Already-submitted bundle → 409; force surfaces a clearer message."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        mock_urlopen = _mock_urlopen_factory()
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=mock_urlopen):
            status, _ = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 200

        WorkbenchHandler._last_share_time = 0.0
        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 409
        assert "already submitted" in data["error"]
        assert data["receipt_id"] == "rcpt-test-123"

        WorkbenchHandler._last_share_time = 0.0
        body = {**self._consent_body(), "force": True}
        status, data = _post(server, f"/api/shares/{share_id}/upload", body)
        assert status == 409
        assert "cannot be overwritten" in data["error"]
        assert data["receipt_id"] == "rcpt-test-123"

    def test_hosted_upload_rejects_stale_replacement_predecessor(
        self, server, monkeypatch
    ):
        from clawjournal.workbench.index import create_share, update_session

        WorkbenchHandler._last_share_time = 0.0
        conn = open_index()
        try:
            set_hold_state(conn, "sess-0", "released", changed_by="user")
            share_r1 = create_share(conn, ["sess-0"])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", share_r1),
            )
            conn.commit()

            upsert_sessions(conn, [{
                "session_id": "sess-0",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [{"role": "user", "content": "revision two"}],
                "stats": {"user_messages": 1, "assistant_messages": 0, "tool_uses": 0},
            }])
            update_session(conn, "sess-0", status="approved")
            share_r2 = create_share(conn, ["sess-0"])

            upsert_sessions(conn, [{
                "session_id": "sess-0",
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [{"role": "user", "content": "revision three"}],
                "stats": {"user_messages": 1, "assistant_messages": 0, "tool_uses": 0},
            }])
            update_session(conn, "sess-0", status="approved")
            share_r3 = create_share(conn, ["sess-0"])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-03T00:00:00+00:00", share_r3),
            )
            conn.commit()
        finally:
            conn.close()

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config", lambda: _share_config()
        )
        status, data = _post(
            server,
            f"/api/shares/{share_r2}/upload",
            self._consent_body(),
        )

        assert status == 409
        assert data["blockers"][0]["reason"] == "stale_predecessor"

    def test_hosted_upload_rebases_to_receiver_head_and_repackages(
        self, server, monkeypatch
    ):
        from clawjournal.workbench.index import (
            create_share,
            get_share,
            open_index,
            update_session,
        )

        WorkbenchHandler._last_share_time = 0.0
        session_id = "continued-hosted-session"
        self._seed_released_session(session_id, "first locally shared revision")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            first_share = create_share(conn, [session_id])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", first_share),
            )
            conn.commit()
            local_predecessor = conn.execute(
                "SELECT content_revision FROM share_sessions WHERE share_id = ?",
                (first_share,),
            ).fetchone()[0]
        finally:
            conn.close()

        self._seed_released_session(session_id, "continued work after first upload")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            share_id = create_share(conn, [session_id])
            share = get_share(conn, share_id)
            assert share is not None
            current_revision = share["sessions"][0]["share_content_revision"]
            assert share["sessions"][0]["share_replaces_revision"] == local_predecessor
        finally:
            conn.close()

        status, exported = _post(server, f"/api/shares/{share_id}/export")
        assert status == 200, exported

        receiver_head = "sha256:" + ("b" * 64)
        preflight_claims = []

        def lineage_preflight(payload):
            assert payload["upload_token"] == "test-upload-token"
            assert len(payload["sessions"]) == 1
            claim = payload["sessions"][0]
            preflight_claims.append(dict(claim))
            assert claim["session_id"] == session_id
            assert claim["revision_hash"] == current_revision
            ready = claim["replaces_revision_hash"] == receiver_head
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": session_id,
                    "status": "ready" if ready else "rebase_required",
                    "current_head_revision_hash": receiver_head,
                    "current_head_accepted_at": "2026-07-02T00:00:00+00:00",
                    "required_replaces_revision_hash": receiver_head,
                }],
            }

        captured = {}

        def assert_zip(req):
            captured["manifest"] = self._manifest_from_upload(req)

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=assert_zip,
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 200, data
        assert [
            claim["replaces_revision_hash"] for claim in preflight_claims
        ] == [local_predecessor, receiver_head]
        uploaded_session = next(
            item
            for item in captured["manifest"]["sessions"]
            if item["session_id"] == session_id
        )
        assert uploaded_session["replaces_revision_hash"] == receiver_head
        conn = open_index()
        try:
            stored = conn.execute(
                "SELECT replaces_revision FROM share_sessions WHERE share_id = ?",
                (share_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        assert stored == receiver_head

    def test_lineage_preflight_waits_for_the_source_scope_gate(
        self, server, monkeypatch
    ):
        """Confirmed source scope decides whether these sessions may leave.

        The preflight carries session ids and content-revision hashes, so it is
        egress: it must not run before the gate that authorizes it. The export
        re-checks the same gate, but that happens after the request is already
        on the wire.
        """
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        preflight_calls = []

        def lineage_preflight(payload):
            preflight_calls.append(payload)
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": claim["session_id"],
                    "status": "ready",
                    "current_head_revision_hash": None,
                    "current_head_accepted_at": None,
                    "required_replaces_revision_hash": claim[
                        "replaces_revision_hash"
                    ],
                } for claim in payload["sessions"]],
            }

        # The seeded sessions are `claude`; the confirmed scope is `codex`.
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(source="codex"),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=lambda _req: pytest.fail("out-of-scope share uploaded"),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 409, data
        assert "confirmed source scope" in data["error"]
        assert preflight_calls == []

    def test_lineage_preflight_omits_excluded_project_sessions(
        self, server, monkeypatch
    ):
        from clawjournal.workbench.index import open_index

        WorkbenchHandler._last_share_time = 0.0
        conn = open_index()
        try:
            conn.execute(
                "UPDATE sessions SET project = ? WHERE session_id = ?",
                ("excluded-project", "sess-1"),
            )
            conn.commit()
        finally:
            conn.close()
        share_id = self._create_and_export_share(server)
        preflight_calls = []
        captured = {}

        def lineage_preflight(payload):
            preflight_calls.append(payload)
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": claim["session_id"],
                    "status": "ready",
                    "current_head_revision_hash": None,
                    "current_head_accepted_at": None,
                    "required_replaces_revision_hash": claim[
                        "replaces_revision_hash"
                    ],
                } for claim in payload["sessions"]],
            }

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(
                excluded_projects=["claude:excluded-project"],
            ),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=lambda req: captured.update(
                    manifest=self._manifest_from_upload(req)
                ),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 200, data
        assert preflight_calls
        assert all(
            {claim["session_id"] for claim in call["sessions"]} == {"sess-0"}
            for call in preflight_calls
        )
        assert {
            item["session_id"] for item in captured["manifest"]["sessions"]
        } == {"sess-0"}

    @pytest.mark.parametrize("preflight_status", [404, 405, 410, 500, 502, 503])
    def test_unavailable_lineage_preflight_degrades_instead_of_blocking(
        self, server, monkeypatch, preflight_status
    ):
        """An advertised endpoint that is absent or broken must not block.

        A capability document can name the endpoint before the deployment that
        serves it, and a live endpoint can have an outage. Either would
        otherwise take down manual submission entirely.
        """
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        def unavailable(_payload):
            raise urllib.error.HTTPError(
                "https://example.test/api/manual-lineage-preflight",
                preflight_status,
                "Unavailable",
                {},
                BytesIO(b'{"error":"unavailable"}'),
            )

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        captured = {}
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=unavailable,
                upload_assert=lambda req: captured.update(
                    manifest=self._manifest_from_upload(req)
                ),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 200, data
        # Degrading must not rewrite lineage: the bundle ships the locally
        # declared predecessor, exactly as it did before the preflight existed.
        assert captured["manifest"]["sessions"]
        for item in captured["manifest"]["sessions"]:
            assert item["replaces_revision_hash"] is None

    def test_auth_failure_on_lineage_preflight_still_blocks(self, server, monkeypatch):
        """Only absent/broken degrades — a real answer still surfaces."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        def forbidden(_payload):
            raise urllib.error.HTTPError(
                "https://example.test/api/manual-lineage-preflight",
                403,
                "Forbidden",
                {},
                BytesIO(b'{"error":"upload token rejected"}'),
            )

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=forbidden,
                upload_assert=lambda _req: pytest.fail("uploaded despite 403"),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status != 200
        assert "upload token rejected" in data["error"]

    def test_recheck_going_unavailable_keeps_the_accepted_predecessor(
        self, server, monkeypatch
    ):
        """A rebase, then the endpoint disappears before the recheck.

        The bundle was packaged from the predecessor the first response
        accepted, so dropping it would make the egress gate refuse a share this
        same request just rebound.
        """
        from clawjournal.workbench.index import (
            create_share,
            open_index,
            update_session,
        )

        WorkbenchHandler._last_share_time = 0.0
        session_id = "recheck-vanishes-session"
        self._seed_released_session(session_id, "first locally shared revision")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            first_share = create_share(conn, [session_id])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", first_share),
            )
            conn.commit()
        finally:
            conn.close()

        self._seed_released_session(session_id, "continued work after first upload")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            share_id = create_share(conn, [session_id])
        finally:
            conn.close()

        status, exported = _post(server, f"/api/shares/{share_id}/export")
        assert status == 200, exported

        receiver_head = "sha256:" + ("b" * 64)
        calls = []

        def lineage_preflight(payload):
            calls.append(payload)
            if len(calls) > 1:
                raise urllib.error.HTTPError(
                    "https://example.test/api/manual-lineage-preflight",
                    503, "Unavailable", {}, BytesIO(b"{}"),
                )
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": session_id,
                    "status": "rebase_required",
                    "current_head_revision_hash": receiver_head,
                    "current_head_accepted_at": "2026-07-02T00:00:00+00:00",
                    "required_replaces_revision_hash": receiver_head,
                }],
            }

        captured = {}
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=lambda req: captured.update(
                    manifest=self._manifest_from_upload(req)
                ),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 200, data
        uploaded = captured["manifest"]["sessions"][0]
        assert uploaded["replaces_revision_hash"] == receiver_head

    def test_rebound_share_can_be_retried_after_a_failed_upload(
        self, server, monkeypatch
    ):
        """The rebase persists before the upload, so a retry must still work.

        A transient upload failure leaves a receiver-authoritative predecessor
        in the row. Read strictly that looks like a third revision overtaking
        the share, and the up-front gate rejected the retry before the preflight
        that would re-authorize it could run — stranding the share for good.
        """
        from clawjournal.workbench.index import (
            create_share,
            open_index,
            update_session,
        )

        WorkbenchHandler._last_share_time = 0.0
        session_id = "retryable-hosted-session"
        self._seed_released_session(session_id, "first locally shared revision")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            first_share = create_share(conn, [session_id])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", first_share),
            )
            conn.commit()
        finally:
            conn.close()

        self._seed_released_session(session_id, "continued work after first upload")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            share_id = create_share(conn, [session_id])
        finally:
            conn.close()

        status, exported = _post(server, f"/api/shares/{share_id}/export")
        assert status == 200, exported
        receiver_head = "sha256:" + ("b" * 64)

        def lineage_preflight(payload):
            claim = payload["sessions"][0]
            ready = claim["replaces_revision_hash"] == receiver_head
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": session_id,
                    "status": "ready" if ready else "rebase_required",
                    "current_head_revision_hash": receiver_head,
                    "current_head_accepted_at": "2026-07-02T00:00:00+00:00",
                    "required_replaces_revision_hash": receiver_head,
                }],
            }

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )

        def fail_upload(_req):
            raise urllib.error.URLError("connection reset during upload")

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=fail_upload,
            ),
        ):
            status, _data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )
        assert status != 200

        conn = open_index()
        try:
            row = conn.execute(
                "SELECT replaces_revision, predecessor_source "
                "FROM share_sessions WHERE share_id = ?",
                (share_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row["replaces_revision"] == receiver_head
        assert row["predecessor_source"] == "receiver"

        # The retry: same healthy server, nothing changed remotely.
        WorkbenchHandler._last_share_time = 0.0
        captured = {}
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=lambda req: captured.update(
                    manifest=self._manifest_from_upload(req)
                ),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 200, data
        assert captured["manifest"]["sessions"][0][
            "replaces_revision_hash"
        ] == receiver_head

    def _rebase_preflight_server(self, session_id, receiver_head, accepted_at):
        """A hosted server asking this session to rebase onto `receiver_head`."""
        def lineage_preflight(payload):
            claim = payload["sessions"][0]
            ready = claim["replaces_revision_hash"] == receiver_head
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": session_id,
                    "status": "ready" if ready else "rebase_required",
                    "current_head_revision_hash": receiver_head,
                    "current_head_accepted_at": accepted_at,
                    "required_replaces_revision_hash": receiver_head,
                }],
            }
        return lineage_preflight

    def _continued_share(self, server, session_id):
        """A share whose trace grew after an earlier revision was uploaded."""
        from clawjournal.workbench.index import (
            create_share,
            open_index,
            update_session,
        )

        self._seed_released_session(session_id, "first locally shared revision")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            first_share = create_share(conn, [session_id])
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=? WHERE share_id=?",
                ("2026-07-01T00:00:00+00:00", first_share),
            )
            conn.commit()
        finally:
            conn.close()

        self._seed_released_session(session_id, "continued work after first upload")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            share_id = create_share(conn, [session_id])
        finally:
            conn.close()
        status, exported = _post(server, f"/api/shares/{share_id}/export")
        assert status == 200, exported
        return share_id

    def test_rebase_refuses_a_head_timestamp_without_a_utc_offset(
        self, server, monkeypatch
    ):
        """A naive instant names no single moment, so it cannot clear the guard.

        Read as local time at a positive UTC offset it lands in the past by the
        size of the offset, which is the permissive direction — it would
        license a rebase the participant never earned. That is the hosted
        service breaking its contract, not something re-reviewing the trace can
        fix, so it must not surface as share advice.
        """
        WorkbenchHandler._last_share_time = 0.0
        session_id = "naive-timestamp-session"
        share_id = self._continued_share(server, session_id)
        receiver_head = "sha256:" + ("b" * 64)

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=self._rebase_preflight_server(
                    session_id, receiver_head, "2026-07-02T00:00:00"
                ),
                upload_assert=lambda _req: pytest.fail("rebased on a naive instant"),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 502, data
        assert "no UTC offset" in data["error"]

        conn = open_index()
        try:
            stored = conn.execute(
                "SELECT replaces_revision, predecessor_source "
                "FROM share_sessions WHERE share_id = ?",
                (share_id,),
            ).fetchone()
        finally:
            conn.close()
        assert stored["replaces_revision"] != receiver_head
        assert stored["predecessor_source"] is None

    def test_rebase_refuses_a_head_accepted_within_the_clock_skew_margin(
        self, server, monkeypatch
    ):
        """Two clocks, one margin: a near-tie proves nothing and must block."""
        WorkbenchHandler._last_share_time = 0.0
        session_id = "skewed-clock-session"
        share_id = self._continued_share(server, session_id)
        receiver_head = "sha256:" + ("b" * 64)

        conn = open_index()
        try:
            created_at = conn.execute(
                "SELECT created_at FROM shares WHERE share_id = ?",
                (share_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        # The receiver accepted its head one minute before this share was
        # created — later in wall-clock terms, but well inside plausible drift.
        accepted_at = datetime.fromisoformat(created_at) - timedelta(seconds=60)

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=self._rebase_preflight_server(
                    session_id, receiver_head, accepted_at.isoformat()
                ),
                upload_assert=lambda _req: pytest.fail("rebased on a near-tie"),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 409, data
        assert "too close together" in data["error"]
        assert data["blocked_sessions"] == [session_id]

    def test_rebase_allows_a_head_accepted_beyond_the_clock_skew_margin(
        self, server, monkeypatch
    ):
        """Just past the margin the ordering is unambiguous, so it proceeds."""
        WorkbenchHandler._last_share_time = 0.0
        session_id = "clear-margin-session"
        share_id = self._continued_share(server, session_id)
        receiver_head = "sha256:" + ("b" * 64)

        conn = open_index()
        try:
            created_at = conn.execute(
                "SELECT created_at FROM shares WHERE share_id = ?",
                (share_id,),
            ).fetchone()[0]
        finally:
            conn.close()
        accepted_at = datetime.fromisoformat(created_at) - timedelta(seconds=301)

        captured = {}
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=self._rebase_preflight_server(
                    session_id, receiver_head, accepted_at.isoformat()
                ),
                upload_assert=lambda req: captured.update(
                    manifest=self._manifest_from_upload(req)
                ),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 200, data
        assert captured["manifest"]["sessions"][0][
            "replaces_revision_hash"
        ] == receiver_head

    def test_hosted_upload_does_not_rebase_draft_older_than_receiver_head(
        self, server, monkeypatch
    ):
        from clawjournal.workbench.index import create_share, open_index, update_session

        WorkbenchHandler._last_share_time = 0.0
        session_id = "stale-hosted-draft"
        self._seed_released_session(session_id, "draft created before remote update")
        conn = open_index()
        try:
            update_session(conn, session_id, status="approved")
            share_id = create_share(conn, [session_id])
        finally:
            conn.close()

        receiver_head = "sha256:" + ("c" * 64)

        def lineage_preflight(payload):
            claim = payload["sessions"][0]
            return {
                "lineage_contract": "logical_sessions_v1",
                "sessions": [{
                    "session_id": session_id,
                    "status": "rebase_required",
                    "current_head_revision_hash": receiver_head,
                    "current_head_accepted_at": "2099-01-01T00:00:00+00:00",
                    "required_replaces_revision_hash": receiver_head,
                }],
            }

        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: _share_config(),
        )
        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(
                lineage_preflight=lineage_preflight,
                upload_assert=lambda _req: pytest.fail("stale draft uploaded"),
            ),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 409
        assert "created before another revision" in data["error"]

    def test_hosted_lineage_sync_revision_conflict_returns_409(
        self, server, monkeypatch
    ):
        from clawjournal.workbench import daemon
        from clawjournal.workbench.index import RevisionConflictError

        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        blocker = {
            "session_id": "sess-0",
            "expected_revision_hash": "sha256:old",
            "current_revision_hash": "sha256:new",
        }

        def fail_sync(*_args, **_kwargs):
            raise RevisionConflictError([blocker])

        monkeypatch.setattr(
            daemon,
            "_synchronize_manual_share_lineage",
            fail_sync,
        )
        monkeypatch.setattr(daemon, "load_config", lambda: _share_config())

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(lineage_preflight={}),
        ):
            status, data = _post(
                server,
                f"/api/shares/{share_id}/upload",
                self._consent_body(),
            )

        assert status == 409
        assert data["blocked_sessions"] == [blocker]

    def test_duplicate_receipt_returned_even_without_valid_token(self, server, monkeypatch):
        """Receipt hydration/retry should not require a still-valid upload token."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        conn = open_index()
        conn.execute(
            "UPDATE shares SET status = 'shared', shared_at = ?, "
            "hosted_receipt_id = ?, hosted_status = ? WHERE share_id = ?",
            (
                "2026-01-01T00:00:00+00:00",
                "rcpt-existing-123",
                "received",
                share_id,
            ),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})

        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 409
        assert data["receipt_id"] == "rcpt-existing-123"
        assert data["hosted_status"] == "received"
        assert "already submitted" in data["error"]

    def test_force_on_fresh_share_submits(self, server, monkeypatch):
        """`force: true` on a never-submitted share submits normally (force is ignored)."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        body = {**self._consent_body(), "force": True}
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory()):
            status, data = _post(server, f"/api/shares/{share_id}/upload", body)

        assert status == 200, data
        assert data["ok"] is True
        assert data["receipt_id"] == "rcpt-test-123"

    def test_self_hosted_ingest_share_rejects_hosted_submit(self, server, monkeypatch):
        """A share previously uploaded via self-hosted ingest cannot be re-submitted to hosted research."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        # Simulate a legacy self-hosted upload: shared_at is set but
        # there's no hosted_receipt_id.
        conn = open_index()
        conn.execute(
            "UPDATE shares SET status = 'shared', shared_at = ?, "
            "hosted_receipt_id = NULL WHERE share_id = ?",
            ("2026-01-01T00:00:00+00:00", share_id),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})

        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 409
        assert "self-hosted ingest" in data["error"]
        assert data.get("shared_at") == "2026-01-01T00:00:00+00:00"
        assert "receipt_id" not in data

    def test_share_http_error(self, server, monkeypatch):
        """HTTP error from ingest → daemon returns 502."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        error_resp = BytesIO(json.dumps({"error": "Internal server error"}).encode())
        http_error = urllib.error.HTTPError(
            url="http://test/api/submissions", code=500, msg="Internal Server Error",
            hdrs={}, fp=error_resp,  # type: ignore[arg-type]
        )

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory(upload_error=http_error)):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 502
        assert "error" in data

    def test_hosted_409_is_returned_as_conflict(self, server, monkeypatch):
        """Hosted conflicts are not treated as GCS idempotency successes."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        error_resp = BytesIO(json.dumps({"error": "Duplicate submission"}).encode())
        http_error = urllib.error.HTTPError(
            url="http://test/api/submissions", code=409, msg="Conflict",
            hdrs={}, fp=error_resp,  # type: ignore[arg-type]
        )

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory(upload_error=http_error)):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 409
        assert data["error"] == "Duplicate submission"

    def test_share_network_failure(self, server, monkeypatch):
        """Network failure → daemon returns 502 with friendly message."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory(upload_error=urllib.error.URLError("Connection refused"))):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 502
        assert "Could not reach hosted submission service" in data["error"]

    def test_share_verification_error_passthrough(self, server, monkeypatch):
        """Verification failures from the ingest service should remain 403."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        error_resp = BytesIO(json.dumps({"error": "Invalid or expired upload token"}).encode())
        http_error = urllib.error.HTTPError(
            url="http://test/api/submissions", code=403, msg="Forbidden",
            hdrs={}, fp=error_resp,  # type: ignore[arg-type]
        )

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory(upload_error=http_error)):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 403
        assert data["error"] == "Invalid or expired upload token"

    def test_share_verification_error_clears_cached_upload_token(self, server, monkeypatch):
        """Invalid token responses should clear the cached token locally."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        config = _share_config()
        saved = {}

        error_resp = BytesIO(json.dumps({"error": "Invalid or expired upload token"}).encode())
        http_error = urllib.error.HTTPError(
            url="http://test/api/submissions", code=403, msg="Forbidden",
            hdrs={}, fp=error_resp,  # type: ignore[arg-type]
        )

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: config)
        monkeypatch.setattr("clawjournal.workbench.daemon.save_config", lambda updated: saved.update(updated))
        with patch("clawjournal.workbench.daemon.urllib.request.urlopen", side_effect=_mock_urlopen_factory(upload_error=http_error)):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 403
        assert data["error"] == "Invalid or expired upload token"
        assert "verified_email_token" not in saved
        assert "verified_email_token_expires_at" not in saved

    def test_share_requires_verified_email_token(self, server, monkeypatch):
        """Config has email but no token → 403."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {
            "verified_email": "test@university.edu",
        })

        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 403
        assert "needs to be refreshed" in data["error"]

    def test_share_fails_with_expired_token(self, server, monkeypatch):
        """Expired upload token → 403 with re-verification message."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config(
            verified_email_token_expires_at=int(time.time()) - 100,
        ))

        status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())
        assert status == 403
        assert "expired" in data["error"].lower()

    def test_share_upload_sends_only_upload_token(self, server, monkeypatch):
        """Upload form should contain upload_token but NOT verified_email or device_id."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)

        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        def assert_upload_fields(req):
            body = req.data.decode("utf-8", errors="replace")
            assert 'name="upload_token"' in body
            assert "test-upload-token" in body
            assert 'name="bundle"; filename="' in body
            assert 'name="consent_version"' in body
            assert "consent-v1" in body
            assert 'name="ownership_certification"' in body
            # These must NOT be sent as form fields
            assert 'name="verified_email"' not in body
            assert 'name="device_id"' not in body

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_assert=assert_upload_fields),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 200
        assert data["ok"] is True

    def test_share_upload_submits_hosted_zip_with_validator_fields(self, server, monkeypatch):
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        status, sealed = _post(
            server,
            f"/api/shares/{share_id}/seal",
            {"ai_pii": False},
        )
        assert status == 200
        assert sealed["packaging"]["zip_reused"] is False

        def assert_zip(req):
            body = req.data
            assert b'name="sessions"' not in body
            marker = b"PK\x03\x04"
            start = body.index(marker)
            end = body.rfind(b"\r\n--")
            with zipfile.ZipFile(BytesIO(body[start:end])) as archive:
                names = set(archive.namelist())
                assert {"manifest.json", "sessions.jsonl", "trufflehog.post-pii.json"}.issubset(names)
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
                summary = manifest["redaction_summary"]
                assert isinstance(summary["pii_review"]["finding_count"], int)
                post = summary["trufflehog_post_pii"]
                assert post["findings"] == 0
                assert post["bypassed"] is False
                assert post["binary_missing"] is False
                assert not post.get("scan_error")

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_assert=assert_zip),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 200
        assert data["receipt_id"] == "rcpt-test-123"
        assert data["zip_reused"] is True

    def _seed_released_session(self, session_id, content):
        """Upsert a single session containing `content` and release it so the
        hosted upload gate (release_gate_blockers) lets the share through."""
        from clawjournal.workbench.index import open_index, set_hold_state, upsert_sessions
        conn = open_index()
        try:
            upsert_sessions(conn, [{
                "session_id": session_id,
                "project": "test-project",
                "source": "claude",
                "model": "claude-sonnet-4",
                "messages": [{"role": "user", "content": content, "tool_uses": []}],
                "stats": {
                    "user_messages": 1, "assistant_messages": 0,
                    "tool_uses": 0, "input_tokens": 100, "output_tokens": 0,
                },
            }])
            set_hold_state(conn, session_id, "released", changed_by="user", reason="test")
        finally:
            conn.close()

    @staticmethod
    def _manifest_from_upload(req):
        """Extract manifest.json from the multipart upload request body."""
        body = req.data
        start = body.index(b"PK\x03\x04")
        end = body.rfind(b"\r\n--")
        with zipfile.ZipFile(BytesIO(body[start:end])) as archive:
            return json.loads(archive.read("manifest.json").decode("utf-8"))

    def test_share_upload_runs_ai_pii_when_opted_in(self, server, monkeypatch):
        """ai_pii=true in the upload body must run the AI hybrid pass and mark
        the uploaded manifest ai_enabled=true (the highest-stakes share path)."""
        WorkbenchHandler._last_share_time = 0.0
        self._seed_released_session("upload-ai-on", "Alice Example should not ship")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        calls = 0

        def fake_review(session, **kw):
            nonlocal calls
            calls += 1
            assert kw.get("return_coverage") is True
            return ([{
                "session_id": session["session_id"],
                "message_index": 0,
                "field": "content",
                "entity_text": "Alice Example",
                "entity_type": "person_name",
                "confidence": 0.95,
                "reason": "test name",
                "replacement": "[REDACTED_NAME]",
                "source": "test",
            }], "full")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)

        status, data = _post(server, "/api/shares", {
            "session_ids": ["upload-ai-on"], "note": "Upload AI on test",
        })
        assert status == 201
        share_id = data["share_id"]

        captured = {}

        def assert_zip(req):
            captured["manifest"] = self._manifest_from_upload(req)

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_assert=assert_zip),
        ):
            status, data = _post(
                server, f"/api/shares/{share_id}/upload",
                {**self._consent_body(), "ai_pii": True},
            )

        assert status == 200, data
        assert calls >= 1  # the AI hybrid pass actually ran
        summary = captured["manifest"]["redaction_summary"]
        assert summary["pii_review"]["ai_enabled"] is True
        assert summary["pii_review"]["finding_count"] == 1

    def test_share_upload_leaves_ai_pii_off_by_default(self, server, monkeypatch):
        """Omitting ai_pii must NOT run the AI hybrid pass; the uploaded manifest
        records ai_enabled=false (deterministic rules still run + gate)."""
        WorkbenchHandler._last_share_time = 0.0
        self._seed_released_session("upload-ai-off", "Alice Example stays for default")
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        def fail_review(*_args, **_kwargs):
            raise AssertionError("AI PII review must be opt-in on the upload path")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fail_review)

        status, data = _post(server, "/api/shares", {
            "session_ids": ["upload-ai-off"], "note": "Upload AI off test",
        })
        assert status == 201
        share_id = data["share_id"]

        captured = {}

        def assert_zip(req):
            captured["manifest"] = self._manifest_from_upload(req)

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_assert=assert_zip),
        ):
            status, data = _post(
                server, f"/api/shares/{share_id}/upload", self._consent_body(),
            )

        assert status == 200, data
        assert captured["manifest"]["redaction_summary"]["pii_review"]["ai_enabled"] is False

    @pytest.mark.parametrize("ai_pii", [False, True], ids=["ai-off", "ai-on"])
    def test_issue_230_device_names_preview_and_upload(
        self, server, monkeypatch, issue_230_device_text, ai_pii,
    ):
        """The saved preview and uploaded ZIP both redact oversized device names."""
        from clawjournal.workbench.index import get_session_detail, get_share

        original, expected = issue_230_device_text
        session_id = "issue-230-upload"
        self._seed_released_session(session_id, original)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        preview_ai = MagicMock(return_value=[])
        upload_ai = MagicMock(return_value=([], "full"))
        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_with_agent", preview_ai)
        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", upload_ai)
        monkeypatch.setattr(WorkbenchHandler, "_last_share_time", 0.0)

        status, report = _get(
            server, f"/api/sessions/{session_id}/redaction-report?ai_pii={int(ai_pii)}",
        )
        assert status == 200, report
        assert report["redacted_session"]["messages"][0]["content"] == expected
        assert report["ai_coverage"] == ("full" if ai_pii else "disabled")
        status, created = _post(server, "/api/shares", {
            "session_ids": [session_id],
            "expected_revisions": {session_id: report["reviewed_revision"]},
            "review_snapshot_ids": {session_id: report["review_snapshot_id"]},
        })
        assert status == 201, created
        share_id = created["share_id"]
        captured = []

        def inspect_upload(req):
            body = req.data
            start, end = body.index(b"PK\x03\x04"), body.rfind(b"\r\n--")
            with zipfile.ZipFile(BytesIO(body[start:end])) as archive:
                sessions = [json.loads(line) for line in archive.read("sessions.jsonl").splitlines()]
                assert len(sessions) == 1
                assert sessions[0]["messages"][0]["content"] == expected
                assert sessions[0]["revision_hash"] == report["reviewed_revision"]
                manifest = json.loads(archive.read("manifest.json"))
                assert manifest["redaction_summary"]["pii_review"]["ai_enabled"] is ai_pii
                captured.append(sessions[0])

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_assert=inspect_upload),
        ):
            status, result = _post(server, f"/api/shares/{share_id}/upload", {
                **self._consent_body(), "ai_pii": ai_pii,
            })
        assert status == 200, result
        assert result["receipt_id"] == "rcpt-test-123"
        assert len(captured) == 1
        for reviewer in (preview_ai, upload_ai):
            if ai_pii:
                reviewer.assert_called_once()
                assert reviewer.call_args.args[0]["messages"][0]["content"] == expected
            else:
                reviewer.assert_not_called()
        with open_index() as conn:
            assert get_share(conn, share_id)["status"] == "shared"
            assert get_session_detail(conn, session_id)["messages"][0]["content"] == original

    def test_share_upload_requires_consent_body(self, server, monkeypatch):
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        status, data = _post(server, f"/api/shares/{share_id}/upload")

        assert status == 400
        assert "requires consent fields" in data["error"]

    def test_share_upload_rejects_oversize_zip_before_network(self, server, monkeypatch):
        """The daemon refuses oversize zips locally so we never hit the hosted limit."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())
        monkeypatch.setattr("clawjournal.workbench.daemon._hosted_capabilities_cache", None)

        tiny_capabilities = {
            "submissions_open": True,
            "preferred_upload_flow": "browser_zip",
            "cli_ingest_supported": False,
            "share_page_url": "https://hosted.example.test/share",
            "submit_page_url": "https://hosted.example.test/share",
            "maximum_bundle_size": 16,  # bytes — guaranteed to be smaller than any real share zip
            "accepted_manifest_schema_versions": ["1.0.0"],
            "supported_institution_email_policy": {"domain_suffixes": [".edu", "rayward.ai"]},
            "contact_email": "contact@example.test",
            "cache_seconds": 0,
        }

        submissions_called = {"count": 0}

        def upload_assert(_req):
            submissions_called["count"] += 1

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(capabilities=tiny_capabilities, upload_assert=upload_assert),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 413, data
        assert "exceeds the hosted limit" in data["error"]
        assert submissions_called["count"] == 0  # never reached /api/submissions

    def test_share_upload_surfaces_stale_consent_rejection(self, server, monkeypatch):
        """Hosted 400 with consent-version error is forwarded verbatim so the UI can refresh."""
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        stale_resp = BytesIO(json.dumps({
            "error": "consent_version 'consent-v1' is stale; current is 'consent-v2'.",
        }).encode())
        stale_error = urllib.error.HTTPError(
            url="http://test/api/submissions", code=400, msg="Bad Request",
            hdrs={}, fp=stale_resp,  # type: ignore[arg-type]
        )

        with patch(
            "clawjournal.workbench.daemon.urllib.request.urlopen",
            side_effect=_mock_urlopen_factory(upload_error=stale_error),
        ):
            status, data = _post(server, f"/api/shares/{share_id}/upload", self._consent_body())

        assert status == 400, data
        assert "consent_version" in data["error"]
        assert "stale" in data["error"]
        # Stale-consent must not leave the share marked shared in the local DB.
        conn = open_index()
        row = conn.execute(
            "SELECT status, hosted_receipt_id FROM shares WHERE share_id = ?",
            (share_id,),
        ).fetchone()
        conn.close()
        assert row["status"] != "shared"
        assert row["hosted_receipt_id"] is None

    def test_legacy_share_alias_requires_consent_body(self, server, monkeypatch):
        WorkbenchHandler._last_share_time = 0.0
        share_id = self._create_and_export_share(server)
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: _share_config())

        status, data = _post(server, f"/api/shares/{share_id}/share")

        assert status == 400
        assert "requires consent fields" in data["error"]

    def test_quick_share_packages_only(self, server):
        WorkbenchHandler._last_share_time = 0.0

        status, data = _post(server, "/api/quick-share", {
            "session_ids": ["sess-0", "sess-1"],
            "note": "Quick package",
        })

        assert status == 200
        assert data["ok"] is True
        assert data["next_step"] == "submit"
        assert data["share_id"] == data["bundle_id"]
        assert "shared_at" not in data
        conn = open_index()
        row = conn.execute(
            "SELECT status, shared_at, hosted_receipt_id FROM shares WHERE share_id = ?",
            (data["share_id"],),
        ).fetchone()
        conn.close()
        assert row["status"] == "exported"
        assert row["shared_at"] is None
        assert row["hosted_receipt_id"] is None

    def test_download_preserves_shared_status(self, server):
        """History download preserves both the finalized bytes and shared status."""
        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0", "sess-1"],
            "note": "Status preservation test",
        })
        assert status == 201
        share_id = data["share_id"]

        # An accepted share has an existing finalized archive. Prepare it
        # before recording the receipt so history download never rebuilds
        # an allegedly completed artifact from live data.
        status, content_type, original = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        assert content_type == "application/zip"
        assert original

        conn = open_index()
        conn.execute(
            "UPDATE shares SET status = 'shared', shared_at = ? WHERE share_id = ?",
            ("2025-01-05T00:00:00+00:00", share_id),
        )
        conn.commit()
        conn.close()

        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        assert content_type == "application/zip"
        assert body == original

        conn = open_index()
        row = conn.execute(
            "SELECT status FROM shares WHERE share_id = ?",
            (share_id,),
        ).fetchone()
        conn.close()
        assert row["status"] == "shared"

    def test_download_refuses_missing_completed_archive(self, server):
        from clawjournal.workbench.daemon import CONFIG_DIR

        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0", "sess-1"],
            "note": "Missing completed archive test",
        })
        assert status == 201
        share_id = data["share_id"]
        archive_dir = CONFIG_DIR / "shares" / share_id
        assert not archive_dir.exists()

        conn = open_index()
        try:
            conn.execute(
                "UPDATE shares SET status = 'shared', shared_at = ? WHERE share_id = ?",
                ("2025-01-05T00:00:00+00:00", share_id),
            )
            conn.commit()
            before = dict(conn.execute(
                "SELECT * FROM shares WHERE share_id = ?", (share_id,)
            ).fetchone())
        finally:
            conn.close()

        status, data = _get(server, f"/api/shares/{share_id}/download")
        assert status == 409
        assert "completed share has no matching finalized cache" in data["error"]
        assert not archive_dir.exists()

        conn = open_index()
        try:
            after = dict(conn.execute(
                "SELECT * FROM shares WHERE share_id = ?", (share_id,)
            ).fetchone())
            assert after == before
        finally:
            conn.close()

    def test_download_bundle_includes_trufflehog_report(self, server):
        status, data = _post(server, "/api/shares", {
            "session_ids": ["sess-0"],
            "note": "Download report test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        assert content_type == "application/zip"

        with zipfile.ZipFile(BytesIO(body)) as archive:
            names = set(archive.namelist())
            assert "sessions.jsonl" in names
            assert "manifest.json" in names
            assert "trufflehog.json" in names
            assert "trufflehog.post-pii.json" in names
            report = json.loads(archive.read("trufflehog.json").decode("utf-8"))

        assert report["summary"]["findings"] == 0
        assert report["summary"]["bypassed"] is False

    def test_download_bundle_applies_final_ai_pii_redaction_when_opted_in(self, server, monkeypatch):
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "download-ai-pii",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "Alice Example should not ship", "tool_uses": []},
                {"role": "assistant", "content": "Done.", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1,
                "assistant_messages": 1,
                "tool_uses": 0,
                "input_tokens": 100,
                "output_tokens": 50,
            },
        }])
        conn.close()

        def fake_review(session, **kw):
            assert kw.get("return_coverage") is True
            return ([{
                "session_id": session["session_id"],
                "message_index": 0,
                "field": "content",
                "entity_text": "Alice Example",
                "entity_type": "person_name",
                "confidence": 0.95,
                "reason": "test name",
                "replacement": "[REDACTED_NAME]",
                "source": "test",
            }], "full")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)

        status, data = _post(server, "/api/shares", {
            "session_ids": ["download-ai-pii"],
            "note": "Download AI PII test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download?ai_pii=1")
        assert status == 200
        assert content_type == "application/zip"

        with zipfile.ZipFile(BytesIO(body)) as archive:
            sessions_content = archive.read("sessions.jsonl").decode("utf-8")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))

        assert "Alice Example" not in sessions_content
        assert "[REDACTED_NAME]" in sessions_content
        assert manifest["redaction_summary"]["pii_review"]["ai_enabled"] is True
        assert manifest["redaction_summary"]["pii_review"]["finding_count"] == 1
        assert manifest["redaction_summary"]["coverage"] == {"full": 1, "rules_only": 0}

    def test_download_bundle_leaves_ai_pii_off_by_default(self, server, monkeypatch):
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "download-ai-off",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "Alice Example should remain without AI", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1,
                "assistant_messages": 0,
                "tool_uses": 0,
                "input_tokens": 100,
                "output_tokens": 0,
            },
        }])
        conn.close()

        def fail_review(*_args, **_kwargs):
            raise AssertionError("AI PII review should be opt-in")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fail_review)

        status, data = _post(server, "/api/shares", {
            "session_ids": ["download-ai-off"],
            "note": "Download AI off test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        assert content_type == "application/zip"

        with zipfile.ZipFile(BytesIO(body)) as archive:
            sessions_content = archive.read("sessions.jsonl").decode("utf-8")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))

        assert "Alice Example" in sessions_content
        assert manifest["redaction_summary"]["pii_review"]["ai_enabled"] is False
        assert manifest["redaction_summary"]["coverage"] == {"full": 0, "rules_only": 1}

    def test_seal_is_idempotent_and_download_reuses_export(self, server, monkeypatch):
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "seal-ai-pii",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "Alice Example should not ship", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1,
                "assistant_messages": 0,
                "tool_uses": 0,
                "input_tokens": 100,
                "output_tokens": 0,
            },
        }])
        conn.close()

        calls = 0

        def fake_review(session, **kw):
            nonlocal calls
            calls += 1
            assert kw.get("return_coverage") is True
            return ([{
                "session_id": session["session_id"],
                "message_index": 0,
                "field": "content",
                "entity_text": "Alice Example",
                "entity_type": "person_name",
                "confidence": 0.95,
                "reason": "test name",
                "replacement": "[REDACTED_NAME]",
                "source": "test",
            }], "full")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)

        status, data = _post(server, "/api/shares", {
            "session_ids": ["seal-ai-pii"],
            "note": "Seal AI PII test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": True})
        assert status == 200
        assert data["ok"] is True
        assert data["redaction_summary"]["pii_review"]["ai_enabled"] is True
        assert data["redaction_summary"]["pii_review"]["finding_count"] == 1
        assert data["packaging"]["stage"] == "done"
        assert data["packaging"]["progress"] == 100
        assert data["packaging"]["zip_reused"] is False
        assert {
            "scanner_setup",
            "export_and_initial_scan",
            "pii_review",
            "post_pii_secret_scan",
            "zip_finalize",
            "total",
        }.issubset(data["packaging"]["timings_ms"])
        assert calls == 1

        status, package_status = _get(
            server,
            f"/api/shares/{share_id}/package-status",
        )
        assert status == 200
        assert package_status == data["packaging"]

        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": True})
        assert status == 200
        assert data["ok"] is True
        assert data["redaction_summary"]["pii_review"]["finding_count"] == 1
        assert data["packaging"]["zip_reused"] is True
        assert calls == 1

        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        assert content_type == "application/zip"
        assert calls == 1

        with zipfile.ZipFile(BytesIO(body)) as archive:
            sessions_content = archive.read("sessions.jsonl").decode("utf-8")

        assert "Alice Example" not in sessions_content
        assert "[REDACTED_NAME]" in sessions_content

    def test_seal_rebuilds_when_ai_pii_choice_changes(self, server, monkeypatch):
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "seal-mode-change",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "Alice Example mode switch", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1,
                "assistant_messages": 0,
                "tool_uses": 0,
                "input_tokens": 100,
                "output_tokens": 0,
            },
        }])
        conn.close()

        calls = 0

        def fake_review(session, **kw):
            nonlocal calls
            calls += 1
            return ([{
                "session_id": session["session_id"],
                "message_index": 0,
                "field": "content",
                "entity_text": "Alice Example",
                "entity_type": "person_name",
                "confidence": 0.95,
                "reason": "test name",
                "replacement": "[REDACTED_NAME]",
                "source": "test",
            }], "full")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)

        status, data = _post(server, "/api/shares", {
            "session_ids": ["seal-mode-change"],
            "note": "Seal mode change test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": False})
        assert status == 200
        assert data["redaction_summary"]["pii_review"]["ai_enabled"] is False
        assert calls == 0

        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": True})
        assert status == 200
        assert data["redaction_summary"]["pii_review"]["ai_enabled"] is True
        assert data["redaction_summary"]["pii_review"]["finding_count"] == 1
        assert calls == 1

    def test_seal_rebuilds_when_redaction_settings_change(self, server, monkeypatch):
        """Editing the redaction settings (custom strings / allowlist / etc.)
        must invalidate the finalized-export cache so a later seal/submit/
        download never ships content redacted under the stale settings."""
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "seal-settings-change",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "Codename SHIPWRECK and Alice Example", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1, "assistant_messages": 0,
                "tool_uses": 0, "input_tokens": 100, "output_tokens": 0,
            },
        }])
        conn.close()

        calls = 0

        def fake_review(session, **kw):
            nonlocal calls
            calls += 1
            return ([{
                "session_id": session["session_id"],
                "message_index": 0,
                "field": "content",
                "entity_text": "Alice Example",
                "entity_type": "person_name",
                "confidence": 0.95,
                "reason": "test name",
                "replacement": "[REDACTED_NAME]",
                "source": "test",
            }], "full")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)

        cfg: dict = {}
        monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: dict(cfg))

        status, data = _post(server, "/api/shares", {
            "session_ids": ["seal-settings-change"],
            "note": "settings change",
        })
        assert status == 201
        share_id = data["share_id"]

        # First seal: no custom redaction strings configured.
        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": True})
        assert status == 200
        assert data["packaging"]["zip_reused"] is False
        assert calls == 1

        # Re-seal with identical settings reuses the cache (no rebuild).
        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": True})
        assert status == 200
        assert data["packaging"]["zip_reused"] is True
        assert calls == 1

        # Prove the cached export is genuinely stale once the setting changes:
        # before adding the custom string, the downloaded zip still contains the
        # raw 'SHIPWRECK' (it isn't a redaction target yet), and the download
        # reuses the cache (no rebuild). This makes the rebuild assertion below
        # a real content change, not just a call-count artifact.
        status, _ct, before = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        with zipfile.ZipFile(BytesIO(before)) as archive:
            before_content = archive.read("sessions.jsonl").decode("utf-8")
        assert "SHIPWRECK" in before_content
        assert calls == 1

        # Add a custom redaction string → settings fingerprint changes.
        cfg["redact_strings"] = ["SHIPWRECK"]

        status, data = _post(server, f"/api/shares/{share_id}/seal", {"ai_pii": True})
        assert status == 200
        assert data["packaging"]["zip_reused"] is False
        # Cache invalidated by the settings change → the export was rebuilt.
        assert calls == 2

        # The newly added custom string is now redacted in the downloaded zip.
        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        with zipfile.ZipFile(BytesIO(body)) as archive:
            sessions_content = archive.read("sessions.jsonl").decode("utf-8")
        assert "SHIPWRECK" not in sessions_content
        assert "[REDACTED_NAME]" in sessions_content
        # The download reused the freshly rebuilt artifact (no extra AI pass).
        assert calls == 2

    def test_seal_with_no_override_uses_config_default(self, server, monkeypatch):
        """When the request omits ai_pii, the persisted config default
        (ai_pii_review_enabled) decides whether the AI pass runs."""
        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "seal-config-default",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "Alice Example config default", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1, "assistant_messages": 0,
                "tool_uses": 0, "input_tokens": 100, "output_tokens": 0,
            },
        }])
        conn.close()

        def fake_review(session, **kw):
            return ([{
                "session_id": session["session_id"],
                "message_index": 0,
                "field": "content",
                "entity_text": "Alice Example",
                "entity_type": "person_name",
                "confidence": 0.95,
                "reason": "test name",
                "replacement": "[REDACTED_NAME]",
                "source": "test",
            }], "full")

        monkeypatch.setattr("clawjournal.redaction.pii.review_session_pii_hybrid", fake_review)
        # Persisted config opts AI review on; the seal request omits ai_pii.
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"ai_pii_review_enabled": True},
        )

        status, data = _post(server, "/api/shares", {
            "session_ids": ["seal-config-default"],
            "note": "Seal config default test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, data = _post(server, f"/api/shares/{share_id}/seal")
        assert status == 200
        assert data["redaction_summary"]["pii_review"]["ai_enabled"] is True
        assert data["redaction_summary"]["pii_review"]["finding_count"] == 1

    def test_download_applies_configured_custom_redactions(self, server, monkeypatch):
        monkeypatch.setattr(
            "clawjournal.workbench.daemon.load_config",
            lambda: {"redact_strings": ["MySecretName"]},
        )

        conn = open_index()
        upsert_sessions(conn, [{
            "session_id": "download-redact",
            "project": "test-project",
            "source": "claude",
            "model": "claude-sonnet-4",
            "messages": [
                {"role": "user", "content": "MySecretName appears in this trace", "tool_uses": []},
                {"role": "assistant", "content": "Acknowledged, MySecretName.", "tool_uses": []},
            ],
            "stats": {
                "user_messages": 1,
                "assistant_messages": 1,
                "tool_uses": 0,
                "input_tokens": 100,
                "output_tokens": 50,
            },
        }])
        conn.close()

        status, data = _post(server, "/api/shares", {
            "session_ids": ["download-redact"],
            "note": "Download redaction test",
        })
        assert status == 201
        share_id = data["share_id"]

        status, content_type, body = _get_raw(server, f"/api/shares/{share_id}/download")
        assert status == 200
        assert content_type == "application/zip"

        with zipfile.ZipFile(BytesIO(body)) as archive:
            sessions_content = archive.read("sessions.jsonl").decode("utf-8")

        assert "MySecretName" not in sessions_content


def test_share_api_packages_the_previewed_revision_after_a_later_update(server, monkeypatch):
    """The browser's explicit inclusion is bound to its server-saved preview."""
    from clawjournal.workbench import index

    monkeypatch.setattr("clawjournal.workbench.daemon.load_config", lambda: {})
    original = {
        "session_id": "review-snapshot-api", "project": "test-project", "source": "codex",
        "messages": [{"role": "user", "content": "Already uploaded original"}],
        "stats": {"user_messages": 1},
    }
    conn = open_index()
    try:
        upsert_sessions(conn, [original])
        first = index.create_share(conn, [original["session_id"]])
        conn.execute("UPDATE shares SET shared_at = '2026-09-01', status = 'shared' WHERE share_id = ?", (first,))
        conn.commit()
        reviewed = {**original, "messages": [{"role": "user", "content": "The reviewed update"}]}
        upsert_sessions(conn, [reviewed])
        status, report = _get(server, "/api/sessions/review-snapshot-api/redaction-report")
        assert status == 200
        assert report["review_snapshot_id"]
        assert report["reviewed_revision"] == index.compute_content_revision(reviewed)
        upsert_sessions(conn, [{**original, "messages": [{"role": "user", "content": "New content stays local"}]}])
        # Requests without the saved preview retain the existing revision gate.
        assert _post(server, "/api/shares", {"session_ids": [original["session_id"]]})[0] == 409
        status, share = _post(server, "/api/shares", {
            "session_ids": [original["session_id"]],
            "expected_revisions": {original["session_id"]: report["reviewed_revision"]},
            "review_snapshot_ids": {original["session_id"]: report["review_snapshot_id"]},
        })
        assert status == 201, share
        output, manifest = index.export_share_to_disk(conn, share["share_id"], index.get_share(conn, share["share_id"]))
        assert not manifest.get("blocked")
        content = (output / "sessions.jsonl").read_text()
        assert "The reviewed update" in content
        assert "New content stays local" not in content
        assert not index.share_revision_blockers(conn, share["share_id"])
    finally:
        conn.close()


def test_review_cache_can_be_cleared_from_share_ui_with_explicit_confirmation(server):
    from clawjournal.workbench import index
    from clawjournal.workbench.review_snapshots import save_review_snapshot
    with open_index() as conn:
        upsert_sessions(conn, [{'session_id':'cache-ui', 'source':'codex', 'project':'synthetic',
                               'messages':[{'role':'user', 'content':'Synthetic original trace'}]}])
        snapshot = save_review_snapshot(conn, index.get_session_detail(conn, 'cache-ui'))
        share_id = index.create_share(conn, ['cache-ui'], review_snapshot_ids={'cache-ui':snapshot})
    assert _post(server, '/api/share-review-cache/clear', {})[0] == 400
    with open_index() as conn:
        assert not index.share_revision_blockers(conn, share_id)
    assert _post(server, '/api/share-review-cache/clear', {'confirm_invalidate_pending_reviews':True})[0] == 200
    with open_index() as conn:
        assert index.share_revision_blockers(conn, share_id)
        assert conn.execute("SELECT SUM(length(payload)) FROM share_review_snapshots").fetchone()[0] == 0
        assert index.get_session_detail(conn, 'cache-ui')['messages'][0]['content'] == 'Synthetic original trace'


@pytest.mark.parametrize('endpoint', ['redacted', 'redaction-report'])
def test_boundary_review_returns_actionable_error_and_custom_redaction_can_resolve_it(server, endpoint):
    value = 'a' * 70 + '@audit.test'
    with open_index() as conn:
        upsert_sessions(conn, [{
            'session_id': 'boundary-review', 'source': 'claude', 'project': 'synthetic',
            'messages': [{'role': 'user', 'content': 'Review this trace', 'tool_uses': []},
                         {'role': 'assistant', 'content': 'Contact ' + value, 'tool_uses': []}],
        }])
        set_hold_state(conn, 'boundary-review', 'pending_review', changed_by='test', reason='Synthetic boundary')
    path = f'/api/sessions/boundary-review/{endpoint}'
    status, body = _get(server, path)
    assert status == 422
    assert body['block_reason'] == 'redaction_boundary'
    assert body['rule'] == 'email'
    assert value not in json.dumps(body)
    assert 'review_snapshot_id' not in body
    with open_index() as conn:
        assert conn.execute("SELECT COUNT(*) FROM share_review_snapshots WHERE session_id = 'boundary-review'").fetchone()[0] == 0
    # Existing custom redaction is an actual recovery path, not Release and
    # repeat the same failing scan. No production upload occurs in this test.
    status, _ = _post(server, '/api/policies', {'policy_type': 'redact_string', 'value': value})
    assert status == 201
    status, body = _get(server, path)
    assert status == 200
    result = body['redacted_session'] if endpoint == 'redaction-report' else body
    assert value not in json.dumps(result)
    assert '[REDACTED' in json.dumps(result)


@pytest.fixture
def issue_230_device_text():
    """Synthetic reproductions; Richard's exact source trace is not available."""
    return (
        '\n'.join([
            'image sha ' + 'a' * 64 + '-server ok',
            'Before ' + 'ordinaryprose' * 6 + 'alex-laptop after',
            'deploy app-server-' + 'f' * 80 + ' done',
            'on alex-laptop-alexandermontgomery now',
            'host ' + 'n' * 50 + '-laptop-' + 't' * 5 + ' ok',
        ]),
        '\n'.join([
            'image sha ' + 'a' * 32 + '[REDACTED_DEVICE_ID] ok',
            'Before ' + ('ordinaryprose' * 6)[:50] + '[REDACTED_DEVICE_ID] after',
            'deploy [REDACTED_DEVICE_ID]' + 'f' * 64 + ' done',
            'on [REDACTED_DEVICE_ID] now',
            'host [REDACTED_DEVICE_ID] ok',
        ]),
    )


@pytest.mark.parametrize('endpoint,ai_pii', [
    ('redacted', False), ('redaction-report', False), ('redaction-report', True),
], ids=['redacted', 'report-ai-off', 'report-ai-on'])
def test_issue_230_long_run_next_to_device_name_previews(
    server, monkeypatch, issue_230_device_text, endpoint, ai_pii,
):
    # Issue #230: Codex Desktop traces were refused with a personal_hostname
    # boundary error while the AI toggle was off. The bounded device-name core
    # is replaced and the rest of the run stays, so the preview completes.
    original, expected = issue_230_device_text
    reviewer = MagicMock(return_value=[])
    monkeypatch.setattr('clawjournal.redaction.pii.review_session_pii_with_agent', reviewer)
    with open_index() as conn:
        upsert_sessions(conn, [{
            'session_id': 'issue-230', 'source': 'codex', 'project': 'synthetic',
            'messages': [{'role': 'user', 'content': original, 'tool_uses': []}],
        }])
    status, body = _get(server, f'/api/sessions/issue-230/{endpoint}?ai_pii={int(ai_pii)}')
    assert status == 200, body
    result = body['redacted_session'] if endpoint == 'redaction-report' else body
    assert result['messages'][0]['content'] == expected
    assert 'alex-laptop' not in json.dumps(body) and 'montgomery' not in json.dumps(body)
    if endpoint == 'redaction-report':
        assert body['review_snapshot_id'] and body['reviewed_revision']
        assert body['ai_coverage'] == ('full' if ai_pii else 'disabled')
    if ai_pii:
        reviewer.assert_called_once()
        assert reviewer.call_args.args[0]['messages'][0]['content'] == expected
    else:
        reviewer.assert_not_called()


@pytest.mark.parametrize('endpoint,ai_pii', [
    ('redacted', False), ('redaction-report', False), ('redaction-report', True),
], ids=['redacted', 'report-ai-off', 'report-ai-on'])
@pytest.mark.parametrize('address,expected_status', [
    ('"' + 'a' * 62 + '"@audit.test', 422),
    ('"john' + '\\' * 2 + '"@audit.test', 200),
], ids=['escaped-local-over-raw-budget', 'escaped-trailing-backslash'])
def test_escaped_quoted_mailbox_preview_never_returns_the_address(
    server, monkeypatch, endpoint, ai_pii, address, expected_status,
):
    original = json.dumps({'note': 'ordinary words ' * 8 + 'cc ' + address})
    encoded_address = json.dumps(address)[1:-1]
    expected = original.replace(encoded_address, '[REDACTED_EMAIL]')
    reviewer = MagicMock(return_value=[])
    monkeypatch.setattr('clawjournal.redaction.pii.review_session_pii_with_agent', reviewer)
    with open_index() as conn:
        upsert_sessions(conn, [{
            'session_id': 'escaped-quoted-mailbox', 'source': 'claude', 'project': 'synthetic',
            'messages': [{'role': 'user', 'content': original, 'tool_uses': []}],
        }])
    status, body = _get(server, f'/api/sessions/escaped-quoted-mailbox/{endpoint}?ai_pii={int(ai_pii)}')
    assert status == expected_status, body
    if expected_status == 422:
        assert body['block_reason'] == 'redaction_boundary'
        assert body['rule'] == 'email_extended'
        assert 'redacted_session' not in body
        reviewer.assert_not_called()
    else:
        result = body['redacted_session'] if endpoint == 'redaction-report' else body
        assert result['messages'][0]['content'] == expected
        if ai_pii:
            reviewer.assert_called_once()
            assert reviewer.call_args.args[0]['messages'][0]['content'] == expected
        else:
            reviewer.assert_not_called()


@pytest.mark.parametrize('endpoint,ai_pii', [
    ('redacted', False), ('redaction-report', False), ('redaction-report', True),
], ids=['redacted', 'report-ai-off', 'report-ai-on'])
def test_quote_before_decorator_or_file_mention_previews(server, monkeypatch, endpoint, ai_pii):
    # A quote directly before an @ paired with the nearest earlier quote in
    # the field, however far away. Such a pair is not a quoted mailbox, so
    # the preview completes and the text stays as written. The complete
    # quoted mailbox in the same trace is still replaced.
    original = '\n'.join([
        'old = suite.read_text("utf-8")',
        '    start = old.index("@pytest.fixture\\ndef harness")',
        'The user said "attach the design".',
        '   - "@Design.pdf summarise this"',
        '{"command": "' + 'python - <<EOF ' * 6 + r'old.index(\"@pytest.fixture\")"}',
        # JSON-escaped source: the two strings are on different source lines.
        '{"output": "' + 'ordinary text ' * 8 + r'print(\"one\")\n' + ' ' * 48 + r'source = f\"@pytest.fixture\\ndef client\")"}',
        '{"output": "' + 'ordinary text ' * 8 + r'print(\"one\")\n' + ' ' * 20 + r'source = f\"@pytest.fixture\\ndef client\")"}',
        'cc <"jane roe"@audit.test> when done',
    ])
    expected = original.replace('"jane roe"@audit.test', '[REDACTED_EMAIL]')
    reviewer = MagicMock(return_value=[])
    monkeypatch.setattr('clawjournal.redaction.pii.review_session_pii_with_agent', reviewer)
    with open_index() as conn:
        upsert_sessions(conn, [{
            'session_id': 'quote-before-at', 'source': 'claude', 'project': 'synthetic',
            'messages': [{'role': 'user', 'content': original, 'tool_uses': []}],
        }])
    status, body = _get(server, f'/api/sessions/quote-before-at/{endpoint}?ai_pii={int(ai_pii)}')
    assert status == 200, body
    result = body['redacted_session'] if endpoint == 'redaction-report' else body
    assert result['messages'][0]['content'] == expected
    assert 'jane roe' not in json.dumps(body)
    if endpoint == 'redaction-report':
        assert body['review_snapshot_id'] and body['reviewed_revision']


@pytest.mark.parametrize('endpoint,ai_pii', [
    ('redacted', False), ('redaction-report', False), ('redaction-report', True),
], ids=['redacted', 'report-ai-off', 'report-ai-on'])
@pytest.mark.parametrize('serialized', [False, True], ids=['shell', 'json-shell'])
def test_shell_mailbox_is_redacted_before_preview_and_ai_review(server, monkeypatch, endpoint, ai_pii, serialized):
    address = r'\"john\roe\"@audit.test'
    original = "printf '%s\\n' " + address
    expected = original.replace(address, '[REDACTED_EMAIL]')
    if serialized:
        original, expected = json.dumps({'command': original}), json.dumps({'command': expected})
    reviewer = MagicMock(return_value=[])
    monkeypatch.setattr('clawjournal.redaction.pii.review_session_pii_with_agent', reviewer)
    with open_index() as conn:
        upsert_sessions(conn, [{
            'session_id': 'shell-quoted-mailbox', 'source': 'claude', 'project': 'synthetic',
            'messages': [{'role': 'user', 'content': original, 'tool_uses': []}],
        }])
    status, body = _get(server, f'/api/sessions/shell-quoted-mailbox/{endpoint}?ai_pii={int(ai_pii)}')
    assert status == 200, body
    result = body['redacted_session'] if endpoint == 'redaction-report' else body
    assert result['messages'][0]['content'] == expected
    assert 'john' not in json.dumps(body)
    if ai_pii:
        reviewer.assert_called_once()
        assert reviewer.call_args.args[0]['messages'][0]['content'] == expected
    else:
        reviewer.assert_not_called()


@pytest.mark.parametrize("failure", ["contradictory_ancestor", "source_unavailable"])
def test_antigravity_scan_preserves_unresolved_ancestor_and_descendant_rows(index_setup, monkeypatch, failure):
    """A contradictory ancestor withdraws previously indexed descendants."""
    from clawjournal.parsing import parser
    from clawjournal.workbench import daemon, index

    home = index_setup / "antigravity"
    home.mkdir()
    monkeypatch.setattr(parser, "ANTIGRAVITY_DIR", home)
    monkeypatch.setattr(parser, "_ANTIGRAVITY_PROJECT_INDEX", {})
    monkeypatch.setattr(daemon, "run_findings_pipeline", lambda *args, **kwargs: None)
    root = "11111111-2222-4333-8444-555555555555"
    child = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    grandchild = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
    private = "cccccccc-dddd-4eee-8fff-111111111111"
    sibling = "dddddddd-eeee-4fff-8111-222222222222"
    affected = {root, child, grandchild}
    with sqlite3.connect(home / "conversation_summaries.db") as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, parent_conversation_id TEXT)")
        db.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?)", [
            (sid, json.dumps([f"file:///workspace/{project}"]), parent)
            for sid, project, parent in ((root, "public", None), (child, "public", root),
                (grandchild, "public", child), (private, "private", None), (sibling, "public", None))
        ])

    def step(number, source, kind, text):
        return {"step_index": number, "source": source, "type": kind,
                "status": "DONE", "created_at": "2026-01-01T00:00:00Z", "content": text}

    def write(sid, name, rows):
        path = home / "brain" / sid / ".system_generated" / "logs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    safe_turn = [step(0, "USER_EXPLICIT", "USER_INPUT", "<USER_REQUEST>Read a fictional fixture</USER_REQUEST>"),
                 step(1, "MODEL", "PLANNER_RESPONSE", "Fictional response")]
    for sid in affected | {private, sibling}:
        write(sid, "transcript_full.jsonl", safe_turn)
    scanner = Scanner(source_filter="antigravity")
    scanner.scan_once()
    conn = open_index()
    try:
        def ready():
            report = index.get_share_ready_stats(conn, include_unapproved=True,
                excluded_projects=["antigravity:private"])
            return {row["session_id"] for row in report["sessions"]}
        assert affected | {sibling} <= ready()
        for sid in affected:
            index.update_session(conn, sid, status="approved")
        before = {sid: index.get_session_detail(conn, sid) for sid in affected}
        before_bytes = {sid: Path(row["blob_path"]).read_bytes() for sid, row in before.items()}
        conn.commit()
        if failure == "contradictory_ancestor":
            conflict = write(root, "transcript_full.jsonl", [
                step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={private} content=Read quartz\n</SYSTEM_MESSAGE>"),
                step(1, "MODEL", "PLANNER_RESPONSE", "Conflicting ancestor"),
            ])
            with conflict.open("a", encoding="utf-8") as stream:
                stream.write("{broken\n")
            write(root, "transcript.jsonl", safe_turn)
            scanner.scan_once()
            assert sibling in ready()
        else:
            original_iterdir = Path.iterdir
            def deny_brain(path):
                if path == home / "brain":
                    raise PermissionError("synthetic source unavailable")
                return original_iterdir(path)
            with monkeypatch.context() as fault:
                fault.setattr(Path, "iterdir", deny_brain)
                scanner.scan_once()
            assert sibling not in ready()
        assert not (affected & ready())
        for sid in affected:
            current = index.get_session_detail(conn, sid)
            assert current["content_revision"] == before[sid]["content_revision"]
            assert current["review_status"] == before[sid]["review_status"]
            assert Path(current["blob_path"]).read_bytes() == before_bytes[sid]
        write(root, "transcript_full.jsonl", safe_turn)
        def fail_one_findings(_conn, sid, *args, **kwargs):
            if sid == grandchild:
                raise RuntimeError("synthetic findings failure")
        with monkeypatch.context() as fault:
            fault.setattr(daemon, "run_findings_pipeline", fail_one_findings)
            scanner.scan_once()
        assert not (affected & ready())  # incomplete scan cannot clear previous restrictions
        with monkeypatch.context() as fault:
            fault.setattr(daemon, "link_subagent_hierarchy",
                          MagicMock(side_effect=sqlite3.OperationalError("synthetic link failure")))
            report = scanner.scan_once_strict(["antigravity"])
        assert not report["ok"]
        assert any(failure["code"] == "link_failed" for failure in report["failures"])
        assert not (affected & ready())
        scanner.scan_once()
        assert affected | {sibling} <= ready()
    finally:
        conn.close()


@pytest.mark.parametrize("late_failure", ["conflicting_full", "metadata_unavailable", "stat_denied"])
def test_antigravity_scan_rechecks_earlier_ownership_before_resolving_holds(
    index_setup, monkeypatch, late_failure,
):
    """A later project cannot invalidate earlier proof just before hold clearance."""
    from clawjournal.parsing import parser
    from clawjournal.workbench import daemon, index

    home = index_setup / "antigravity"
    home.mkdir()
    monkeypatch.setattr(parser, "ANTIGRAVITY_DIR", home)
    monkeypatch.setattr(parser, "_ANTIGRAVITY_PROJECT_INDEX", {})
    monkeypatch.setattr(daemon, "run_findings_pipeline", lambda *args, **kwargs: None)
    root = "11111111-2222-4333-8444-555555555555"
    child = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    grandchild = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
    private = "cccccccc-dddd-4eee-8fff-111111111111"
    sibling = "dddddddd-eeee-4fff-8111-222222222222"
    affected = {root, child, grandchild}
    with sqlite3.connect(home / "conversation_summaries.db") as db:
        db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, workspace_uris TEXT, parent_conversation_id TEXT)")
        db.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?)", [
            (sid, json.dumps([f"file:///workspace/{project}"]), parent)
            for sid, project, parent in ((root, "public", None), (child, "public", root),
                (grandchild, "public", child), (private, "private", None), (sibling, "zzzz", None))
        ])

    def step(number, source, kind, text):
        return {"step_index": number, "source": source, "type": kind,
                "status": "DONE", "created_at": "2026-01-01T00:00:00Z", "content": text}

    def write(sid, name, rows):
        path = home / "brain" / sid / ".system_generated" / "logs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    safe_turn = [step(0, "USER_EXPLICIT", "USER_INPUT", "<USER_REQUEST>Read fictional mineral</USER_REQUEST>"),
                 step(1, "MODEL", "PLANNER_RESPONSE", "Fictional response")]
    for sid in affected | {private, sibling}:
        write(sid, "transcript_full.jsonl", safe_turn)

    def conflict():
        full = write(root, "transcript_full.jsonl", [
            step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={private} content=Read quartz\n</SYSTEM_MESSAGE>"),
            step(1, "MODEL", "PLANNER_RESPONSE", "Conflicting ancestor"),
        ])
        with full.open("a", encoding="utf-8") as stream:
            stream.write("{broken\n")
        write(root, "transcript.jsonl", safe_turn)

    def ready(conn):
        return {row["session_id"] for row in index.get_share_ready_stats(
            conn, include_unapproved=True, excluded_projects=["antigravity:private"],
        )["sessions"]}

    scanner = Scanner(source_filter="antigravity")
    assert scanner.scan_once_strict(["antigravity"])["ok"]
    with open_index() as conn:
        assert affected | {sibling} <= ready(conn)
        for sid in affected:
            index.update_session(conn, sid, status="approved")
        previous = {sid: index.get_session_detail(conn, sid) for sid in affected}
        previous_blobs = {sid: Path(row["blob_path"]).read_bytes() for sid, row in previous.items()}
    conflict()
    assert scanner.scan_once_strict(["antigravity"])["ok"]
    with open_index() as conn:
        assert not (affected & ready(conn))
        assert sibling in ready(conn)

    full = write(root, "transcript_full.jsonl", safe_turn)
    parse = daemon.parse_project_sessions
    original_stat = Path.stat
    original_summaries = parser._load_antigravity_summaries
    visited = []
    changed = False

    def deny_stat(path, *args, **kwargs):
        if changed and path == full:
            raise PermissionError("synthetic late full stat denial")
        return original_stat(path, *args, **kwargs)

    def deny_metadata():
        if changed:
            raise PermissionError("synthetic late metadata denial")
        return original_summaries()

    def mutate_after_earlier_projects(project, *args, **kwargs):
        nonlocal changed
        if project.endswith("/zzzz"):
            assert "/workspace/public" in visited
            if late_failure == "conflicting_full":
                conflict()
                changed = True
        rows = parse(project, *args, **kwargs)
        visited.append(project)
        if project.endswith("/zzzz") and late_failure != "conflicting_full":
            changed = True
        return rows

    with monkeypatch.context() as fault:
        fault.setattr(daemon, "parse_project_sessions", mutate_after_earlier_projects)
        if late_failure == "stat_denied":
            fault.setattr(Path, "stat", deny_stat)
        elif late_failure == "metadata_unavailable":
            fault.setattr(parser, "_load_antigravity_summaries", deny_metadata)
        scanner.scan_once_strict(["antigravity"])
    assert changed and visited[-1] == "/workspace/zzzz"
    with open_index() as conn:
        assert not (affected & ready(conn))
        assert {row["session_id"] for row in index.antigravity_ownership_blockers(conn, affected)} == affected
        assert (sibling in ready(conn)) == (late_failure != "metadata_unavailable")
        with pytest.raises(index.RevisionConflictError):
            index.create_share(conn, sorted(affected))
        for sid in affected:
            current = index.get_session_detail(conn, sid)
            assert current["content_revision"] == previous[sid]["content_revision"]
            assert current["review_status"] == previous[sid]["review_status"]
            assert Path(current["blob_path"]).read_bytes() == previous_blobs[sid]

    write(root, "transcript_full.jsonl", safe_turn)
    assert scanner.scan_once_strict(["antigravity"])["ok"]
    with open_index() as conn:
        assert affected | {sibling} <= ready(conn)


@pytest.fixture
def mutable_antigravity_draft(index_setup, monkeypatch):
    from clawjournal.workbench import daemon, index

    _mock_trufflehog_clean(monkeypatch)
    monkeypatch.setattr(daemon, "_HOSTED_SHARE_URL", "https://hosted.example.test/share")
    monkeypatch.setattr(daemon, "_hosted_capabilities_cache", None)
    monkeypatch.setattr(daemon, "load_config", lambda: _share_config())
    monkeypatch.setattr(daemon, "_clear_stored_upload_token", lambda: None)
    monkeypatch.setattr(daemon, "_ensure_self_hosted_upload_credentials", lambda: ("fixture@example.invalid", "fixture-token"))
    conn = open_index()
    sid = "synthetic-compact-draft"
    row = {
        "session_id": sid, "project": "antigravity:public", "source": "antigravity",
        "project_memberships": ["antigravity:public"], "model": "antigravity-model",
        "raw_source_path": "/workspace/.system_generated/logs/transcript.jsonl",
        "_antigravity_compact_ownership_verified": True,
        "start_time": "2026-01-01T00:00:00Z", "end_time": "2026-01-01T00:01:00Z",
        "messages": [{"role": "user", "content": "Read a fictional fixture"},
                     {"role": "assistant", "content": "Fictional compact answer"}],
        "stats": {"user_messages": 1, "assistant_messages": 1},
    }
    index.upsert_sessions(conn, [row])
    set_hold_state(conn, sid, "released", changed_by="user")
    share_id = index.create_share(conn, [sid])  # legacy, no linked review snapshot
    settings = {"custom_strings": [], "extra_usernames": [], "excluded_projects": [],
        "blocked_domains": [], "allowlist_entries": [], "source_filter": "antigravity",
        "ai_pii_review_enabled": False}
    export_dir, manifest, error = daemon._prepare_share_export_for_upload(
        conn, share_id, index.get_share(conn, share_id), settings, reuse_finalized=True,
        ai_pii_review_enabled=False,
    )
    assert error is None and manifest["session_count"] == 1
    assert index.get_session_detail(conn, sid)["_antigravity_compact_ownership_verified"] is True
    try:
        yield conn, sid, share_id, settings, export_dir
    finally:
        conn.close()


def _widen_compact_draft_scope(conn, session_id):
    conn.execute("UPDATE sessions SET project_memberships = ? WHERE session_id = ?",
                 (json.dumps(["antigravity:public", "antigravity:private"]), session_id))
    conn.commit()


@pytest.mark.parametrize("change", ["before_first_batch", "between_batches", "unchanged"])
def test_antigravity_ownership_checked_before_each_ai_batch(
    mutable_antigravity_draft, monkeypatch, change,
):
    from clawjournal.redaction import pii
    from clawjournal.workbench import daemon, index

    conn, sid, share_id, settings, _ = mutable_antigravity_draft
    requests = []
    caller_gate = MagicMock()

    def progress(stage):
        if stage == "pii_review" and change == "before_first_batch":
            with closing(open_index()) as other:
                index.mark_antigravity_ownership_unresolved(other, [sid])

    def provider(cwd, **kwargs):
        requests.append((cwd / "texts_to_review.jsonl").read_text(encoding="utf-8"))
        if len(requests) == 1 and change == "between_batches":
            # A new, verified workspace changes scope without editing messages.
            with closing(open_index()) as other:
                row = index.read_blob(sid)
                row["project_memberships"].append("antigravity:additional")
                index.upsert_sessions(other, [row])
        return SimpleNamespace(stdout="[]")

    # Restore the hybrid reviewer mocked by index_setup, stubbing only its
    # provider and batch size so the real per-call control path runs.
    monkeypatch.setattr(pii, "review_session_pii_hybrid", review_session_pii_hybrid)
    monkeypatch.setattr(pii, "_split_into_batches", lambda items: [items[:1], items[1:]])
    monkeypatch.setattr(pii, "resolve_backend", lambda _: "codex")
    monkeypatch.setattr(pii, "run_default_agent_task", provider)
    _, _, error = daemon._prepare_share_export_for_upload(
        conn, share_id, index.get_share(conn, share_id), settings,
        ai_pii_review_enabled=True, progress=progress,
        before_ai_call=None if change == "before_first_batch" else caller_gate,
    )
    if change == "unchanged":
        assert not error and len(requests) == caller_gate.call_count == 2
    else:
        assert len(requests) == (0 if change == "before_first_batch" else 1)
        assert error["status"] == 409
        assert error["block_reason"] == "antigravity-ownership-unverified"
        assert error["blocked_sessions"][0]["session_id"] == sid


def test_antigravity_mutable_cache_rechecks_legacy_compact_ownership(mutable_antigravity_draft):
    from clawjournal.workbench import daemon, index

    conn, sid, share_id, settings, export_dir = mutable_antigravity_draft
    original_bytes = (export_dir / "sessions.jsonl").read_bytes()
    _widen_compact_draft_scope(conn, sid)
    assert not index.get_session_detail(conn, sid).get("_antigravity_compact_ownership_verified")
    _, _, error = daemon._prepare_share_export_for_upload(
        conn, share_id, index.get_share(conn, share_id), settings, reuse_finalized=True,
        ai_pii_review_enabled=False,
    )
    assert error and error["status"] == 409
    assert error["block_reason"] == "antigravity-ownership-unverified"
    assert (export_dir / "sessions.jsonl").read_bytes() == original_bytes


@pytest.mark.parametrize("route", ["legacy", "hosted"])
def test_antigravity_manual_egress_rechecks_ownership_after_packaging(mutable_antigravity_draft, monkeypatch, route):
    from clawjournal.workbench import daemon

    conn, sid, share_id, settings, _ = mutable_antigravity_draft
    original_build = daemon._build_multipart_body
    def mutate_after_body(*args, **kwargs):
        body = original_build(*args, **kwargs)
        _widen_compact_draft_scope(conn, sid)
        return body
    monkeypatch.setattr(daemon, "_build_multipart_body", mutate_after_body)
    sent = []
    base_open = _mock_urlopen_factory()
    def capture(req, **kwargs):
        if req.full_url.endswith("/upload") or req.full_url.endswith("/api/submissions"):
            sent.append(req.method)
            response = MagicMock()
            response.__enter__.return_value.read.return_value = b'{"receipt_id":"fictional-receipt"}'
            return response
        return base_open(req, **kwargs)
    monkeypatch.setattr(daemon.urllib.request, "urlopen", capture)
    if route == "legacy":
        result = daemon.upload_share_to_self_hosted_ingest(conn, share_id, source_filter="antigravity")
    else:
        result = daemon.submit_share_to_hosted(conn, share_id,
            accept_terms=True, ownership_certification=True, consent_version="consent-v1",
            retention_policy_version="retention-v1", settings=settings, ai_pii_review_enabled=False)
    assert result.get("status") == 409
    assert result.get("block_reason") == "antigravity-ownership-unverified"
    assert not sent


@pytest.mark.parametrize("remove_scope_binding", [True, False])
def test_antigravity_mutable_cache_checks_scope_binding(mutable_antigravity_draft, monkeypatch, remove_scope_binding):
    from clawjournal.workbench import daemon, index

    conn, sid, share_id, settings, export_dir = mutable_antigravity_draft
    manifest_path = export_dir / "manifest.json"
    if remove_scope_binding:
        manifest = json.loads(manifest_path.read_text())
        manifest.pop("antigravity_ownership_scope_digests", None)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    original_export = daemon.export_share_to_disk
    rebuilds = []
    def record_export(*args, **kwargs):
        rebuilds.append(True)
        return original_export(*args, **kwargs)
    monkeypatch.setattr(daemon, "export_share_to_disk", record_export)
    _, manifest, error = daemon._prepare_share_export_for_upload(
        conn, share_id, index.get_share(conn, share_id), settings, reuse_finalized=True,
        ai_pii_review_enabled=False,
    )
    assert error is None
    assert bool(rebuilds) == remove_scope_binding
    assert set(manifest["antigravity_ownership_scope_digests"]) == {sid}
    transport = json.loads(daemon._transport_manifest_bytes(manifest_path))
    assert "antigravity_ownership_scope_digests" not in transport


def test_antigravity_hosted_lineage_rechecks_ownership_after_capabilities(mutable_antigravity_draft, monkeypatch):
    from clawjournal.workbench import daemon

    conn, sid, share_id, settings, _ = mutable_antigravity_draft
    def capabilities_then_mutate():
        _widen_compact_draft_scope(conn, sid)
        return {"submissions_open": True, "manual_lineage_preflight_url": "/api/manual-lineage-preflight"}
    monkeypatch.setattr(daemon, "_fetch_hosted_share_capabilities", capabilities_then_mutate)
    monkeypatch.setattr(daemon, "_ensure_hosted_upload_token", lambda: ("fixture@example.invalid", "fixture-token"))
    sent = []
    def capture(*args, **kwargs):
        sent.append(True)
        raise RuntimeError("unexpected synthetic metadata egress")
    monkeypatch.setattr(daemon, "_json_request", capture)
    result = daemon.submit_share_to_hosted(conn, share_id,
        accept_terms=True, ownership_certification=True, consent_version="consent-v1",
        retention_policy_version="retention-v1", settings=settings, ai_pii_review_enabled=False)
    assert result.get("status") == 409
    assert result.get("block_reason") == "antigravity-ownership-unverified"
    assert not sent


@pytest.mark.parametrize("reuse", [True, False])
def test_antigravity_proven_draft_drift_requires_review(mutable_antigravity_draft, reuse):
    from clawjournal.workbench import daemon, index

    conn, sid, share_id, settings, directory = mutable_antigravity_draft
    manifest = (directory / "manifest.json").read_bytes()
    previous = index.get_session_detail(conn, sid)
    row = index._read_blob_for_revision(sid, previous["blob_path"])
    row["project_memberships"].append("antigravity:additional")
    index.upsert_sessions(conn, [row])
    assert index.get_session_detail(conn, sid)["content_revision"] == previous["content_revision"]
    assert not index.antigravity_ownership_blockers(conn, [sid])
    _, _, error = daemon._prepare_share_export_for_upload(
        conn, share_id, index.get_share(conn, share_id), settings, reuse_finalized=reuse,
    )
    assert error["status"] == 409
    assert error["block_reason"] == "antigravity-ownership-unverified"
    assert (directory / "manifest.json").read_bytes() == manifest


def test_antigravity_mutable_cache_requires_live_linked_review(mutable_antigravity_draft):
    from clawjournal.workbench import daemon, index, review_snapshots

    conn, sid, _, settings, _ = mutable_antigravity_draft
    saved = review_snapshots.save_review_snapshot(conn, index.get_session_detail(conn, sid))
    draft = index.create_share(conn, [sid], review_snapshot_ids={sid: saved})

    def package():
        return daemon._prepare_share_export_for_upload(
            conn, draft, index.get_share(conn, draft), settings, reuse_finalized=True,
        )

    directory, _, error = package()
    assert error is None
    previous = (directory / "manifest.json").read_bytes()
    review_snapshots.clear_review_cache(conn, include_linked=True)
    _, _, error = package()
    assert error["status"] == 409 and error["block_reason"] == "revision_conflict"
    assert (directory / "manifest.json").read_bytes() == previous


@pytest.mark.parametrize("handler", ["_handle_get_share", "_handle_preview_share"])
def test_antigravity_stale_draft_not_previewed(mutable_antigravity_draft, monkeypatch, handler):
    from clawjournal.workbench import daemon, index

    conn, sid, share_id, _, _ = mutable_antigravity_draft
    index.mark_antigravity_ownership_unresolved(conn, {sid})
    response = MagicMock()
    monkeypatch.setattr(daemon, "_json_response", response)
    monkeypatch.setattr(daemon, "_finalized_share_zip", lambda *_: pytest.fail("ZIP reused"))
    getattr(daemon.WorkbenchHandler, handler)(object(), share_id)
    response.assert_called_once()
    assert response.call_args.args[2] == 409
    assert response.call_args.args[1]["block_reason"] == "antigravity-ownership-unverified"


@pytest.mark.parametrize("change", ["excluded", "held", "new_scope_without_lineage"])
def test_antigravity_capability_race_stops_before_metadata_or_zip(
    mutable_antigravity_draft, monkeypatch, change,
):
    from clawjournal.workbench import daemon, index

    conn, sid, share_id, settings, _ = mutable_antigravity_draft

    def capabilities():
        if change == "excluded":
            monkeypatch.setattr(daemon, "load_config", lambda: _share_config(excluded_projects=["antigravity:public"]))
        elif change == "held":
            index.set_hold_state(conn, sid, "pending_review", changed_by="user")
        else:
            original = index.get_session_detail(conn, sid)
            row = index._read_blob_for_revision(sid, original["blob_path"])
            row["project_memberships"].append("antigravity:additional")
            index.upsert_sessions(conn, [row])
            return {"submissions_open": True}
        return {"submissions_open": True, "manual_lineage_preflight_url": "/api/manual-lineage-preflight"}

    monkeypatch.setattr(daemon, "_fetch_hosted_share_capabilities", capabilities)
    monkeypatch.setattr(daemon, "_ensure_hosted_upload_token", lambda: ("user@example.invalid", "fake"))
    monkeypatch.setattr(daemon, "_json_request", lambda *a, **kw: pytest.fail("unexpected metadata"))
    monkeypatch.setattr(daemon.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected upload"))
    result = daemon.submit_share_to_hosted(
        conn, share_id, accept_terms=True, ownership_certification=True,
        consent_version="consent-v1", retention_policy_version="retention-v1",
        settings=settings, ai_pii_review_enabled=False,
    )
    assert result["status"] == 409
