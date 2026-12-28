"""Fallback regressions based on the synthetic Phase 2 Antigravity captures."""

import json
import sqlite3
from pathlib import Path

import pytest

from clawjournal.parsing import parser
from clawjournal.parsing.parser import discover_projects, parse_project_sessions


PUBLIC = "/workspace/public"
PRIVATE = "/workspace/private"
SESSION = "11111111-2222-4333-8444-555555555555"
PARENT = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
SAFE = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
CHILD = "cccccccc-dddd-4eee-8fff-000000000000"
GRANDCHILD = "dddddddd-eeee-4fff-8000-111111111111"


@pytest.fixture
def antigravity_home(tmp_path, monkeypatch):
    home = tmp_path / "antigravity-cli"
    home.mkdir()
    monkeypatch.setattr(parser, "ANTIGRAVITY_DIR", home)
    monkeypatch.setattr(parser, "_ANTIGRAVITY_PROJECT_INDEX", {})
    with sqlite3.connect(home / "conversation_summaries.db") as conn:
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, "
            "workspace_uris TEXT, parent_conversation_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            [(SESSION, json.dumps([f"file://{PUBLIC}"]), None),
             (PARENT, json.dumps([f"file://{PRIVATE}"]), None)],
        )
    return home


def _step(index, source, kind, content):
    return {
        "step_index": index,
        "source": source,
        "type": kind,
        "status": "DONE",
        "created_at": "2026-11-07T15:53:32Z",
        "content": content,
    }


def _turn(prompt, response):
    return [
        _step(0, "USER_EXPLICIT", "USER_INPUT", f"<USER_REQUEST>{prompt}</USER_REQUEST>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", response),
    ]


def _transcript(home, name, steps, *, session=SESSION):
    path = home / "brain" / session / ".system_generated" / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(step) + "\n" for step in steps), encoding="utf-8")
    return path


def _sessions(anonymizer):
    return [
        row
        for project in discover_projects(source_filter="antigravity")
        for row in parse_project_sessions(project["dir_name"], anonymizer, source="antigravity")
    ]


@pytest.fixture
def fallback_index(tmp_path, monkeypatch):
    from contextlib import closing
    from clawjournal.workbench import index

    monkeypatch.setattr(index, "INDEX_DB", tmp_path / "index.db")
    monkeypatch.setattr(index, "BLOBS_DIR", tmp_path / "blobs")
    monkeypatch.setattr(index, "CONFIG_DIR", tmp_path / "state")
    with closing(index.open_index()) as conn:
        yield conn


def _set_summary_parent(home, session, parent):
    with sqlite3.connect(home / "conversation_summaries.db") as conn:
        conn.execute(
            "UPDATE conversation_summaries SET parent_conversation_id=? WHERE conversation_id=?",
            (parent, session),
        )


def _deny_full_access(monkeypatch, full, method):
    original = getattr(Path, method)

    def deny(path, *args, **kwargs):
        if path == full:
            raise PermissionError(f"synthetic full transcript {method} denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, deny)


def _add_descendant(home, sid, parent):
    with sqlite3.connect(home / "conversation_summaries.db") as conn:
        conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                     (sid, json.dumps([f"file://{PUBLIC}"]), parent))
    _transcript(home, "transcript_full.jsonl", _turn("Descendant prompt", "Descendant answer"), session=sid)


def _add_safe_root(home):
    with sqlite3.connect(home / "conversation_summaries.db") as conn:
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            (SAFE, json.dumps(["file:///workspace/allowed"]), None),
        )
    _transcript(home, "transcript_full.jsonl", _turn("Read a public fixture", "Safe answer."), session=SAFE)


@pytest.mark.parametrize("damage", ["unreadable", "stat-denied", "missing", "empty", "malformed", "no-messages"])
def test_fresh_import_cannot_share_a_stale_compact_child(
    antigravity_home, mock_anonymizer, fallback_index, monkeypatch, damage,
):
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    full = _transcript(antigravity_home, "transcript_full.jsonl", [
        _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", "Private child answer."),
    ])
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Stale compact canary."))
    if damage in {"unreadable", "stat-denied"}:
        _deny_full_access(monkeypatch, full, "stat" if damage == "stat-denied" else "open")
    elif damage == "missing":
        full.unlink()
    elif damage == "empty":
        full.write_bytes(b"")
    elif damage == "malformed":
        full.write_bytes(b"{corrupted\n")
    else:
        full.write_text(json.dumps(_step(0, "SYSTEM", "CHECKPOINT", "checkpoint")) + "\n")

    assert fallback_index.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    rows = _sessions(mock_anonymizer)
    from clawjournal.cli import _local_export_sessions
    # The unconfirmed compact candidate remains locally inspectable, with its
    # actual transcript provenance. It must never reach a plain export either.
    candidate = next(row for row in rows if row["session_id"] == SESSION)
    assert candidate["raw_source_path"].endswith("transcript.jsonl")
    if damage in {"unreadable", "stat-denied"}:
        assert candidate["_antigravity_full_log_unreadable"] is True
    else:
        assert "_antigravity_full_log_unreadable" not in candidate
    plain_rows = list(_local_export_sessions(rows, None))
    assert SESSION not in {row["session_id"] for row in plain_rows}
    assert all("_antigravity_ownership_unconfirmed" not in row for row in plain_rows)
    index.upsert_sessions(fallback_index, rows)
    share_id = index.create_share(fallback_index, [SESSION, PARENT, SAFE])
    export_dir, manifest = index.export_share_to_disk(
        fallback_index, share_id, index.get_share(fallback_index, share_id),
        excluded_projects=["antigravity:private"],
    )
    assert {row["session_id"] for row in manifest["sessions"]} == {SAFE}
    payload = (export_dir / "sessions.jsonl").read_text()
    assert "Stale compact canary" not in payload
    ready = index.get_share_ready_stats(fallback_index, include_unapproved=True)
    assert SESSION not in {row["session_id"] for row in ready["sessions"]}


