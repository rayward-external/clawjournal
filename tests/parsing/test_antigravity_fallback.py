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


def _add_safe_root(home):
    with sqlite3.connect(home / "conversation_summaries.db") as conn:
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            (SAFE, json.dumps(["file:///workspace/allowed"]), None),
        )
    _transcript(home, "transcript_full.jsonl", _turn("Read a public fixture", "Safe answer."), session=SAFE)


@pytest.mark.parametrize("damage", ["unreadable", "missing", "empty", "malformed", "no-messages"])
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
    if damage == "unreadable":
        open_file = Path.open

        def deny_full(path, *args, **kwargs):
            if path == full:
                raise PermissionError("synthetic unreadable full transcript")
            return open_file(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", deny_full)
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
    antigravity_home, mock_anonymizer, fallback_index,
):
    from clawjournal.workbench import index, review_snapshots

    _add_safe_root(antigravity_home)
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
    share_id = index.create_share(fallback_index, [SESSION], review_snapshot_ids={SESSION: old_snapshot})
    export_dir, manifest = index.export_share_to_disk(
        fallback_index, share_id, index.get_share(fallback_index, share_id),
        excluded_projects=["antigravity:private"],
    )
    assert manifest["block_reason"] == "antigravity-ownership-unverified"
    payload = export_dir / "sessions.jsonl"
    assert not payload.exists() or "Legacy compact canary" not in payload.read_text()
    assert blob.read_bytes() == original

    # Independently confirm the parent with the same project membership and
    # identical messages. The old reviewed snapshot still lacks ownership
    # proof and cannot silently acquire it from the newly indexed blob.
    with sqlite3.connect(antigravity_home / "conversation_summaries.db") as conn:
        conn.execute("UPDATE conversation_summaries SET workspace_uris=? WHERE conversation_id=?",
                     (json.dumps([f"file://{PUBLIC}"]), SAFE))
    _set_summary_parent(antigravity_home, SESSION, SAFE)
    index.upsert_sessions(fallback_index, _sessions(mock_anonymizer))
    confirmed = index.get_session_detail(fallback_index, SESSION)
    assert confirmed["content_revision"] == before["content_revision"]
    assert confirmed["review_status"] == "approved"
    assert confirmed["_antigravity_compact_ownership_verified"] is True
    _, stale = index.export_share_to_disk(fallback_index, share_id, index.get_share(fallback_index, share_id))
    assert stale["block_reason"] == "antigravity-ownership-unverified"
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


def test_conflicting_inferred_parent_is_deferred(antigravity_home, mock_anonymizer):
    full = _transcript(
        antigravity_home, "transcript_full.jsonl",
        [
            _step(0, "SYSTEM", "SYSTEM_MESSAGE", f"<SYSTEM_MESSAGE>\n[Message] timestamp=now sender={PARENT} content=Read quartz\n</SYSTEM_MESSAGE>"),
            _step(1, "MODEL", "PLANNER_RESPONSE", "Quartz is 7."),
        ],
    )
    with full.open("a", encoding="utf-8") as output:
        output.write("{broken step\n")
    # This alternate log is inconsistent with the full log's recoverable ownership.
    _transcript(antigravity_home, "transcript.jsonl", _turn("Public root", "Quartz is 7."))
    rows = _sessions(mock_anonymizer)
    # A fallback must never drop the inferred private parent membership.
    for row in rows:
        assert "antigravity:private" in row["project_memberships"]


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

def test_index_accepts_compact_fallback_when_ownership_is_unchanged(
    antigravity_home, mock_anonymizer, monkeypatch, tmp_path,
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
        full.unlink()
        deferred = set()
        index.upsert_sessions(conn, _sessions(mock_anonymizer), deferred_session_ids=deferred)
        after = index.get_session_detail(conn, SESSION)
        assert not deferred
        assert after["raw_source_path"] == str(compact)
        assert after["content_revision"] != before["content_revision"]
        assert after["project_memberships"] == ["antigravity:public"]
        assert "_antigravity_ownership_unconfirmed" not in after