def test_compact_recovery_with_independent_summary_parent_enforces_share_exclusion(
    antigravity_home, mock_anonymizer, fallback_index,
):
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Recovered child canary."))
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    detail = index.get_session_detail(fallback_index, SESSION)
    assert detail["raw_source_path"] == str(compact)
    assert set(detail["project_memberships"]) == {"antigravity:public", "antigravity:private"}
    share_id = index.create_share(fallback_index, [SESSION, SAFE])
    export_dir, manifest = index.export_share_to_disk(
        fallback_index, share_id, index.get_share(fallback_index, share_id),
        excluded_projects=["antigravity:private"],
    )
    assert {row["session_id"] for row in manifest["sessions"]} == {SAFE}
    assert "Recovered child canary" not in (export_dir / "sessions.jsonl").read_text()


def test_fresh_compact_with_established_public_ancestry_can_be_shared(
    antigravity_home, mock_anonymizer, fallback_index,
):
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Recovered public answer."))
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    detail = index.get_session_detail(fallback_index, SESSION)
    assert detail["raw_source_path"] == str(compact)
    assert set(detail["project_memberships"]) == {"antigravity:public", "antigravity:allowed"}
    assert "_antigravity_ownership_unconfirmed" not in detail
    assert detail["_antigravity_compact_ownership_verified"] is True
    share_id = index.create_share(fallback_index, [SESSION], expected_revisions={
        SESSION: index.compute_content_revision(detail),
    })
    export_dir, manifest = index.export_share_to_disk(
        fallback_index, share_id, index.get_share(fallback_index, share_id),
        excluded_projects=["antigravity:private"],
    )
    assert {row["session_id"] for row in manifest["sessions"]} == {SESSION}
    assert manifest["antigravity_ownership_verified"] is True
    payload = json.loads((export_dir / "sessions.jsonl").read_text())
    assert payload["session_id"] == SESSION
    assert "_antigravity_ownership_unconfirmed" not in payload
    assert "_antigravity_compact_ownership_verified" not in payload


def test_legacy_compact_row_cannot_create_new_share_without_independent_ownership(
    antigravity_home, mock_anonymizer, fallback_index, monkeypatch,
):
    from clawjournal.workbench import index, review_snapshots

    _add_safe_root(antigravity_home)
    # Establish the future parent's workspace from the initial import, so
    # later lineage confirmation does not discard any historical workspace.
    with sqlite3.connect(antigravity_home / "conversation_summaries.db") as conn:
        conn.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                     (json.dumps([f"file://{PUBLIC}"]), SAFE))
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Legacy compact canary."))
    rows = _sessions(mock_anonymizer)
    legacy = next(row for row in rows if row["session_id"] == SESSION)
    # The prior implementation wrote this exact shape without independently
    # establishing ownership. Keep the historical row and its review intact.
    legacy.pop("_antigravity_ownership_unconfirmed", None)
    index.upsert_sessions(fallback_index, rows)
    index.update_session(fallback_index, SESSION, status="approved")
    before = dict(fallback_index.execute("SELECT * FROM sessions WHERE session_id=?", (SESSION,)).fetchone())
    blob = Path(before["blob_path"])
    original = blob.read_bytes()
    deferred = set()
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer), deferred_session_ids=deferred)
    assert deferred == {SESSION}
    assert blob.read_bytes() == original
    ready = index.get_share_ready_stats(fallback_index, include_unapproved=True)
    assert SESSION not in {row["session_id"] for row in ready["sessions"]}
    old_snapshot = review_snapshots.save_review_snapshot(fallback_index, index.get_session_detail(fallback_index, SESSION))
    with pytest.raises(index.RevisionConflictError):
        index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: old_snapshot})
    # Simulate a legacy share created before ownership was checked at creation.
    with monkeypatch.context() as legacy_creation:
        legacy_creation.setattr(index, "antigravity_ownership_blockers", lambda *_a, **_kw: [])
        share_id = index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: old_snapshot})
    export_dir, manifest = index.export_share_to_disk(
        fallback_index, share_id, index.get_share(fallback_index, share_id),
        excluded_projects=["antigravity:private"],
    )
    assert manifest["block_reason"] == "revision_conflict"
    assert "ownership is unresolved" in manifest["blocked_sessions"][0]["reason"]
    payload = export_dir / "sessions.jsonl"
    assert not payload.exists() or "Legacy compact canary" not in payload.read_text()
    assert blob.read_bytes() == original

    # Independently confirm the parent with the same project membership and
    # identical messages. The old reviewed snapshot still lacks ownership
    # proof and cannot silently acquire it from the newly indexed blob.
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    outcome = parser.AntigravityScanOutcome()
    rescanned = _sessions_with_outcome(mock_anonymizer, outcome)
    revalidated = set()
    index.upsert_sessions(
        fallback_index, rescanned, ownership_verified_ids=outcome.verified_ids,
        revalidated_session_ids=revalidated,
    )
    index.resolve_antigravity_ownership(
        fallback_index, revalidated, unresolved_session_ids=outcome.unresolved_ids,
    )
    confirmed = index.get_session_detail(fallback_index, SESSION)
    assert confirmed["content_revision"] == before["content_revision"]
    assert confirmed["review_status"] == "approved"
    assert confirmed["_antigravity_compact_ownership_verified"] is True
    _, stale = index.export_share_to_disk(fallback_index, share_id, index.get_share(fallback_index, share_id))
    assert stale["block_reason"] == "revision_conflict"
    assert "parent changed" in stale["blocked_sessions"][0]["reason"]
    new_snapshot = review_snapshots.save_review_snapshot(fallback_index, confirmed)
    new_share = index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: new_snapshot})
    _, valid = index.export_share_to_disk(fallback_index, new_share, index.get_share(fallback_index, new_share))
    assert not valid.get("blocked")
    assert {row["session_id"] for row in valid["sessions"]} == {SESSION}


@pytest.mark.parametrize("verified,rescanned", [(False, False), (False, True), (True, False)])
def test_hosted_lineage_preflight_requires_verified_compact_ownership(
    antigravity_home, mock_anonymizer, fallback_index, monkeypatch, verified, rescanned,
):
    """Even the hosted revision-identity claim requires independently established scope."""
    from clawjournal.workbench import daemon, index, review_snapshots

    _add_safe_root(antigravity_home)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Synthetic compact answer"))
    if verified:
        _set_summary_parent(antigravity_home, SESSION, SAFE)
    rows = _sessions(mock_anonymizer)
    compact = next(row for row in rows if row["session_id"] == SESSION)
    if not verified:
        # A previously indexed compact trace lacks the new ownership proof.
        compact.pop("_antigravity_ownership_unconfirmed", None)
    index.upsert_sessions(fallback_index, rows)
    index.update_session(fallback_index, SESSION, status="approved")
    detail = index.get_session_detail(fallback_index, SESSION)
    assert bool(detail.get("_antigravity_compact_ownership_verified")) is verified
    snapshot = review_snapshots.save_review_snapshot(fallback_index, detail)
    if verified:
        share_id = index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: snapshot})
    else:
        # Exercise the hosted preflight against a share from the old client.
        with pytest.raises(index.RevisionConflictError):
            index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: snapshot})
        with monkeypatch.context() as legacy_creation:
            legacy_creation.setattr(index, "antigravity_ownership_blockers", lambda *_a, **_kw: [])
            share_id = index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: snapshot})
    if rescanned:
        # Current metadata can establish ownership without changing prompt or
        # response bytes. The earlier reviewed snapshot remains unverified.
        with sqlite3.connect(antigravity_home / "conversation_summaries.db") as conn:
            conn.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                         (json.dumps([f"file://{PUBLIC}"]), SAFE))
        _set_summary_parent(antigravity_home, SESSION, SAFE)
        index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
        current = index.get_session_detail(fallback_index, SESSION)
        assert current["_antigravity_compact_ownership_verified"] is True
        assert current["content_revision"] == detail["content_revision"]
    settings = index.get_effective_share_settings(fallback_index, {
        "source": "antigravity", "projects_confirmed": True,
        "excluded_projects": ["antigravity:private"], "ai_pii_review_enabled": False,
    })

    requests = []
    credential_calls = []

    def fake_token():
        credential_calls.append(True)
        return "fixture@example.invalid", "synthetic-token"

    monkeypatch.setattr(daemon, "_ensure_hosted_upload_token", fake_token)
    monkeypatch.setattr(daemon, "_hosted_api_base", lambda: "https://fixture.invalid")
    monkeypatch.setattr(daemon, "_fetch_hosted_share_capabilities", lambda: {
        "submissions_open": True, "manual_lineage_preflight_url": "/lineage/preflight",
    })

    def fake_request(url, *, method, payload, timeout):
        assert url == "https://fixture.invalid/lineage/preflight"
        assert method == "POST"
        requests.append(payload["sessions"])
        # Deliberately stop after the mock claim, never prepare or upload a ZIP.
        return {"sessions": [{"session_id": SESSION, "status": "stale_revision"}]}

    monkeypatch.setattr(daemon, "_json_request", fake_request)
    monkeypatch.setattr(daemon.urllib.request, "urlopen", lambda *_a, **_kw: pytest.fail("Real HTTP forbidden"))
    result = daemon.submit_share_to_hosted(
        fallback_index, share_id, accept_terms=True, ownership_certification=True,
        consent_version="synthetic-consent", retention_policy_version="synthetic-retention",
        settings=settings,
    )
    assert result["status"] == 409
    if verified:
        assert credential_calls == [True]
        assert requests == [[{"session_id": SESSION, "revision_hash": detail["content_revision"],
                              "replaces_revision_hash": None}]]
    else:
        assert credential_calls == []
        assert requests == []
        assert result["block_reason"] == "antigravity-ownership-unverified"


def test_changed_summary_parent_between_discovery_and_parse_defers_compact(
    antigravity_home, mock_anonymizer,
):
    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Stale compact canary."))
    discover_projects(source_filter="antigravity")
    _set_summary_parent(antigravity_home, SESSION, PARENT)
    assert parse_project_sessions(PUBLIC, mock_anonymizer, source="antigravity") == []


def test_changed_ancestor_transcript_between_discovery_and_parse_defers_compact(
    antigravity_home, mock_anonymizer,
):
    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Stale compact canary."))
    discover_projects(source_filter="antigravity")
    _transcript(antigravity_home, "transcript_full.jsonl", [
        _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", "Private ancestor answer."),
    ], session=SAFE)
    assert parse_project_sessions(PUBLIC, mock_anonymizer, source="antigravity") == []


@pytest.mark.parametrize("conflict", ["missing-parent", "different-parent", "compact-ancestor"])
def test_fresh_compact_with_unestablished_ancestry_cannot_enter_share(
    antigravity_home, mock_anonymizer, fallback_index, conflict,
):
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    steps = _turn("Public root", "Stale compact canary.")
    if conflict == "missing-parent":
        _set_summary_parent(antigravity_home, SESSION, "cccccccc-dddd-4eee-8fff-000000000000")
    elif conflict == "different-parent":
        steps = [
            _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
            _step(1, "MODEL", "PLANNER_RESPONSE", "Stale compact canary."),
        ]
    else:
        _transcript(antigravity_home, "transcript_full.jsonl", [], session=SAFE).write_bytes(b"{corrupted\n")
        _transcript(antigravity_home, "transcript.jsonl", _turn("Public ancestor", "Stale ancestor."), session=SAFE)
    _transcript(antigravity_home, "transcript.jsonl", steps)

    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    assert index.get_session_detail(fallback_index, SESSION) is None


@pytest.mark.parametrize("damage", ["malformed", "whitespace", "no-messages", "invalid-utf8"])
def test_nonempty_unusable_full_recovers_compact(antigravity_home, mock_anonymizer, damage):
    full = _transcript(antigravity_home, "transcript_full.jsonl", [])
    broken = {
        "malformed": b"{not-json:synthetic-corruption}\n",
        "whitespace": b"  \n",
        "no-messages": (json.dumps(_step(0, "SYSTEM", "CHECKPOINT", "checkpoint")) + "\n").encode(),
        "invalid-utf8": b"{\xff\n",
    }[damage]
    full.write_bytes(broken)
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Read quartz", "Quartz is 7."))

    rows = _sessions(mock_anonymizer)
    assert len(rows) == 1
    assert rows[0]["session_id"] == SESSION
    assert rows[0]["raw_source_path"] == str(compact)
    assert rows[0]["project_memberships"] == ["antigravity:public"]
    assert rows[0]["messages"][-1]["content"] == "Quartz is 7."
    assert full.read_bytes() == broken


def test_unreadable_full_recovers_compact(antigravity_home, mock_anonymizer, monkeypatch):
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Read quartz", "full"))
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Read quartz", "compact"))
    open_file = Path.open

    def deny_full(path, *args, **kwargs):
        if path == full:
            raise PermissionError("synthetic unreadable full transcript")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_full)
    rows = _sessions(mock_anonymizer)
    assert [row["session_id"] for row in rows] == [SESSION]
    assert rows[0]["raw_source_path"] == str(compact)
    assert rows[0]["messages"][-1]["content"] == "compact"


def test_partial_full_recovers_complete_compact(antigravity_home, mock_anonymizer):
    steps = _turn("Read quartz", "Quartz is 7.")
    full = _transcript(antigravity_home, "transcript_full.jsonl", steps[:1])
    with full.open("a", encoding="utf-8") as output:
        output.write("{broken response\n")
    compact = _transcript(antigravity_home, "transcript.jsonl", steps)

    rows = _sessions(mock_anonymizer)
    assert len(rows) == 1
    assert rows[0]["raw_source_path"] == str(compact)
    assert rows[0]["messages"][-1]["content"] == "Quartz is 7."


def test_stale_compact_does_not_replace_usable_full(antigravity_home, mock_anonymizer):
    steps = _turn("Read quartz", "Quartz is 7.")
    full = _transcript(antigravity_home, "transcript_full.jsonl", steps)
    with full.open("a", encoding="utf-8") as output:
        output.write("{incomplete next step\n")
    _transcript(antigravity_home, "transcript.jsonl", steps[:1])

    rows = _sessions(mock_anonymizer)
    assert len(rows) == 1
    assert rows[0]["raw_source_path"] == str(full)
    assert rows[0]["messages"][-1]["content"] == "Quartz is 7."


def test_compact_superset_with_conflicting_prompt_is_stale(antigravity_home, mock_anonymizer):
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Read quartz", "full")[:1])
    with full.open("a", encoding="utf-8") as output:
        output.write("{broken response\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Read granite", "compact"))

    rows = _sessions(mock_anonymizer)
    assert len(rows) == 1
    assert rows[0]["raw_source_path"] == str(full)
    assert rows[0]["messages"][0]["content"] == "Read quartz"


@pytest.mark.parametrize("alternate_model", ["gemini-4-neon-low", None])
def test_compact_superset_preserves_concrete_full_model(antigravity_home, mock_anonymizer, alternate_model):
    steps = _turn("Read quartz", "Quartz is 7.")
    steps[1]["model"] = "gemini-4-hydrogen-low"
    full = _transcript(antigravity_home, "transcript_full.jsonl", steps)
    with full.open("a", encoding="utf-8") as output:
        output.write("{broken step\n")
    alternate = [steps[0], {**steps[1], "model": alternate_model},
                 _step(2, "SYSTEM", "CHECKPOINT", "checkpoint")]
    _transcript(antigravity_home, "transcript.jsonl", alternate)

    rows = _sessions(mock_anonymizer)
    assert len(rows) == 1
    assert rows[0]["raw_source_path"] == str(full)
    assert rows[0]["model"] == "gemini-4-hydrogen-low"


def test_compact_child_retains_excluded_parent_membership(antigravity_home, mock_anonymizer):
    full = _transcript(antigravity_home, "transcript_full.jsonl", [])
    full.write_text("{not-json\n", encoding="utf-8")
    compact = _transcript(
        antigravity_home, "transcript.jsonl",
        [
            _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
            _step(1, "MODEL", "PLANNER_RESPONSE", "Quartz is 7."),
        ],
    )
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Parent reply"), session=PARENT)

    rows = {row["session_id"]: row for row in _sessions(mock_anonymizer)}
    assert rows[SESSION]["raw_source_path"] == str(compact)
    assert rows[SESSION]["parent_session_id"] == PARENT
    assert set(rows[SESSION]["project_memberships"]) == {"antigravity:public", "antigravity:private"}
    from clawjournal.workbench.index import session_matches_excluded_projects
    assert session_matches_excluded_projects(rows[SESSION], ["antigravity:private"])


def _conflicting_variants(home):
    """A full log that names a private parent beside a compact log that names none."""
    full = _transcript(
        home, "transcript_full.jsonl",
        [
            _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
            _step(1, "MODEL", "PLANNER_RESPONSE", "Quartz is 7."),
        ],
    )
    with full.open("a", encoding="utf-8") as output:
        output.write("{broken step\n")
    # This alternate log is inconsistent with the full log's recoverable ownership.
    _transcript(home, "transcript.jsonl", _turn("Public root", "Quartz is 7."))


def test_conflicting_inferred_parent_is_deferred(antigravity_home, mock_anonymizer, caplog):
    _add_safe_root(antigravity_home)
    _conflicting_variants(antigravity_home)
    rows = _sessions(mock_anonymizer)
    # A fallback must never drop the inferred private parent membership: the
    # inconsistent conversation is held back. It must not hide the others.
    assert [row["session_id"] for row in rows] == [SAFE]
    assert "_antigravity_ownership_unconfirmed" not in rows[0]
    assert f"Deferring Antigravity CLI conversation {SESSION}" in caplog.text
    assert "disagree on ownership" in caplog.text


def test_descendant_of_conflicting_conversation_is_held_back(
    antigravity_home, mock_anonymizer, fallback_index,
):
    from clawjournal.workbench import index

    child = "cccccccc-dddd-4eee-8fff-000000000000"
    _add_safe_root(antigravity_home)
    _conflicting_variants(antigravity_home)
    # The unread conversation's own parent is unknown in this scan, so a
    # subagent below it cannot establish which workspaces it belongs to.
    with sqlite3.connect(antigravity_home / "conversation_summaries.db") as conn:
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)", (child, json.dumps([]), SESSION),
        )
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Child prompt", "Child answer."), session=child)

    rows = {row["session_id"]: row for row in _sessions(mock_anonymizer)}
    assert set(rows) == {SAFE, child}
    assert rows[child]["_antigravity_ownership_unconfirmed"] == "ancestry"
    assert "_antigravity_ownership_unconfirmed" not in rows[SAFE]
    index.upsert_sessions(fallback_index, list(rows.values()))
    assert index.get_session_detail(fallback_index, child) is None
    assert index.get_session_detail(fallback_index, SAFE) is not None


def test_plain_upsert_restricts_only_observed_conflicting_ancestors(
    antigravity_home, mock_anonymizer, fallback_index,
):
    from clawjournal.cli import _local_export_sessions
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Original answer"))
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private root", "Private answer"), session=PARENT)
    _add_descendant(antigravity_home, CHILD, SESSION)
    _add_descendant(antigravity_home, GRANDCHILD, CHILD)
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))

    def ready():
        rows = index.get_share_ready_stats(fallback_index, include_unapproved=True)["sessions"]
        return {row["session_id"] for row in rows}

    assert ready() == {SESSION, CHILD, GRANDCHILD, SAFE, PARENT}
    _conflicting_variants(antigravity_home)
    rows = _sessions(mock_anonymizer)
    assert SESSION not in {row["session_id"] for row in rows}
    assert {row["session_id"] for row in _local_export_sessions(rows, None)} == {SAFE, PARENT}
    # Even a single surviving grandchild carries the observed root conflict.
    index.upsert_sessions(fallback_index, [row for row in rows if row["session_id"] == GRANDCHILD])
    assert ready() == {SAFE, PARENT}


def test_changing_conversation_does_not_defer_the_others(antigravity_home, mock_anonymizer, monkeypatch):
    _add_safe_root(antigravity_home)
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Read quartz", "full"))
    _transcript(antigravity_home, "transcript.jsonl", _turn("Read quartz", "compact"))
    original = parser._iter_jsonl
    from clawjournal.raw_sources import RawSourceChanged

    def changing_full(path, **kwargs):
        if path == full and kwargs.get("strict"):
            raise RawSourceChanged("synthetic concurrent rewrite")
        yield from original(path, **kwargs)

    monkeypatch.setattr(parser, "_iter_jsonl", changing_full)
    assert [row["session_id"] for row in _sessions(mock_anonymizer)] == [SAFE]


def test_no_usable_transcript_does_not_fabricate_session(antigravity_home, mock_anonymizer):
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        path = _transcript(antigravity_home, name, [])
        path.write_text("{invalid\n", encoding="utf-8")
    assert _sessions(mock_anonymizer) == []


def test_changed_full_during_discovery_defers_compact(antigravity_home, mock_anonymizer, monkeypatch):
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Read quartz", "full"))
    _transcript(antigravity_home, "transcript.jsonl", _turn("Read quartz", "compact"))
    original = parser._iter_jsonl
    from clawjournal.raw_sources import RawSourceChanged

    def changing_full(path, **kwargs):
        if path == full and kwargs.get("strict"):
            raise RawSourceChanged("synthetic concurrent rewrite")
        yield from original(path, **kwargs)

    monkeypatch.setattr(parser, "_iter_jsonl", changing_full)
    assert _sessions(mock_anonymizer) == []


def test_disappearing_full_requires_rediscovery(antigravity_home, mock_anonymizer):
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Read quartz", "full"))
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Read quartz", "compact"))
    projects = discover_projects(source_filter="antigravity")
    assert len(projects) == 1
    full.unlink()
    assert parse_project_sessions(projects[0]["dir_name"], mock_anonymizer, source="antigravity") == []
    rows = _sessions(mock_anonymizer)
    assert len(rows) == 1
    assert rows[0]["raw_source_path"] == str(compact)

def test_compact_fallback_cannot_drop_indexed_excluded_parent(
    antigravity_home, mock_anonymizer, monkeypatch, tmp_path,
):
    from contextlib import closing
    from clawjournal.workbench import index

    monkeypatch.setattr(index, "INDEX_DB", tmp_path / "index.db")
    monkeypatch.setattr(index, "BLOBS_DIR", tmp_path / "blobs")
    monkeypatch.setattr(index, "CONFIG_DIR", tmp_path / "state")
    child_steps = [
        _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", "Private child answer."),
    ]
    full = _transcript(antigravity_home, "transcript_full.jsonl", child_steps)
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Stale compact answer."))
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Parent reply"), session=PARENT)
    open_file = Path.open

    def deny_full(path, *args, **kwargs):
        if path == full:
            raise PermissionError("synthetic unreadable full transcript")
        return open_file(path, *args, **kwargs)

    with closing(index.open_index()) as conn:
        initial = _sessions(mock_anonymizer)
        index.upsert_sessions(conn, initial)
        index.update_session(conn, SESSION, status="approved")
        assert index.set_hold_state(conn, SESSION, "pending_review", changed_by="user")
        conn.execute("UPDATE sessions SET findings_revision = ? WHERE session_id = ?", ("synthetic-existing-findings", SESSION))
        conn.commit()
        before = dict(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone())
        blob_path = Path(before["blob_path"])
        blob_bytes = blob_path.read_bytes()
        assert before["raw_source_path"] == str(full)
        assert before["parent_session_id"] == PARENT
        assert index.session_matches_excluded_projects(before, ["antigravity:private"])
        assert set(json.loads(before["project_memberships"])) == {"antigravity:public", "antigravity:private"}

        monkeypatch.setattr(Path, "open", deny_full)
        proposed = _sessions(mock_anonymizer)
        downgraded = next(row for row in proposed if row["session_id"] == SESSION)
        assert downgraded["raw_source_path"] == str(compact)
        assert downgraded.get("parent_session_id") is None
        assert downgraded["project_memberships"] == ["antigravity:public"]

        deferred = set()
        index.upsert_sessions(conn, proposed, deferred_session_ids=deferred)
        after = dict(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone())
        assert index.session_matches_excluded_projects(after, ["antigravity:private"])
        assert deferred == {SESSION}
        assert after == before
        assert blob_path.read_bytes() == blob_bytes

        from clawjournal.workbench import daemon
        findings_sessions = []
        monkeypatch.setattr(daemon, "run_findings_pipeline",
                            lambda _conn, sid, _session, **kwargs: findings_sessions.append(sid))
        daemon.Scanner(source_filter="antigravity").scan_once()
        assert findings_sessions == [PARENT]
        retained = dict(conn.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone())
        for field in ("project_memberships", "parent_session_id", "hold_state", "review_status",
                      "content_revision", "findings_revision", "raw_source_path", "blob_path"):
            assert retained[field] == before[field]
        assert blob_path.read_bytes() == blob_bytes

@pytest.mark.parametrize("damage", ["missing", "empty", "malformed"])
def test_index_accepts_compact_fallback_when_ownership_is_unchanged(
    antigravity_home, mock_anonymizer, monkeypatch, tmp_path, damage,
):
    from contextlib import closing
    from clawjournal.workbench import index

    monkeypatch.setattr(index, "INDEX_DB", tmp_path / "index.db")
    monkeypatch.setattr(index, "BLOBS_DIR", tmp_path / "blobs")
    monkeypatch.setattr(index, "CONFIG_DIR", tmp_path / "state")
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Full answer."))
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Recovered answer."))
    with closing(index.open_index()) as conn:
        index.upsert_sessions(conn, _sessions(mock_anonymizer))
        before = index.get_session_detail(conn, SESSION)
        assert before["raw_source_path"] == str(full)
        if damage == "missing":
            full.unlink()
        else:
            full.write_bytes(b"" if damage == "empty" else b"{corrupt\n")
        deferred = set()
        candidates = _sessions(mock_anonymizer)
        assert "_antigravity_full_log_unreadable" not in candidates[0]
        index.upsert_sessions(conn, candidates, deferred_session_ids=deferred)
        after = index.get_session_detail(conn, SESSION)
        assert not deferred
        assert after["raw_source_path"] == str(compact)
        assert after["content_revision"] != before["content_revision"]
        assert after["project_memberships"] == ["antigravity:public"]
        assert "_antigravity_ownership_unconfirmed" not in after


@pytest.mark.parametrize("method", ["open", "stat"])
def test_unreadable_full_does_not_replace_indexed_full_trace(
    antigravity_home, mock_anonymizer, fallback_index, monkeypatch, method,
):
    """A read error on a full log that still exists keeps the reviewed row."""
    from clawjournal.workbench import index

    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Full answer."))
    compact = _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Cut answer."))
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    index.update_session(fallback_index, SESSION, status="approved")

    def row():
        return dict(fallback_index.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone())

    before = row()
    assert before["raw_source_path"] == str(full)
    blob_bytes = Path(before["blob_path"]).read_bytes()
    with monkeypatch.context() as patched:
        _deny_full_access(patched, full, method)
        proposed = _sessions(mock_anonymizer)
    assert full.is_file()
    assert [candidate["raw_source_path"] for candidate in proposed] == [str(compact)]
    assert proposed[0]["_antigravity_full_log_unreadable"] is True

    deferred = set()
    index.upsert_sessions(fallback_index, proposed, deferred_session_ids=deferred)
    assert deferred == {SESSION}
    assert row() == before
    assert before["review_status"] == "approved"
    assert Path(before["blob_path"]).read_bytes() == blob_bytes

    # A readable full log is indexed as before; only a missing one falls back.
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    assert row() == before
    full.unlink()
    deferred = set()
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer), deferred_session_ids=deferred)
    assert not deferred
    assert row()["raw_source_path"] == str(compact)


@pytest.mark.parametrize("method", ["open", "stat"])
def test_unreadable_full_marker_is_not_stored_or_exported(
    antigravity_home, mock_anonymizer, fallback_index, monkeypatch, method,
):
    from clawjournal.cli import _local_export_sessions
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Full answer."))
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Recovered answer."))
    with monkeypatch.context() as patched:
        _deny_full_access(patched, full, method)
        rows = _sessions(mock_anonymizer)
    candidate = next(row for row in rows if row["session_id"] == SESSION)
    assert candidate["_antigravity_full_log_unreadable"] is True
    exported = {row["session_id"]: row for row in _local_export_sessions(rows, None)}
    assert "_antigravity_full_log_unreadable" not in exported[SESSION]

    # Nothing was indexed from the full log, so the compact trace is imported.
    index.upsert_sessions(fallback_index, rows)
    stored = fallback_index.execute("SELECT blob_path FROM sessions WHERE session_id = ?", (SESSION,)).fetchone()
    blob = index._read_blob_for_revision(SESSION, stored["blob_path"])
    assert "_antigravity_full_log_unreadable" not in blob
    assert blob["_antigravity_compact_ownership_verified"] is True
    assert "_antigravity_full_log_unreadable" not in index.get_session_detail(fallback_index, SESSION)


def test_deferred_scope_change_cannot_leave_compact_trace_shareable(
    antigravity_home, mock_anonymizer, fallback_index,
):
    """A deferred update still makes a newly named workspace count for exclusions."""
    from clawjournal.workbench import index

    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _transcript(antigravity_home, "transcript_full.jsonl", []).write_bytes(b"{corrupted\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Recovered public answer."))
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))

    def row():
        return dict(fallback_index.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone())

    def share_ready(excluded):
        ready = index.get_share_ready_stats(
            fallback_index, include_unapproved=True, excluded_projects=excluded,
        )
        return {item["session_id"] for item in ready["sessions"]}

    before = row()
    assert set(json.loads(before["project_memberships"])) == {"antigravity:public", "antigravity:allowed"}
    assert SESSION in share_ready(["antigravity:private"])
    blob_bytes = Path(before["blob_path"]).read_bytes()

    # The summary now places the conversation under the private parent. The
    # compact update is deferred because it would drop the indexed scope.
    _set_summary_parent(antigravity_home, SESSION, PARENT)
    deferred = set()
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer), deferred_session_ids=deferred)
    assert deferred == {SESSION}
    after = row()
    assert set(json.loads(after["project_memberships"])) == {
        "antigravity:public", "antigravity:allowed", "antigravity:private",
    }
    assert {key: value for key, value in after.items() if key != "project_memberships"} == {
        key: value for key, value in before.items() if key != "project_memberships"
    }
    assert Path(after["blob_path"]).read_bytes() == blob_bytes
    assert index.session_matches_excluded_projects(after, ["antigravity:private"])
    assert SESSION not in share_ready(["antigravity:private"])
    # Its blob no longer describes the indexed scope, so it is not offered at all.
    assert SESSION not in share_ready(None)

    # Repeating the scan is stable.
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    assert row() == after



def test_transient_stat_denial_after_discovery_stamp_preserves_indexed_full(
    antigravity_home, mock_anonymizer, fallback_index, monkeypatch,
):
    from clawjournal.workbench import index

    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Full answer."))
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Cut answer."))
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    index.update_session(fallback_index, SESSION, status="approved")
    before = dict(fallback_index.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone())
    blob = Path(before["blob_path"]).read_bytes()
    original_stamp = parser._antigravity_log_stamps
    original_stat = Path.stat
    armed = denied = False

    def arm_after_stamp(path):
        nonlocal armed
        result = original_stamp(path)
        if path.name == SESSION and not denied:
            armed = True
        return result

    def deny_next_stat(path, *args, **kwargs):
        nonlocal armed, denied
        if path == full and armed and not denied:
            armed, denied = False, True
            raise PermissionError("synthetic one-shot full metadata denial")
        return original_stat(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(parser, "_antigravity_log_stamps", arm_after_stamp)
        patched.setattr(Path, "stat", deny_next_stat)
        proposed = _sessions(mock_anonymizer)
    assert denied
    # If a compact candidate is returned it must carry the unreadability
    # marker; equal outer stamps cannot turn a permission error into absence.
    assert all(row["raw_source_path"] == str(full) or row.get("_antigravity_full_log_unreadable") for row in proposed)
    index.upsert_sessions(fallback_index, proposed)
    assert dict(fallback_index.execute("SELECT * FROM sessions WHERE session_id = ?", (SESSION,)).fetchone()) == before
    assert Path(before["blob_path"]).read_bytes() == blob


def _sessions_with_outcome(anonymizer, outcome):
    return [
        row
        for project in discover_projects(source_filter="antigravity", antigravity_outcome=outcome)
        for row in parse_project_sessions(project["dir_name"], anonymizer, source="antigravity", antigravity_outcome=outcome)
    ]


def test_scan_outcome_records_skipped_conflict_and_descendants_until_recovered(
    antigravity_home, mock_anonymizer,
):
    _add_safe_root(antigravity_home)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Private parent", "Private answer"), session=PARENT)
    _add_descendant(antigravity_home, CHILD, SESSION)
    _add_descendant(antigravity_home, GRANDCHILD, CHILD)
    full = _transcript(antigravity_home, "transcript_full.jsonl", [
        _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
        _step(1, "MODEL", "PLANNER_RESPONSE", "Private answer"),
    ])
    with full.open("a", encoding="utf-8") as handle:
        handle.write("{broken step\n")
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Stale compact answer"))
    outcome = parser.AntigravityScanOutcome()
    rows = _sessions_with_outcome(mock_anonymizer, outcome)
    assert SESSION not in {row["session_id"] for row in rows}
    assert {SESSION, CHILD, GRANDCHILD} <= outcome.unresolved_ids
    assert not ({SESSION, CHILD, GRANDCHILD} & outcome.verified_ids)
    assert {SAFE, PARENT} <= outcome.verified_ids
    assert outcome.parents[CHILD] == SESSION and outcome.parents[GRANDCHILD] == CHILD
    assert not outcome.source_unavailable

    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Restored root", "Restored answer"))
    current = parser.AntigravityScanOutcome()
    _sessions_with_outcome(mock_anonymizer, current)
    assert {SESSION, CHILD, GRANDCHILD, SAFE, PARENT} <= current.verified_ids
    assert not ({SESSION, CHILD, GRANDCHILD} & current.unresolved_ids)
    assert current.parents[SESSION] is None


def test_scan_outcome_permission_restoration_between_discovery_and_parse_is_unresolved(
    antigravity_home, mock_anonymizer, monkeypatch,
):
    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Full answer."))
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Cut answer."))
    _add_descendant(antigravity_home, CHILD, SESSION)
    outcome = parser.AntigravityScanOutcome()
    with monkeypatch.context() as patched:
        _deny_full_access(patched, full, "stat")
        projects = discover_projects(source_filter="antigravity", antigravity_outcome=outcome)
    rows = [row for project in projects for row in parse_project_sessions(
        project["dir_name"], mock_anonymizer, source="antigravity", antigravity_outcome=outcome,
    )]
    assert SESSION not in {row["session_id"] for row in rows}
    assert {SESSION, CHILD} <= outcome.unresolved_ids
    assert not ({SESSION, CHILD} & outcome.verified_ids)
    assert SAFE in outcome.verified_ids

    current = parser.AntigravityScanOutcome()
    rows = _sessions_with_outcome(mock_anonymizer, current)
    assert next(row for row in rows if row["session_id"] == SESSION)["raw_source_path"] == str(full)
    assert {SESSION, CHILD} <= current.verified_ids
    assert not ({SESSION, CHILD} & current.unresolved_ids)


def test_scan_outcome_stat_denied_without_usable_alternate_is_local(
    antigravity_home, mock_anonymizer, monkeypatch,
):
    _add_safe_root(antigravity_home)
    full = _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public root", "Full answer."))
    _add_descendant(antigravity_home, CHILD, SESSION)
    outcome = parser.AntigravityScanOutcome()
    with monkeypatch.context() as patched:
        _deny_full_access(patched, full, "stat")
        rows = _sessions_with_outcome(mock_anonymizer, outcome)
    assert SESSION not in {row["session_id"] for row in rows}
    assert {SESSION, CHILD} <= outcome.unresolved_ids
    assert SAFE in outcome.verified_ids
    assert not outcome.source_unavailable


def test_scan_outcome_metadata_failure_distinguishes_absence(antigravity_home, mock_anonymizer, monkeypatch):
    missing = parser.AntigravityScanOutcome()
    assert _sessions_with_outcome(mock_anonymizer, missing) == []
    assert not missing.source_unavailable and not missing.verified_ids
    _add_safe_root(antigravity_home)

    def deny_metadata():
        raise PermissionError("synthetic Antigravity metadata denial")

    failed = parser.AntigravityScanOutcome()
    monkeypatch.setattr(parser, "_load_antigravity_summaries", deny_metadata)
    assert _sessions_with_outcome(mock_anonymizer, failed) == []
    assert failed.source_unavailable and not failed.verified_ids


def test_scan_outcome_ancestor_changes_invalidate_previous_project_verification(
    antigravity_home, mock_anonymizer,
):
    _add_safe_root(antigravity_home)
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Public child", "Answer"))
    _add_descendant(antigravity_home, CHILD, SESSION)
    outcome = parser.AntigravityScanOutcome()
    projects = discover_projects(source_filter="antigravity", antigravity_outcome=outcome)
    parent_project = next(p for p in projects if p["display_name"] == "antigravity:allowed")
    parse_project_sessions(
        parent_project["dir_name"], mock_anonymizer, source="antigravity", antigravity_outcome=outcome,
    )
    assert SAFE in outcome.verified_ids
    _transcript(antigravity_home, "transcript_full.jsonl", _turn("Changed parent", "New answer"), session=SAFE)
    assert parse_project_sessions(
        PUBLIC, mock_anonymizer, source="antigravity", antigravity_outcome=outcome,
    ) == []
    assert {SAFE, SESSION, CHILD} <= outcome.unresolved_ids
    assert not ({SAFE, SESSION, CHILD} & outcome.verified_ids)


def test_scan_outcome_compact_only_root_is_conditional_and_not_verified(
    antigravity_home, mock_anonymizer,
):
    _transcript(antigravity_home, "transcript.jsonl", _turn("Root", "Compact answer"))
    outcome = parser.AntigravityScanOutcome()
    rows = _sessions_with_outcome(mock_anonymizer, outcome)
    assert rows[0]["_antigravity_ownership_unconfirmed"] == "root"
    assert SESSION not in outcome.verified_ids
    assert SESSION not in outcome.parents


@pytest.mark.parametrize("change", ["empty-log", "missing-directory", "workspace-only"])
def test_skipped_transcript_cannot_hide_new_ownership(
    antigravity_home, fallback_index, monkeypatch, change,
):
    from clawjournal.workbench import daemon, index

    monkeypatch.setattr(daemon, "CONFIG_DIR", index.CONFIG_DIR)
    monkeypatch.setattr(daemon, "run_findings_pipeline", lambda *_a, **_kw: None)
    scanner = daemon.Scanner(source_filter="antigravity")
    conn = fallback_index
    home = antigravity_home
    _add_safe_root(home)
    _transcript(home, "transcript_full.jsonl", _turn("Private parent", "Done"), session=PARENT)
    turn = _turn("Read fixture", "Synthetic answer")
    full = _transcript(home, "transcript_full.jsonl", turn)
    _add_descendant(home, CHILD, SESSION)
    scanner.scan_once()
    index.update_session(conn, SESSION, status="approved")
    index.set_hold_state(conn, SESSION, "released", changed_by="user")
    draft = index.create_share(conn, [SESSION])
    original = index.get_session_detail(conn, SESSION)
    blob = Path(original["blob_path"]).read_bytes()

    def export():
        return index.export_share_to_disk(
            conn, draft, index.get_share(conn, draft), excluded_projects=["antigravity:private"],
        )[1]

    assert len(export()["sessions"]) == 1
    if change == "missing-directory":
        (home / "brain" / SESSION).rename(home / "removed")
    else:
        full.write_bytes(b"")
    # A missing log with unchanged metadata is not a new ownership conflict.
    scanner.scan_once()
    assert not index.antigravity_ownership_blockers(conn, [SESSION, SAFE])

    if change == "workspace-only":
        (home / "history.jsonl").write_text(
            json.dumps({"conversationId": SESSION, "workspace": PRIVATE}) + "\n", encoding="utf-8",
        )
    else:
        _set_summary_parent(home, SESSION, PARENT)
    scanner.scan_once()
    blockers = index.antigravity_ownership_blockers(conn, [SESSION, CHILD, SAFE])
    assert {row["session_id"] for row in blockers} == {SESSION, CHILD}
    assert not export()["sessions"]
    held = index.get_session_detail(conn, SESSION)
    assert "antigravity:private" in held["project_memberships"]
    assert (held["review_status"], held["hold_state"]) == ("approved", "released")
    assert Path(held["blob_path"]).read_bytes() == blob

    _transcript(home, "transcript_full.jsonl", turn)
    scanner.scan_once()
    assert not index.antigravity_ownership_blockers(conn, [SESSION, CHILD, SAFE])
    assert "antigravity:private" in index.get_session_detail(conn, SESSION)["project_memberships"]
    eligible = index.get_share_ready_stats(conn, include_unapproved=True, excluded_projects=["antigravity:private"])
    assert {row["session_id"] for row in eligible["sessions"]} == {SAFE}


def test_missing_log_tree_still_checks_parent_without_new_workspaces(
    antigravity_home, fallback_index, monkeypatch,
):
    from clawjournal.workbench import daemon, index

    home = antigravity_home
    monkeypatch.setattr(daemon, "CONFIG_DIR", index.CONFIG_DIR)
    monkeypatch.setattr(daemon, "run_findings_pipeline", lambda *_a, **_kw: None)
    _transcript(home, "transcript_full.jsonl", _turn("Read fixture", "Done"))
    scanner = daemon.Scanner(source_filter="antigravity")
    scanner.scan_once()
    assert not index.antigravity_ownership_blockers(fallback_index, [SESSION])

    (home / "brain").rename(home / "removed")
    # This parent has no new workspace label. The changed lineage alone
    # invalidates proof even when discovery returns no parseable projects.
    _set_summary_parent(home, SESSION, SAFE)
    scanner.scan_once()
    assert index.antigravity_ownership_blockers(fallback_index, [SESSION])
