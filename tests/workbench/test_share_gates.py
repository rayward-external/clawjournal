"""Tests for the centralized release gate and bundle manifest redactions section."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from clawjournal.findings import (
    hash_entity,
    reset_salt_cache,
    write_findings_to_db,
)
from clawjournal.redaction.pii import scan_session_for_pii_findings
from clawjournal.redaction.secrets import scan_session_for_findings
from clawjournal.workbench.index import (
    apply_share_redactions,
    build_session_redactions_summary,
    create_share,
    export_share_to_disk,
    get_share,
    open_index,
    release_gate_blockers,
    set_hold_state,
    upsert_sessions,
)


_FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkphbmUifQ"
    ".abcdefghijABCDEFGH0123456789"
)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr("clawjournal.workbench.index.INDEX_DB", tmp_path / "index.db")
    monkeypatch.setattr("clawjournal.workbench.index.BLOBS_DIR", tmp_path / "blobs")
    monkeypatch.setattr("clawjournal.workbench.index.CONFIG_DIR", tmp_path)
    reset_salt_cache()
    connection = open_index()
    yield connection
    connection.close()
    reset_salt_cache()


def _settled_session(session_id, content=None):
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    return {
        "session_id": session_id,
        "project": "demo",
        "source": "claude",
        "model": "claude-sonnet-4",
        "start_time": old,
        "end_time": old,
        "git_branch": "main",
        "display_title": "t",
        "messages": [
            {"role": "user", "content": content or f"secret: {_FAKE_JWT}",
             "thinking": "", "tool_uses": []},
        ],
        "stats": {"user_messages": 1, "assistant_messages": 0, "tool_uses": 0,
                  "input_tokens": 1, "output_tokens": 0},
    }


def _antigravity_session(session_id, *, parent=None, compact=False):
    session = _settled_session(session_id, content="Synthetic research trace")
    session.update(
        source="antigravity", project="antigravity:public",
        project_memberships=["antigravity:public"], parent_session_id=parent,
        raw_source_path=f"/synthetic/{session_id}/" + (
            "transcript.jsonl" if compact else "transcript_full.jsonl"
        ),
    )
    if compact:
        session["_antigravity_compact_ownership_verified"] = True
    return session


def test_deferred_existing_full_ownership_blocks_selection_and_export(conn, tmp_path):
    from clawjournal.workbench import index

    root = _antigravity_session("root")
    child = _antigravity_session("child", parent="root")
    other = _antigravity_session("other")
    index.upsert_sessions(conn, [root, child, other])
    draft = index.create_share(conn, ["root", "child"])
    before = index.get_session_detail(conn, "child")
    ambiguous = {**child, "_antigravity_ownership_unconfirmed": "ancestry"}
    index.upsert_sessions(conn, [ambiguous])
    ready = index.get_share_ready_stats(conn, include_unapproved=True)["sessions"]
    assert "child" not in {row["session_id"] for row in ready}
    assert "other" in {row["session_id"] for row in ready}
    assert index.get_session_detail(conn, "child") == before
    output = tmp_path / "blocked"
    _, manifest = index.export_share_to_disk(
        conn, draft, index.get_share(conn, draft), output_path=str(output),
    )
    assert manifest["blocked"] and manifest["block_reason"] == "antigravity-ownership-unverified"
    assert not (output / "sessions.jsonl").exists()


def test_full_antigravity_scope_shrink_preserves_prior_private_scope_until_revalidated(
    conn, tmp_path, monkeypatch,
):
    from clawjournal.workbench import index

    _mock_gate_engines(monkeypatch)
    root = _antigravity_session("scope-root")
    child = _antigravity_session("scope-child", parent="scope-root")
    safe = _antigravity_session("scope-safe")
    for row in (root, child):
        row["project_memberships"] = ["antigravity:public", "antigravity:private"]
    index.upsert_sessions(conn, [root, child, safe])
    index.update_session(conn, "scope-root", status="approved", notes="Keep the reviewed trace")
    index.update_session(conn, "scope-child", status="approved")
    prior = {sid: index.get_session_detail(conn, sid) for sid in ("scope-root", "scope-child")}
    share_id = index.create_share(conn, ["scope-root", "scope-child", "scope-safe"])

    def ready(excluded):
        return {row["session_id"] for row in index.get_share_ready_stats(
            conn, include_unapproved=True, excluded_projects=excluded,
        )["sessions"]}

    assert ready(["antigravity:private"]) == {"scope-safe"}
    narrowed = [
        {**row, "project_memberships": ["antigravity:public"]}
        for row in (root, child)
    ]
    deferred, accepted = set(), set()
    index.upsert_sessions(
        conn, narrowed, deferred_session_ids=deferred,
        ownership_verified_ids={"scope-root", "scope-child"}, revalidated_session_ids=accepted,
    )
    index.resolve_antigravity_ownership(conn, accepted)
    assert ready([]) == {"scope-safe"}
    assert ready(["antigravity:private"]) == {"scope-safe"}
    assert deferred == {"scope-root", "scope-child"}
    assert not accepted
    for sid in prior:
        current = index.get_session_detail(conn, sid)
        assert current["project_memberships"] == prior[sid]["project_memberships"]
        assert current["content_revision"] == prior[sid]["content_revision"]
        assert current["review_status"] == prior[sid]["review_status"]
        assert current["messages"] == prior[sid]["messages"]
        assert current["reviewer_notes"] == prior[sid]["reviewer_notes"]
    with pytest.raises(index.RevisionConflictError):
        index.create_share(conn, ["scope-root", "scope-child"])
    _, blocked = index.export_share_to_disk(
        conn, share_id, index.get_share(conn, share_id), output_path=str(tmp_path / "blocked"),
    )
    assert blocked["blocked"]
    assert not (tmp_path / "blocked" / "sessions.jsonl").exists()

    # A later stable observation that corroborates all established scope
    # restores eligibility without changing content or review. Exclusion
    # still removes the recovered mixed-workspace traces.
    wider = {**safe, "project_memberships": ["antigravity:public", "antigravity:secondallowed"]}
    index.upsert_sessions(
        conn, [root, child, wider],
        ownership_verified_ids={"scope-root", "scope-child", "scope-safe"},
        revalidated_session_ids=accepted,
    )
    index.resolve_antigravity_ownership(conn, accepted)
    assert ready([]) == {"scope-root", "scope-child", "scope-safe"}
    assert ready(["antigravity:private"]) == {"scope-safe"}
    for sid in prior:
        current = index.get_session_detail(conn, sid)
        assert current["content_revision"] == prior[sid]["content_revision"]
        assert current["review_status"] == prior[sid]["review_status"]
    assert set(index.get_session_detail(conn, "scope-safe")["project_memberships"]) == {
        "antigravity:public", "antigravity:secondallowed",
    }


def test_unresolved_ownership_survives_reopen_and_requires_verified_ancestry(conn):
    from clawjournal.workbench import index

    root = _antigravity_session("root")
    child = _antigravity_session("child", parent="root")
    grandchild = _antigravity_session("grandchild", parent="child")
    safe = _antigravity_session("safe")
    index.upsert_sessions(conn, [root, child, grandchild, safe, _settled_session("claude")])
    index.set_hold_state(conn, "child", "pending_review", changed_by="test")
    previous = index.get_session_detail(conn, "child")
    affected = index.mark_antigravity_ownership_unresolved(
        conn, ["root"], parents={"fresh": ["grandchild"]},
    )
    assert affected == {"root", "child", "grandchild", "fresh"}
    reopened = index.open_index()
    try:
        assert index.get_session_detail(reopened, "child") == previous
        assert {row["session_id"] for row in reopened.execute(
            "SELECT session_id FROM antigravity_unresolved_ownership"
        )} == affected
        assert {row["session_id"] for row in index.get_share_ready_stats(
            reopened, include_unapproved=True,
        )["sessions"]} == {"safe", "claude"}
        with pytest.raises(index.RevisionConflictError):
            index.create_share(reopened, ["grandchild"])
        # Partial verification cannot resolve a descendant's ancestry.
        index.resolve_antigravity_ownership(reopened, {"child", "grandchild"})
        assert index.antigravity_ownership_blockers(reopened, ["child", "grandchild"])
        weaker = {**child, "messages": [{"role": "user", "content": "Unconfirmed replacement"}]}
        index.upsert_sessions(reopened, [weaker])
        assert index.get_session_detail(reopened, "child") == previous
        accepted = set()
        index.upsert_sessions(
            reopened, [root, child, grandchild], ownership_verified_ids=affected,
            revalidated_session_ids=accepted,
        )
        assert accepted == {"root", "child", "grandchild"}
        index.resolve_antigravity_ownership(reopened, accepted)
        assert not index.antigravity_ownership_blockers(reopened, accepted)
        assert index.get_session_detail(reopened, "child") == previous
        assert {row["session_id"] for row in reopened.execute(
            "SELECT session_id FROM antigravity_unresolved_ownership"
        )} == {"fresh"}
        index.mark_antigravity_ownership_unresolved(reopened, (), source_unavailable=True)
        assert {row["session_id"] for row in index.get_share_ready_stats(
            reopened, include_unapproved=True,
        )["sessions"]} == {"claude"}
    finally:
        reopened.close()


def test_compact_scope_digest_is_representation_independent_but_binds_memberships(conn):
    from clawjournal.workbench import index

    full = _antigravity_session("root")
    index.upsert_sessions(conn, [full])
    original = index.antigravity_ownership_scope_digests(conn, ["root"])
    compact = _antigravity_session("root", compact=True)
    index.upsert_sessions(conn, [compact])
    assert index.antigravity_ownership_scope_digests(conn, ["root"]) == original
    assert not index.antigravity_ownership_blockers(
        conn, ["root"], scope_digests=original, require_scope_digest=True,
    )
    assert index.antigravity_ownership_blockers(conn, ["root"], require_scope_digest=True)
    compact["project_memberships"] = ["antigravity:public", "antigravity:private"]
    index.upsert_sessions(conn, [compact])
    assert not index.antigravity_ownership_blockers(conn, ["root"])
    assert index.antigravity_ownership_blockers(conn, ["root"], scope_digests=original)


def test_compact_scope_mismatch_blocks_legacy_export_but_known_exclusion_allows_safe_subset(
    conn, tmp_path, monkeypatch,
):
    from clawjournal.workbench import index

    _mock_gate_engines(monkeypatch)
    compact = _antigravity_session("compact", parent="allowed", compact=True)
    compact["project_memberships"].append("antigravity:allowed")
    safe = _antigravity_session("safe")
    index.upsert_sessions(conn, [compact, safe])
    share_id = index.create_share(conn, ["compact", "safe"])
    original_dir, original_manifest = index.export_share_to_disk(
        conn, share_id, index.get_share(conn, share_id), output_path=str(tmp_path / "draft"),
    )
    assert not original_manifest.get("blocked")
    prior_payload = (original_dir / "sessions.jsonl").read_bytes()
    prior_manifest = (original_dir / "manifest.json").read_bytes()
    index.upsert_sessions(conn, [{
        **compact, "parent_session_id": "private",
        "project_memberships": ["antigravity:public", "antigravity:private"],
    }])
    assert index.antigravity_ownership_blockers(conn, ["compact"])
    _, blocked = index.export_share_to_disk(
        conn, share_id, index.get_share(conn, share_id), output_path=str(original_dir),
    )
    assert blocked["block_reason"] == "antigravity-ownership-unverified"
    assert (original_dir / "sessions.jsonl").read_bytes() == prior_payload
    assert (original_dir / "manifest.json").read_bytes() == prior_manifest
    _, safe_manifest = index.export_share_to_disk(
        conn, share_id, index.get_share(conn, share_id),
        output_path=str(tmp_path / "safe"), excluded_projects=["antigravity:private"],
    )
    assert not safe_manifest.get("blocked")
    assert [row["session_id"] for row in safe_manifest["sessions"]] == ["safe"]
    assert set(safe_manifest["antigravity_ownership_scope_digests"]) == {"safe"}


def test_direct_export_rechecks_ownership_after_initial_scanners(conn, tmp_path, monkeypatch):
    from clawjournal.workbench import index, share_gate

    _mock_gate_engines(monkeypatch)
    index.upsert_sessions(conn, [_antigravity_session("root")])
    share_id = index.create_share(conn, ["root"])
    output = tmp_path / "export"
    original = share_gate.run_share_gate

    def scan_then_conflict(path, manifest, *, conn):
        report = original(path, manifest, conn=conn)
        index.mark_antigravity_ownership_unresolved(conn, ["root"])
        return report

    monkeypatch.setattr(share_gate, "run_share_gate", scan_then_conflict)
    _, manifest = index.export_share_to_disk(
        conn, share_id, index.get_share(conn, share_id), output_path=str(output),
    )
    assert manifest["block_reason"] == "antigravity-ownership-unverified"
    assert list(output.iterdir()) == []
    assert index.get_share(conn, share_id)["status"] == "draft"


class TestReleaseGate:
    def test_default_auto_redacted_is_shareable(self, conn):
        upsert_sessions(conn, [_settled_session("a"), _settled_session("b")])
        conn.commit()
        assert release_gate_blockers(conn, ["a", "b"]) == []

    def test_pending_review_blocks(self, conn):
        upsert_sessions(conn, [_settled_session("a")])
        conn.commit()
        set_hold_state(conn, "a", "pending_review", changed_by="user")
        blockers = release_gate_blockers(conn, ["a"])
        assert len(blockers) == 1
        assert blockers[0]["hold_state"] == "pending_review"

    def test_one_held_checkpoint_blocks_its_logical_family(self, conn):
        upsert_sessions(conn, [_settled_session("root"), _settled_session("tail")])
        conn.execute(
            "UPDATE sessions SET logical_session_id = 'conversation', "
            "segment_index = CASE session_id WHEN 'root' THEN 0 ELSE 1 END "
            "WHERE session_id IN ('root', 'tail')"
        )
        conn.commit()
        set_hold_state(conn, "tail", "pending_review", changed_by="findings")

        blockers = release_gate_blockers(conn, ["root"])

        assert len(blockers) == 1
        assert blockers[0]["session_id"] == "root"
        assert blockers[0]["hold_state"] == "pending_review"

    def test_released_passes(self, conn):
        upsert_sessions(conn, [_settled_session("a")])
        conn.commit()
        set_hold_state(conn, "a", "released", changed_by="user")
        assert release_gate_blockers(conn, ["a"]) == []

    def test_past_due_embargo_treated_as_released(self, conn):
        upsert_sessions(conn, [_settled_session("a")])
        conn.commit()
        future = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        set_hold_state(conn, "a", "embargoed", changed_by="user", embargo_until=future)
        # Freeze `now` in the future → embargo has expired.
        later = datetime.now(timezone.utc) + timedelta(days=1)
        assert release_gate_blockers(conn, ["a"], now=later) == []

    def test_future_embargo_blocks(self, conn):
        upsert_sessions(conn, [_settled_session("a")])
        conn.commit()
        future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        set_hold_state(conn, "a", "embargoed", changed_by="user", embargo_until=future)
        blockers = release_gate_blockers(conn, ["a"])
        assert len(blockers) == 1
        assert blockers[0]["hold_state"] == "embargoed"
        assert blockers[0]["embargo_until"] == future

    def test_missing_session_is_blocker(self, conn):
        blockers = release_gate_blockers(conn, ["does-not-exist"])
        assert blockers == [{"session_id": "does-not-exist", "hold_state": "missing"}]

    def test_empty_ids_no_blockers(self, conn):
        assert release_gate_blockers(conn, []) == []


class TestRedactionsSummary:
    def test_applied_vs_ignored(self, conn):
        # Two distinct entities so one can be ignored independently.
        content = (
            f"jwt: {_FAKE_JWT}\n"
            "github: ghp_abcdefghijklmnopqrstuvwxyzABCDEF0123"
        )
        sess = _settled_session("sess-1", content=content)
        upsert_sessions(conn, [sess])
        raw = scan_session_for_findings(sess)
        assert raw, "fixture should produce raw findings"
        write_findings_to_db(conn, "sess-1", raw, revision="v1:r")
        conn.execute(
            "UPDATE sessions SET findings_revision='v1:r' WHERE session_id='sess-1'"
        )
        conn.commit()

        # Ignore the JWT finding by rule; leave github_token as applied.
        conn.execute(
            "UPDATE findings SET status='ignored', decided_by='user' "
            "WHERE rule = 'jwt'"
        )
        conn.commit()

        summary = build_session_redactions_summary(conn, "sess-1")
        assert summary["findings_revision"] == "v1:r"
        # Has at least one entry in each bucket after the split.
        assert summary["applied"]
        assert summary["ignored"]
        for entry in summary["applied"]:
            assert "count" in entry
            assert entry["engine"] == "regex_secrets"
        via_values = {entry.get("via") for entry in summary["ignored"]}
        assert "user" in via_values

    def test_allowlist_origin_tagged(self, conn):
        sess = _settled_session("sess-1")
        upsert_sessions(conn, [sess])
        raw = scan_session_for_findings(sess)
        write_findings_to_db(conn, "sess-1", raw, revision="v1:r")
        conn.commit()
        conn.execute(
            "UPDATE findings SET status='ignored', decided_by='allowlist', "
            "       decision_source_id = 'fake-aid'"
        )
        conn.commit()
        summary = build_session_redactions_summary(conn, "sess-1")
        assert all(entry.get("via") == "allowlist" for entry in summary["ignored"])
        assert summary["applied"] == []

    def test_no_findings_rows_yields_empty_buckets(self, conn):
        upsert_sessions(conn, [_settled_session("clean", content="no secrets here")])
        conn.commit()
        summary = build_session_redactions_summary(conn, "clean")
        assert summary == {
            "findings_revision": None,
            "applied": [],
            "ignored": [],
        }


class TestExportManifestRedactions:
    def test_manifest_carries_per_session_redactions(self, conn, tmp_path):
        sess = _settled_session("sess-1")
        upsert_sessions(conn, [sess])
        raw = scan_session_for_findings(sess)
        write_findings_to_db(conn, "sess-1", raw, revision="v1:test")
        conn.execute(
            "UPDATE sessions SET findings_revision='v1:test' WHERE session_id='sess-1'"
        )
        conn.commit()

        share_id = create_share(conn, ["sess-1"], note="t")
        share = get_share(conn, share_id)
        # Omit output_path so export lands under the monkeypatched
        # CONFIG_DIR (tmp_path) — the explicit-output-path validator
        # in export_share_to_disk rejects macOS tmpdirs that are
        # neither under HOME nor literal /tmp.
        export_dir, manifest = export_share_to_disk(
            conn, share_id, share,
        )
        assert export_dir is not None
        assert len(manifest["sessions"]) == 1
        entry = manifest["sessions"][0]
        assert entry["session_id"] == "sess-1"
        assert "redactions" in entry
        assert entry["redactions"]["findings_revision"] == "v1:test"
        # Aggregated counts only — no hashes, offsets, or plaintext.
        dumped = json.dumps(entry["redactions"])
        assert _FAKE_JWT not in dumped
        assert "entity_hash" not in entry["redactions"]

    def test_apply_findings_to_blob_covers_both_engines(self, conn):
        # JWT + email in the same session — `apply_findings_to_blob` is
        # the DB-backed deterministic apply path used by share-time
        # redaction. Locking the two-engine contract here keeps the
        # blob-level replace coherent regardless of who invokes it.
        from clawjournal.redaction.secrets import apply_findings_to_blob
        EMAIL = "alice@example.com"
        sess = _settled_session(
            "sess-mix", content=f"jwt={_FAKE_JWT} contact {EMAIL}"
        )
        upsert_sessions(conn, [sess])
        raw = scan_session_for_findings(sess) + scan_session_for_pii_findings(sess)
        write_findings_to_db(conn, "sess-mix", raw, revision="v1:mix")
        conn.commit()
        redacted, n = apply_findings_to_blob(sess, conn, "sess-mix")
        body = redacted["messages"][0]["content"]
        assert _FAKE_JWT not in body
        assert EMAIL not in body
        assert "[REDACTED_EMAIL]" in body
        assert "[REDACTED_JWT]" in body
        assert n >= 2

    @pytest.mark.parametrize("serialized", [False, True])
    def test_complete_findings_profile_still_runs_trufflehog(
        self, conn, monkeypatch, serialized
    ):
        from clawjournal.redaction import betterleaks, trufflehog
        from clawjournal.redaction.secrets import (
            FindingsScannerProfile,
            apply_findings_to_blob,
        )

        seen = []
        monkeypatch.setattr(
            betterleaks,
            "betterleaks_secret_map_from_blob",
            lambda *_args, **_kwargs: {},
        )
        monkeypatch.setattr(
            trufflehog,
            "trufflehog_secret_map_from_blob",
            lambda *_args, **_kwargs: seen.append("trufflehog") or {},
        )
        sess = _settled_session("complete-profile", content="ordinary text")
        scanner_profile = FindingsScannerProfile.COMPLETE
        if serialized:
            scanner_profile = scanner_profile.value

        apply_findings_to_blob(
            sess,
            conn,
            "complete-profile",
            scanner_profile=scanner_profile,
        )

        assert seen == ["trufflehog"]

    def test_unknown_findings_profile_is_rejected(self, conn):
        from clawjournal.redaction.secrets import apply_findings_to_blob

        sess = _settled_session("unknown-profile", content="ordinary text")

        with pytest.raises(ValueError, match="Unknown findings scanner profile"):
            apply_findings_to_blob(
                sess,
                conn,
                "unknown-profile",
                scanner_profile="typo",
            )

    def test_serialized_complete_log_profile_runs_trufflehog(
        self, conn, monkeypatch
    ):
        from clawjournal.redaction import betterleaks, trufflehog
        from clawjournal.redaction.secrets import FindingsScannerProfile
        from clawjournal.workbench.index import _build_deterministic_redaction_log

        seen = []
        monkeypatch.setattr(
            betterleaks,
            "scan_session_for_betterleaks_findings",
            lambda *_args, **_kwargs: [],
        )
        monkeypatch.setattr(
            trufflehog,
            "scan_session_for_trufflehog_findings",
            lambda *_args, **_kwargs: seen.append("trufflehog") or [],
        )
        sess = _settled_session("serialized-log", content="ordinary text")

        _build_deterministic_redaction_log(
            conn,
            sess,
            scanner_profile=FindingsScannerProfile.COMPLETE.value,
        )

        assert seen == ["trufflehog"]

    def test_apply_share_redactions_defers_trufflehog_to_final_gate(
        self, conn, monkeypatch
    ):
        from clawjournal.redaction import trufflehog as trufflehog_scanner

        raw = "trufflehog local share sentinel"
        sess = _settled_session("sess-th", content=f"leak {raw}")
        upsert_sessions(conn, [sess])
        conn.commit()

        monkeypatch.setattr(
            trufflehog_scanner,
            "scan_session_for_trufflehog_findings",
            lambda *_args, **_kwargs: pytest.fail(
                "local Share logging must defer TruffleHog to the final gate"
            ),
        )
        monkeypatch.setattr(
            trufflehog_scanner,
            "trufflehog_secret_map_from_blob",
            lambda *_args, **_kwargs: pytest.fail(
                "local Share redaction must defer TruffleHog to the final gate"
            ),
        )

        redacted, n, log = apply_share_redactions(conn, sess)
        body = redacted["messages"][0]["content"]
        assert raw in body
        assert n == 0
        assert not any(entry["type"].startswith("trufflehog_") for entry in log)

    def test_apply_share_redactions_strips_terminal_control_sequences(self, conn):
        """Terminal ANSI escape codes are stripped from shared content so they
        don't bloat the bundle or trip TruffleHog's broad detectors."""
        sess = _settled_session("sess-ansi", content="\x1b[90mnull\x1b[0m done")
        sess["messages"][0]["thinking"] = "think \x1b[31mred\x1b[0m"
        sess["messages"][0]["tool_uses"] = [
            {"name": "bash", "input": "ls \x1b[1mx\x1b[0m", "output": "ok\x1b[0m\x07"}
        ]
        upsert_sessions(conn, [sess])
        conn.commit()

        redacted, _, _ = apply_share_redactions(conn, sess)
        msg = redacted["messages"][0]
        assert msg["content"] == "null done"
        assert "\x1b" not in msg["thinking"]
        assert "\x1b" not in msg["tool_uses"][0]["input"]
        assert "\x1b" not in msg["tool_uses"][0]["output"]

    def test_apply_share_redactions_strips_ansi_in_widened_message_fields(self, conn):
        """ANSI must also be stripped from the widened message model
        (author / invocations / snippets / extra), not just legacy fields."""
        sess = _settled_session("sess-widened", content="hi")
        msg = sess["messages"][0]
        msg["author"] = "agent\x1b[0m"
        msg["invocations"] = [{"name": "bash", "result": "out \x1b[31mred\x1b[0m"}]
        msg["snippets"] = [{"code": "x = 1 \x1b[2K"}]
        msg["extra"] = {"raw": {"line": "deep \x1b[90mgray\x1b[0m"}}
        upsert_sessions(conn, [sess])
        conn.commit()

        redacted, _, _ = apply_share_redactions(conn, sess)
        m = redacted["messages"][0]
        assert "\x1b" not in m["author"]
        assert "\x1b" not in m["invocations"][0]["result"]
        assert "\x1b" not in m["snippets"][0]["code"]
        assert "\x1b" not in m["extra"]["raw"]["line"]

    def test_apply_share_redactions_raises_on_missing_session_id(self, conn):
        """Deterministic engines route through the findings table,
        keyed by session_id. A session stripped of its ID would
        silently ship un-redacted; fail loud instead."""
        session = {
            "session_id": "",
            "project": "demo",
            "messages": [{"role": "user", "content": "leak", "tool_uses": []}],
        }
        with pytest.raises(ValueError, match="session_id"):
            apply_share_redactions(conn, session)

    def test_apply_share_redactions_does_not_consult_trufflehog_decisions_locally(
        self, conn, monkeypatch
    ):
        from clawjournal.redaction import trufflehog as trufflehog_scanner

        raw = "ignored trufflehog local sentinel"
        sess = _settled_session("sess-th-ignore", content=f"keep {raw}")
        upsert_sessions(conn, [sess])
        conn.execute(
            "INSERT INTO findings "
            "(finding_id, session_id, engine, rule, entity_type, entity_hash, "
            " entity_length, field, message_index, tool_field, offset, length, "
            " confidence, status, decided_by, decision_source_id, decided_at, "
            " decision_reason, revision, created_at) "
            "VALUES ('fid-th', 'sess-th-ignore', 'trufflehog', 'Slack', 'Slack', ?, ?, "
            "        'content', 0, NULL, 0, ?, 1.0, 'ignored', 'user', NULL, "
            "        '2026-04-20T00:00:00', NULL, 'v1:test', '2026-04-20T00:00:00')",
            (hash_entity(raw), len(raw), len(raw)),
        )
        conn.commit()

        monkeypatch.setattr(
            trufflehog_scanner,
            "scan_session_for_trufflehog_findings",
            lambda *_args, **_kwargs: pytest.fail(
                "local Share logging must not consult TruffleHog"
            ),
        )
        monkeypatch.setattr(
            trufflehog_scanner,
            "trufflehog_secret_map_from_blob",
            lambda *_args, **_kwargs: pytest.fail(
                "local Share redaction must not consult TruffleHog"
            ),
        )

        redacted, n, log = apply_share_redactions(conn, sess)
        body = redacted["messages"][0]["content"]
        assert raw in body
        assert "[REDACTED_SLACK]" not in body
        assert n == 0
        assert not any(entry["type"] == "trufflehog_slack" for entry in log)


class TestAiTextRedaction:
    """The judge writes free-text fields (reasoning, summary, evidence
    paraphrases, learning summary) into ``ai_scoring_detail`` and the
    top-level ``ai_learning_summary`` column. These fields are exported
    in the share bundle, so share-time redaction has to walk them with
    the same engines that handle ``display_title`` / message content.

    These tests pin the exact field names used by the rubric — they
    caught a "reason" vs "reasoning" typo where the constants did not
    match what the judge actually writes (see
    ``scoring.score_session``'s detail_data construction)."""

    def _session_with_judge_text(self, session_id, *, custom_marker="LAB-PROJECT-X"):
        sess = _settled_session(session_id, content="harmless")
        # Mirror the actual detail_data shape from scoring.score_session.
        sess["ai_learning_summary"] = f"Top-level note about {custom_marker}."
        sess["ai_scoring_detail"] = json.dumps({
            "substance": 4,
            "resolution": "resolved",
            "reasoning": f"Judge cited {custom_marker} in its reasoning.",
            "display_title": f"Fix {custom_marker} pipeline",
            "summary": f"Walked through the {custom_marker} dataset and fixed it.",
            "task_type": "data_analysis",
            "session_tags": ["statistics"],
            "privacy_flags": [],
            "project_areas": [f"/Users/student/{custom_marker}/notebooks/"],
            "ai_failure_value_score": 4,
            "ai_recovery_labels": ["user_corrected_recovery"],
            "ai_failure_attribution": "agent_caused",
            "ai_failure_modes": ["reasoning_fabrication"],
            "ai_failure_evidence": [
                f"User: 'the {custom_marker} samples are paired'.",
                f"Agent then revised the {custom_marker} test.",
            ],
            "ai_learning_summary": f"Embedded summary mentions {custom_marker} too.",
        })
        return sess

    def test_apply_to_ai_text_walks_reasoning_field(self):
        """Regression: the constants must reference the actual key written
        by the judge. ``ai_scoring_detail.reasoning`` (not ``reason``) must
        appear in the visited-label list."""
        from clawjournal.workbench.index import _apply_to_ai_text

        sess = self._session_with_judge_text("apply-1")
        visited: list[str] = []
        _apply_to_ai_text(sess, lambda text, label: (visited.append(label), text)[1])

        assert "ai_learning_summary" in visited
        assert "ai_scoring_detail.reasoning" in visited
        assert "ai_scoring_detail.display_title" in visited
        assert "ai_scoring_detail.summary" in visited
        assert "ai_scoring_detail.ai_learning_summary" in visited
        assert "ai_scoring_detail.ai_failure_evidence[0]" in visited
        assert "ai_scoring_detail.ai_failure_evidence[1]" in visited
        assert "ai_scoring_detail.project_areas[0]" in visited
        # Sanity: at minimum the 8 fields we know are free-text in the
        # actual rubric. Enum/numeric fields must not appear.
        assert len(visited) >= 8
        assert "ai_scoring_detail.task_type" not in visited
        assert "ai_scoring_detail.session_tags" not in visited

    def test_share_redactions_redact_custom_strings_from_reasoning(self, conn):
        """End-to-end: a custom string visible only in ``detail.reasoning``
        must be redacted by the custom-strings engine at share time. If
        the constants typo regresses to ``reason``, this fails."""
        marker = "FOO-LAB-PROJ"
        sess = self._session_with_judge_text("redact-1", custom_marker=marker)
        upsert_sessions(conn, [sess])
        conn.commit()
        redacted, _, _ = apply_share_redactions(
            conn, sess, custom_strings=[marker],
        )
        detail = json.loads(redacted["ai_scoring_detail"])
        assert marker not in detail["reasoning"]
        assert marker not in detail["display_title"]
        assert marker not in detail["summary"]
        assert marker not in detail["ai_learning_summary"]
        assert marker not in json.dumps(detail["ai_failure_evidence"])
        assert marker not in json.dumps(detail["project_areas"])
        assert marker not in redacted["ai_learning_summary"]
        # Enum fields untouched.
        assert detail["task_type"] == "data_analysis"
        assert detail["ai_failure_attribution"] == "agent_caused"

    def test_findings_to_blob_redacts_secret_paraphrased_into_reasoning(self, conn):
        """Apply path: a secret detected in messages is replaced when it
        appears (paraphrased) in ``detail.reasoning`` too."""
        from clawjournal.redaction.secrets import apply_findings_to_blob

        secret = "AKIA0123456789ABCDEF"
        sess = _settled_session("findings-1", content=f"key={secret}")
        sess["ai_scoring_detail"] = json.dumps({
            "reasoning": f"Agent verified the key {secret} works.",
            "ai_failure_evidence": [f"User shared {secret} in chat."],
        })
        upsert_sessions(conn, [sess])
        raw = scan_session_for_findings(sess)
        write_findings_to_db(conn, "findings-1", raw, revision="v1:reasoning")
        conn.commit()

        redacted, n = apply_findings_to_blob(sess, conn, "findings-1")
        detail = json.loads(redacted["ai_scoring_detail"])
        assert secret not in detail["reasoning"]
        assert secret not in detail["ai_failure_evidence"][0]
        assert "[REDACTED_AWS_KEY]" in detail["reasoning"]
        assert "[REDACTED_AWS_KEY]" in detail["ai_failure_evidence"][0]
        # message-level redaction still happens
        assert secret not in redacted["messages"][0]["content"]


def _mock_gate_engines(monkeypatch, *, bl_passes=None, th_passes=None):
    """Enable a real (non-bypassed) share gate with both engines mocked.

    ``bl_passes`` contains each broad convergence scan; ``th_passes``
    contains the initial and optional final live-verification scans. Passes
    beyond either list return no matches. The findings-engine hooks are
    stubbed empty so the apply path never spawns a real subprocess.
    """
    from clawjournal.redaction import betterleaks, trufflehog

    monkeypatch.delenv(trufflehog.SKIP_ENV_VAR, raising=False)
    monkeypatch.delenv(betterleaks.SKIP_ENV_VAR, raising=False)
    monkeypatch.setattr(trufflehog, "is_available", lambda: True)
    monkeypatch.setattr(betterleaks, "is_available", lambda: True)
    monkeypatch.setattr(trufflehog, "_scan_text_for_raw_matches", lambda text: [])
    monkeypatch.setattr(betterleaks, "_scan_text_for_raw_matches", lambda text: [])

    calls = {"bl": 0, "th": 0}

    def fake_bl(path):
        i = calls["bl"]
        calls["bl"] += 1
        raws = bl_passes[i] if bl_passes and i < len(bl_passes) else []
        report = betterleaks.BetterleaksReport(
            scanned_path=str(path), scanned_sha256="sha256:0"
        )
        return report, [dict(r) for r in raws]

    def fake_th(path, *, results="verified,unknown,unverified"):
        # The tiered gate must run TruffleHog verified-only.
        assert results == "verified", f"gate must scan verified-only, got {results!r}"
        i = calls["th"]
        calls["th"] += 1
        raws = th_passes[i] if th_passes and i < len(th_passes) else []
        report = trufflehog.TruffleHogReport(
            scanned_path=str(path), scanned_sha256="sha256:0"
        )
        return report, [dict(r) for r in raws]

    monkeypatch.setattr(betterleaks, "scan_file_with_raws", fake_bl)
    monkeypatch.setattr(trufflehog, "scan_file_with_raws", fake_th)
    return calls


def _legacy_custom_matching_fingerprint(settings):
    """Reproduce the fingerprint written before configured literals matched case."""
    from hashlib import sha256

    old_keys = (
        "custom_strings", "extra_usernames", "excluded_projects", "blocked_domains",
        "allowlist_entries", "source_filter", "enabled_findings_engines",
    )
    payload = {
        key: sorted(json.dumps(item, sort_keys=True, default=str)
                    for item in settings.get(key, []) or [])
        for key in old_keys
    }
    return sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def test_custom_matching_fingerprint_without_literals_is_unchanged():
    from clawjournal.workbench.daemon import _redaction_settings_fingerprint

    settings = {"custom_strings": [], "blocked_domains": ["example.invalid"]}
    assert _redaction_settings_fingerprint(settings) == _legacy_custom_matching_fingerprint(
        settings
    )


class TestSecretScanGate:
    """The post-redaction secret-scan gate is mandatory on every share
    export. Tier semantics: TruffleHog-verified → block; private-key
    rules → review; recognizable unverified tokens → span-redacted and
    the share proceeds; soft/ignored findings → warn-only."""

    RAW = "tok-A1b2C3d4E5f6G7h8I9j0K1l2M3n4"

    def _share(self, conn, content=None):
        sess = _settled_session("sess-1", content=content)
        upsert_sessions(conn, [sess])
        raw = scan_session_for_findings(sess)
        write_findings_to_db(conn, "sess-1", raw, revision="v1:t")
        conn.execute(
            "UPDATE sessions SET findings_revision='v1:t' WHERE session_id='sess-1'"
        )
        conn.commit()
        share_id = create_share(conn, ["sess-1"], note="t")
        return share_id, get_share(conn, share_id)

    @pytest.mark.parametrize("settings_source", ["config", "policy"])
    def test_custom_case_variants_removed_in_finalized_share_zip(
        self, conn, monkeypatch, tmp_path, settings_source,
    ):
        from zipfile import ZipFile
        from clawjournal.workbench import daemon
        from clawjournal.workbench.index import add_policy, get_effective_share_settings

        monkeypatch.setattr(daemon, "CONFIG_DIR", tmp_path)
        calls = _mock_gate_engines(monkeypatch)
        marker = "CJ-T12-PERSONAL-ALPHA"
        session = _settled_session("custom-zip", content=marker.lower())
        session["display_title"] = marker.title()
        session["messages"][0]["thinking"] = marker.title()
        session["messages"][0]["tool_uses"] = [
            {"tool": "Read", "input": {"note": [marker.lower()]}, "output": marker}
        ]
        upsert_sessions(conn, [session])
        config = {}
        if settings_source == "config":
            config["redact_strings"] = [marker]
        else:
            add_policy(conn, "redact_string", marker)
        settings = get_effective_share_settings(conn, config)
        share_id = create_share(conn, ["custom-zip"])
        export_dir, manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), settings,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert error is None
        assert not manifest.get("blocked")
        zip_path, _ = daemon._finalized_share_zip(export_dir)
        with ZipFile(zip_path) as archive:
            row = json.loads(archive.read("sessions.jsonl"))
        assert row["display_title"] == "[REDACTED_CUSTOM]"
        assert row["messages"][0]["content"] == "[REDACTED_CUSTOM]"
        assert row["messages"][0]["thinking"] == "[REDACTED_CUSTOM]"
        tool = row["messages"][0]["tool_uses"][0]
        assert tool["input"]["note"] == ["[REDACTED_CUSTOM]"]
        assert tool["output"] == "[REDACTED_CUSTOM]"
        assert calls == {"bl": 2, "th": 2}

    def _legacy_custom_draft(self, conn, monkeypatch, tmp_path):
        """Build a synthetic pre-fix cache with the mixed-case literal still present."""
        from clawjournal.workbench import daemon
        from clawjournal.workbench.index import get_effective_share_settings

        monkeypatch.setattr(daemon, "CONFIG_DIR", tmp_path)
        calls = _mock_gate_engines(monkeypatch)
        marker = "CJ-T12-PERSONAL-ALPHA"
        session = _settled_session("legacy-custom", content=marker.lower())
        upsert_sessions(conn, [session])
        share_id = create_share(conn, ["legacy-custom"])
        # The old implementation did not redact the lower-case variant. An
        # export without a custom rule produces the same old session bytes.
        settings = get_effective_share_settings(conn, {"redact_strings": [marker]})
        export_dir, manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id),
            dict(settings, custom_strings=[]),
            ai_pii_review_enabled=False,
        )
        assert error is None
        manifest["redaction_settings_fingerprint"] = _legacy_custom_matching_fingerprint(
            settings
        )
        (export_dir / "manifest.json").write_text(json.dumps(manifest))
        prior_payload = (export_dir / "sessions.jsonl").read_bytes()
        assert marker.lower().encode() in prior_payload
        return share_id, settings, export_dir, prior_payload, calls

    def test_legacy_custom_matching_cache_regenerates_mutable_draft(
        self, conn, monkeypatch, tmp_path,
    ):
        from clawjournal.workbench import daemon

        share_id, settings, export_dir, prior_payload, calls = self._legacy_custom_draft(
            conn, monkeypatch, tmp_path
        )
        rebuilt_dir, manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), settings,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert error is None
        assert rebuilt_dir == export_dir
        new_payload = (rebuilt_dir / "sessions.jsonl").read_bytes()
        assert new_payload != prior_payload
        assert json.loads(new_payload)["messages"][0]["content"] == "[REDACTED_CUSTOM]"
        assert manifest["redaction_settings_fingerprint"] != _legacy_custom_matching_fingerprint(
            settings
        )
        assert calls == {"bl": 4, "th": 4}

        cached_dir, cached_manifest, cached_error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), settings,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert cached_error is None
        assert cached_dir == rebuilt_dir
        assert cached_manifest == manifest
        assert calls == {"bl": 4, "th": 4}

    @pytest.mark.parametrize("protected_state", ["completed", "sealed", "submitting"])
    def test_legacy_custom_matching_cache_preserves_completed_and_pending_bytes(
        self, conn, monkeypatch, tmp_path, protected_state,
    ):
        from hashlib import sha256
        from clawjournal.workbench import daemon

        share_id, settings, export_dir, prior_payload, calls = self._legacy_custom_draft(
            conn, monkeypatch, tmp_path
        )
        prior_manifest = (export_dir / "manifest.json").read_bytes()
        zip_path, _ = daemon._finalized_share_zip(export_dir)
        prior_zip = zip_path.read_bytes()
        if protected_state == "completed":
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=?, hosted_receipt_id=?, "
                "bundle_hash=? WHERE share_id=?",
                ("2026-01-01", "synthetic-receipt", sha256(prior_payload).hexdigest(), share_id),
            )
        else:
            conn.execute(
                "UPDATE shares SET submission_channel='auto_weekly', submission_state=?, "
                "sealed_artifact_path=?, sealed_artifact_sha256=? WHERE share_id=?",
                (protected_state, str(zip_path), sha256(prior_zip).hexdigest(), share_id),
            )
        conn.commit()
        reused_dir, _manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), settings,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        if protected_state == "completed":
            assert error is None
            assert reused_dir == export_dir
        else:
            assert error is not None and error["status"] == 409
            assert reused_dir is None
        assert (export_dir / "sessions.jsonl").read_bytes() == prior_payload
        assert (export_dir / "manifest.json").read_bytes() == prior_manifest
        assert zip_path.read_bytes() == prior_zip
        assert calls == {"bl": 2, "th": 2}

    @pytest.mark.parametrize("changed_setting", [
        "custom_strings", "excluded_projects", "blocked_domains",
    ])
    def test_completed_share_cache_stays_readable_after_settings_change(
        self, conn, monkeypatch, tmp_path, changed_setting,
    ):
        """History download serves the sent archive whatever was edited since."""
        from hashlib import sha256
        from clawjournal.workbench import daemon

        share_id, settings, export_dir, prior_payload, calls = self._legacy_custom_draft(
            conn, monkeypatch, tmp_path
        )
        prior_manifest = (export_dir / "manifest.json").read_bytes()
        zip_path, _ = daemon._finalized_share_zip(export_dir)
        prior_zip = zip_path.read_bytes()
        conn.execute(
            "UPDATE shares SET status='shared', shared_at=?, hosted_receipt_id=?, "
            "bundle_hash=? WHERE share_id=?",
            ("2026-01-01", "synthetic-receipt", sha256(prior_payload).hexdigest(), share_id),
        )
        conn.commit()
        later = dict(settings)
        later[changed_setting] = [*settings[changed_setting], {
            "custom_strings": "LATER-ADDED-LITERAL",
            "excluded_projects": "claude:demo",
            "blocked_domains": "later.example.invalid",
        }[changed_setting]]
        assert daemon._redaction_settings_fingerprint(later) not in {
            daemon._redaction_settings_fingerprint(settings),
            _legacy_custom_matching_fingerprint(settings),
        }

        reused_dir, manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), later,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert error is None
        assert reused_dir == export_dir
        assert [row["session_id"] for row in manifest["sessions"]] == ["legacy-custom"]
        assert (export_dir / "sessions.jsonl").read_bytes() == prior_payload
        assert (export_dir / "manifest.json").read_bytes() == prior_manifest
        assert zip_path.read_bytes() == prior_zip
        assert calls == {"bl": 2, "th": 2}

    @pytest.mark.parametrize("state", ["sealed", "submitting"])
    def test_pending_recurring_artifact_cannot_be_reexported_locally(
        self, conn, monkeypatch, tmp_path, state,
    ):
        from hashlib import sha256
        from clawjournal.workbench import daemon

        share_id, settings, export_dir, prior_payload, calls = self._legacy_custom_draft(
            conn, monkeypatch, tmp_path
        )
        prior_manifest = (export_dir / "manifest.json").read_bytes()
        zip_path, _ = daemon._finalized_share_zip(export_dir)
        prior_zip = zip_path.read_bytes()
        conn.execute(
            "UPDATE shares SET submission_channel='auto_weekly', submission_state=?, "
            "sealed_artifact_path=?, sealed_artifact_sha256=? WHERE share_id=?",
            (state, str(zip_path), sha256(prior_zip).hexdigest(), share_id),
        )
        conn.commit()
        share = get_share(conn, share_id)
        _, result = export_share_to_disk(
            conn, share_id, share, custom_strings=settings["custom_strings"],
            copy_completed_artifact=True,
        )
        assert result.get("blocked") is True
        assert result.get("block_reason") == "pending_recurring_submission"
        assert get_share(conn, share_id) == share
        assert (export_dir / "sessions.jsonl").read_bytes() == prior_payload
        assert (export_dir / "manifest.json").read_bytes() == prior_manifest
        assert zip_path.read_bytes() == prior_zip
        assert calls == {"bl": 2, "th": 2}

    @pytest.mark.parametrize("missing_marker", [
        "antigravity_model_privacy_version", "antigravity_ownership_verified",
    ])
    def test_antigravity_guards_invalidate_old_unsubmitted_cache(
        self, conn, monkeypatch, tmp_path, missing_marker,
    ):
        from clawjournal.workbench import daemon
        from clawjournal.workbench.index import get_effective_share_settings

        monkeypatch.setattr(daemon, "CONFIG_DIR", tmp_path)
        calls = _mock_gate_engines(monkeypatch)
        marker = "CJ-T12-PERSONAL-ALPHA"
        session = _settled_session("legacy-agy-model", content="public synthetic prompt")
        session.update(source="antigravity", model=marker.lower(),
                       project_memberships=["antigravity:demo"])
        session["messages"].append({"role": "assistant", "content": "reply",
                                    "extra": {"antigravity_model": marker.lower()}})
        upsert_sessions(conn, [session])
        share_id = create_share(conn, ["legacy-agy-model"])
        settings = get_effective_share_settings(conn, {"redact_strings": [marker]})
        export_dir, manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), dict(settings, custom_strings=[]),
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert error is None
        # Phase 3 cached the newly exported metadata without custom literal
        # checks even when its configured-literal fingerprint was current.
        manifest["redaction_settings_fingerprint"] = daemon._redaction_settings_fingerprint(settings)
        manifest.update(antigravity_model_privacy_version=1, antigravity_ownership_verified=True)
        manifest.pop(missing_marker)
        (export_dir / "manifest.json").write_text(json.dumps(manifest))
        assert marker.lower().encode() in (export_dir / "sessions.jsonl").read_bytes()

        _, current_manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), settings,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert error is None
        assert marker.lower().encode() not in (export_dir / "sessions.jsonl").read_bytes()
        assert current_manifest["antigravity_model_privacy_version"] == 1
        assert current_manifest["antigravity_ownership_verified"] is True
        assert calls == {"bl": 4, "th": 4}

    @pytest.mark.parametrize("route,state", [
        ("hosted", "sealed"), ("hosted", "submitting"),
        ("self_hosted", "sealed"), ("self_hosted", "submitting"),
        ("self_hosted", "completed"),
    ])
    def test_legacy_custom_matching_artifact_cannot_post_via_manual_route(
        self, conn, monkeypatch, tmp_path, route, state,
    ):
        from email.parser import BytesParser
        from email.policy import default
        from hashlib import sha256
        from io import BytesIO
        from zipfile import ZipFile
        from clawjournal.workbench import daemon

        share_id, settings, export_dir, prior_payload, calls = self._legacy_custom_draft(
            conn, monkeypatch, tmp_path
        )
        if route == "self_hosted":
            # Legacy CLI ingest supplied its settings directly, with no
            # enabled_findings_engines entry in the old fingerprint.
            settings["enabled_findings_engines"] = []
            manifest_file = export_dir / "manifest.json"
            manifest = json.loads(manifest_file.read_bytes())
            manifest["redaction_settings_fingerprint"] = _legacy_custom_matching_fingerprint(
                settings
            )
            manifest_file.write_text(json.dumps(manifest))
        prior_manifest = (export_dir / "manifest.json").read_bytes()
        zip_path, _ = daemon._finalized_share_zip(export_dir)
        prior_zip = zip_path.read_bytes()
        if state == "completed":
            conn.execute(
                "UPDATE shares SET status='shared', shared_at=?, bundle_hash=? WHERE share_id=?",
                ("2026-01-01", sha256(prior_payload).hexdigest(), share_id),
            )
        else:
            conn.execute(
                "UPDATE shares SET submission_channel='auto_weekly', submission_state=?, "
                "sealed_artifact_path=?, sealed_artifact_sha256=? WHERE share_id=?",
                (state, str(zip_path), sha256(prior_zip).hexdigest(), share_id),
            )
        conn.commit()
        before = get_share(conn, share_id)
        monkeypatch.setattr(daemon, "load_config", lambda: {"redact_strings": settings["custom_strings"]})
        monkeypatch.setattr(daemon, "_ensure_hosted_upload_token", lambda: ("synthetic@example.invalid", "synthetic"))
        monkeypatch.setattr(daemon, "_ensure_self_hosted_upload_credentials", lambda: ("synthetic@example.invalid", "synthetic"))
        monkeypatch.setattr(daemon, "_SHARE_INGEST_URL", "https://synthetic.invalid")
        monkeypatch.setattr(daemon, "_fetch_hosted_share_capabilities", lambda: {"submissions_open": True})
        monkeypatch.setattr(daemon, "_synchronize_manual_share_lineage", lambda *args, **kwargs: {"supported": False})
        posts_with_unredacted_literal = []

        def inspect_post(req, **kwargs):
            message = BytesParser(policy=default).parsebytes(
                ("Content-Type: " + req.get_header("Content-type") + "\r\n\r\n").encode()
                + req.data
            )
            parts = {part.get_param("name", header="content-disposition"):
                     part.get_payload(decode=True) for part in message.iter_parts()}
            if route == "hosted":
                with ZipFile(BytesIO(parts["bundle"])) as archive:
                    payload = archive.read("sessions.jsonl")
            else:
                payload = parts["sessions"]
            posts_with_unredacted_literal.append(b"cj-t12-personal-alpha" in payload)
            raise OSError("synthetic transport stop, no network")

        monkeypatch.setattr(daemon.urllib.request, "urlopen", inspect_post)
        if route == "hosted":
            result = daemon.submit_share_to_hosted(
                conn, share_id, settings=settings, accept_terms=True,
                ownership_certification=True, consent_version="synthetic",
                retention_policy_version="synthetic", ai_pii_review_enabled=False,
            )
        else:
            result = daemon.upload_share_to_self_hosted_ingest(
                conn, share_id, force=state == "completed",
                custom_strings=settings["custom_strings"],
                source_filter=settings.get("source_filter"),
            )
        assert posts_with_unredacted_literal == []
        assert result.get("status") == 409
        assert get_share(conn, share_id) == before
        assert (export_dir / "sessions.jsonl").read_bytes() == prior_payload
        assert (export_dir / "manifest.json").read_bytes() == prior_manifest
        assert zip_path.read_bytes() == prior_zip
        assert calls == {"bl": 2, "th": 2}

    def test_legacy_custom_matching_cache_rebuild_respects_stale_revision(
        self, conn, monkeypatch, tmp_path,
    ):
        from clawjournal.workbench import daemon

        share_id, settings, export_dir, prior_payload, calls = self._legacy_custom_draft(
            conn, monkeypatch, tmp_path
        )
        prior_manifest = (export_dir / "manifest.json").read_bytes()
        upsert_sessions(conn, [_settled_session("legacy-custom", content="new revision")])
        _dir, _manifest, error = daemon._prepare_share_export_for_upload(
            conn, share_id, get_share(conn, share_id), settings,
            reuse_finalized=True, ai_pii_review_enabled=False,
        )
        assert error is not None
        assert error["block_reason"] == "revision_conflict"
        assert (export_dir / "sessions.jsonl").read_bytes() == prior_payload
        assert (export_dir / "manifest.json").read_bytes() == prior_manifest
        assert calls == {"bl": 2, "th": 2}

    def _status(self, conn, share_id):
        return conn.execute(
            "SELECT status FROM shares WHERE share_id = ?", (share_id,)
        ).fetchone()["status"]

    def test_clean_scan_advances_share_status(self, conn, monkeypatch):
        calls = _mock_gate_engines(monkeypatch)
        share_id, share = self._share(conn)
        export_dir, manifest = export_share_to_disk(conn, share_id, share)
        assert export_dir is not None
        assert manifest.get("blocked") is not True
        assert self._status(conn, share_id) in ("shared", "exported")
        assert manifest["redaction_summary"]["trufflehog"]["findings"] == 0
        scan = manifest["redaction_summary"]["secret_scan"]
        assert scan["findings"] == 0
        assert scan["converged"] is True
        assert calls == {"bl": 1, "th": 1}
        assert (export_dir / "trufflehog.json").exists()
        assert (export_dir / "secret-scan.json").exists()

    def test_first_share_after_update_auto_installs_new_scanner(
        self,
        conn,
        monkeypatch,
        tmp_path,
    ):
        """An existing install must recover when an update adds Betterleaks.

        This models a participant whose ClawJournal checkout fast-forwarded to
        the mandatory Betterleaks gate, but whose old installer had only put
        TruffleHog on the machine.  The first package preflight installs the
        newly required managed scanner and then completes the same share.
        """
        from clawjournal.redaction import betterleaks, betterleaks_install
        from clawjournal.workbench.daemon import _prepare_share_export_for_upload

        _mock_gate_engines(monkeypatch)
        managed = tmp_path / "managed-bin" / "betterleaks"
        scanner_state = {"available": False}
        installs = []
        monkeypatch.setattr(
            betterleaks,
            "is_available",
            lambda: scanner_state["available"],
        )
        monkeypatch.setattr(betterleaks, "managed_binary_path", lambda: managed)
        monkeypatch.setattr(
            betterleaks,
            "resolve_binary",
            lambda: str(managed) if scanner_state["available"] else None,
        )

        def install_betterleaks(**_kwargs):
            installs.append("betterleaks")
            scanner_state["available"] = True
            return {"status": "installed", "version": "1.6.1"}

        monkeypatch.setattr(betterleaks_install, "install", install_betterleaks)
        share_id, share = self._share(conn, content="ordinary trace content")
        settings = {
            "custom_strings": [],
            "extra_usernames": [],
            "excluded_projects": [],
            "blocked_domains": [],
            "allowlist_entries": [],
            "source_filter": None,
            "ai_pii_review_enabled": False,
        }

        export_dir, manifest, error = _prepare_share_export_for_upload(
            conn,
            share_id,
            share,
            settings,
        )

        assert error is None
        assert installs == ["betterleaks"]
        assert export_dir is not None
        assert manifest.get("blocked") is not True
        assert (export_dir / "manifest.json").exists()

    def test_finalized_export_reuse_does_not_require_live_scanners(
        self,
        conn,
        monkeypatch,
        tmp_path,
    ):
        from clawjournal.workbench import daemon as daemon_module
        from clawjournal.workbench.daemon import _prepare_share_export_for_upload

        monkeypatch.setattr(daemon_module, "CONFIG_DIR", tmp_path)
        _mock_gate_engines(monkeypatch)
        share_id, share = self._share(conn, content="ordinary trace content")
        settings = {
            "custom_strings": [],
            "extra_usernames": [],
            "excluded_projects": [],
            "blocked_domains": [],
            "allowlist_entries": [],
            "source_filter": None,
            "ai_pii_review_enabled": False,
        }

        export_dir, manifest, error = _prepare_share_export_for_upload(
            conn,
            share_id,
            share,
            settings,
            reuse_finalized=True,
        )
        assert error is None
        assert export_dir is not None
        assert manifest.get("blocked") is not True

        def unexpected_preflight(**_kwargs):
            raise AssertionError("finalized export reuse must not require scanners")

        monkeypatch.setattr(
            "clawjournal.redaction.scanner_install.ensure_share_scanners",
            unexpected_preflight,
        )

        cached_dir, cached_manifest, cached_error = _prepare_share_export_for_upload(
            conn,
            share_id,
            share,
            settings,
            reuse_finalized=True,
        )

        assert cached_error is None
        assert cached_dir == export_dir
        assert cached_manifest == manifest

    def test_finalized_export_reuse_survives_a_skipped_session(
        self,
        conn,
        monkeypatch,
        tmp_path,
    ):
        """A session the export skipped must not defeat the lineage check.

        `excluded_projects` filters sessions out of the bundle at export time,
        so the manifest carries a subset of the share's rows. Comparing the two
        sets for equality made every seal / download / submit rebuild the
        artifact — re-running the gate and the AI-PII pass, so the bytes the
        participant reviewed were not the bytes submitted.
        """
        from clawjournal.workbench import daemon as daemon_module
        from clawjournal.workbench.daemon import _prepare_share_export_for_upload

        monkeypatch.setattr(daemon_module, "CONFIG_DIR", tmp_path)
        _mock_gate_engines(monkeypatch)

        kept = _settled_session("sess-keep", content="ordinary trace content")
        dropped = _settled_session("sess-drop", content="ordinary trace content")
        dropped["project"] = "excluded-demo"
        upsert_sessions(conn, [kept, dropped])
        conn.commit()
        share_id = create_share(conn, ["sess-keep", "sess-drop"], note="t")
        share = get_share(conn, share_id)
        settings = {
            "custom_strings": [],
            "extra_usernames": [],
            "excluded_projects": ["claude:excluded-demo"],
            "blocked_domains": [],
            "allowlist_entries": [],
            "source_filter": None,
            "ai_pii_review_enabled": False,
        }

        export_dir, manifest, error = _prepare_share_export_for_upload(
            conn,
            share_id,
            share,
            settings,
            reuse_finalized=True,
        )
        assert error is None
        assert export_dir is not None
        assert [item["session_id"] for item in manifest["sessions"]] == ["sess-keep"]

        def unexpected_rebuild(*_args, **_kwargs):
            raise AssertionError("skipped session must not force a rebuild")

        monkeypatch.setattr(daemon_module, "export_share_to_disk", unexpected_rebuild)

        cached_dir, cached_manifest, cached_error = _prepare_share_export_for_upload(
            conn,
            share_id,
            share,
            settings,
            reuse_finalized=True,
        )

        assert cached_error is None
        assert cached_dir == export_dir
        assert cached_manifest == manifest

    def test_rescan_excludes_newly_identified_workspace_from_sealed_share(
        self, conn, monkeypatch, tmp_path,
    ):
        from clawjournal.workbench import daemon

        monkeypatch.setattr(daemon, "CONFIG_DIR", tmp_path)
        _mock_gate_engines(monkeypatch)
        kept = _settled_session("keep", content="Keep this trace.")
        mixed = _settled_session("mixed", content="Review both folders.")
        mixed.update(source="antigravity", project="antigravity:public",
                     project_memberships=["antigravity:public"])
        upsert_sessions(conn, [kept, mixed])
        share_id = create_share(conn, ["keep", "mixed"], note="scope test")
        share = get_share(conn, share_id)
        settings = daemon.get_effective_share_settings(conn, {"excluded_projects": ["antigravity:private"]})

        def package():
            _, manifest, error = daemon._prepare_share_export_for_upload(
                conn, share_id, share, settings, reuse_finalized=True,
            )
            assert error is None
            return {row["session_id"] for row in manifest["sessions"]}

        assert package() == {"keep", "mixed"}
        mixed["project_memberships"].append("antigravity:private")
        upsert_sessions(conn, [mixed])
        # A rescan can update workspace ownership after sealing or during upload preparation.
        blocked = daemon._final_manual_share_egress_gate(
            conn, share_id, ["keep", "mixed"], None, packaged_session_ids=["keep", "mixed"],
            excluded_projects=settings["excluded_projects"],
        )
        assert blocked is not None and blocked["status"] == 409
        assert package() == {"keep"}

    def test_finalized_export_reuse_rejects_a_rebased_predecessor(
        self,
        conn,
        monkeypatch,
        tmp_path,
    ):
        """Rebinding the predecessor must still invalidate the sealed bundle."""
        from clawjournal.workbench import daemon as daemon_module
        from clawjournal.workbench.daemon import _load_finalized_share_export

        monkeypatch.setattr(daemon_module, "CONFIG_DIR", tmp_path)
        _mock_gate_engines(monkeypatch)
        share_id, share = self._share(conn, content="ordinary trace content")
        settings = {
            "custom_strings": [],
            "extra_usernames": [],
            "excluded_projects": [],
            "blocked_domains": [],
            "allowlist_entries": [],
            "source_filter": None,
            "ai_pii_review_enabled": False,
        }

        export_dir, manifest, error = daemon_module._prepare_share_export_for_upload(
            conn,
            share_id,
            share,
            settings,
            reuse_finalized=True,
        )
        assert error is None
        assert export_dir is not None
        sealed = manifest["sessions"][0]

        fingerprint = manifest["redaction_settings_fingerprint"]
        unchanged = _load_finalized_share_export(
            share_id,
            ai_pii=None,
            expected_fingerprint=fingerprint,
            expected_lineage={
                sealed["session_id"]: (
                    sealed["revision_hash"],
                    sealed["replaces_revision_hash"],
                ),
            },
        )
        assert unchanged is not None

        rebased = _load_finalized_share_export(
            share_id,
            ai_pii=None,
            expected_fingerprint=fingerprint,
            expected_lineage={
                sealed["session_id"]: (
                    sealed["revision_hash"],
                    "sha256:" + ("b" * 64),
                ),
            },
        )
        assert rebased is None

    def test_unverified_token_is_redacted_and_share_advances(self, conn, monkeypatch):
        # The headline behavior change: a recognizable-but-unverified
        # token no longer rejects the session — the exact span is
        # replaced and the share ships.
        calls = _mock_gate_engines(
            monkeypatch,
            bl_passes=[[{
                "raw": self.RAW, "rule_id": "slack-bot-token",
                "entropy": 4.4, "line": 1,
            }]],
        )
        share_id, share = self._share(conn, content=f"leak {self.RAW} in log")
        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert export_dir is not None
        assert manifest.get("blocked") is not True
        assert self._status(conn, share_id) in ("shared", "exported")
        body = (export_dir / "sessions.jsonl").read_text()
        assert self.RAW not in body
        assert "[REDACTED_SLACK_BOT_TOKEN]" in body
        scan = manifest["redaction_summary"]["secret_scan"]
        # The raw can occur more than once in the exported line (e.g.
        # message content plus a derived preview field) — every
        # occurrence is replaced and counted.
        assert scan["gate_redactions"] >= 1
        assert scan["tier_counts"].get("redact") == 1
        assert scan["converged"] is True
        assert calls == {"bl": 2, "th": 2}
        # Folded into the manifest counters and the per-session entry.
        assert (
            manifest["redaction_summary"]["by_type"]["gate_secret_scan"]
            == scan["gate_redactions"]
        )
        assert manifest["sessions"][0]["gate_redactions"] == scan["gate_redactions"]
        # The redacted line is still valid JSON.
        json.loads(body.splitlines()[0])

    def test_verified_credential_blocks_and_does_not_advance(self, conn, monkeypatch):
        calls = _mock_gate_engines(
            monkeypatch,
            th_passes=[[{
                "raw": self.RAW, "detector": "GitHub",
                "status": "verified", "line": 1,
            }]],
        )
        share_id, share = self._share(conn, content=f"leak {self.RAW}")
        pre_status = self._status(conn, share_id)

        export_dir, manifest = export_share_to_disk(conn, share_id, share)
        assert export_dir is not None
        assert manifest["blocked"] is True
        assert manifest["block_reason"] == "secret-scan-findings"
        assert "block" in manifest["block_message"]
        assert self._status(conn, share_id) == pre_status
        blocked = manifest["blocked_sessions"]
        assert blocked[0]["session_id"] == "sess-1"
        finding = blocked[0]["findings"][0]
        assert finding["tier"] == "block"
        assert finding["engine"] == "trufflehog"
        assert finding["detector"] == "GitHub"  # legacy key preserved
        # Defense in depth: even a blocked export's on-disk artifact
        # has the live credential redacted.
        assert self.RAW not in (export_dir / "sessions.jsonl").read_text()
        assert calls == {"bl": 2, "th": 2}
        disk = json.loads((export_dir / "manifest.json").read_text())
        assert disk["blocked"] is True

    def test_final_verification_catches_credential_revealed_by_rewrite(
        self, conn, monkeypatch
    ):
        prefix = "wrapper-prefix-"
        calls = _mock_gate_engines(
            monkeypatch,
            bl_passes=[[
                {
                    "raw": prefix,
                    "rule_id": "slack-bot-token",
                    "entropy": 4.4,
                    "line": 1,
                }
            ]],
            th_passes=[[], [
                {
                    "raw": self.RAW,
                    "detector": "GitHub",
                    "status": "verified",
                    "line": 1,
                }
            ]],
        )
        share_id, share = self._share(
            conn, content=f"nested {prefix}{self.RAW}"
        )

        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert manifest["blocked"] is True
        assert calls == {"bl": 2, "th": 2}
        assert self.RAW not in (export_dir / "sessions.jsonl").read_text()
        findings = manifest["blocked_sessions"][0]["findings"]
        assert any(
            finding["engine"] == "trufflehog" and finding["tier"] == "block"
            for finding in findings
        )

    def test_final_verification_error_fails_closed(self, conn, monkeypatch):
        from clawjournal.redaction import trufflehog

        _mock_gate_engines(
            monkeypatch,
            bl_passes=[[
                {
                    "raw": self.RAW,
                    "rule_id": "slack-bot-token",
                    "entropy": 4.4,
                    "line": 1,
                }
            ]],
        )
        th_calls = 0

        def scan_trufflehog(path, *, results):
            nonlocal th_calls
            th_calls += 1
            report = trufflehog.TruffleHogReport(
                scanned_path=str(path),
                scanned_sha256="sha256:0",
                scan_error=(
                    "verification transport failed" if th_calls == 2 else None
                ),
            )
            return report, []

        monkeypatch.setattr(trufflehog, "scan_file_with_raws", scan_trufflehog)
        share_id, share = self._share(conn, content=f"leak {self.RAW}")

        _export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert th_calls == 2
        assert manifest["blocked"] is True
        assert manifest["block_reason"] == "scanner-error"
        assert "verification transport failed" in manifest["block_message"]

    def test_private_key_rule_requires_review(self, conn, monkeypatch):
        fake_key = "-----BEGIN RSA PRIVATE KEY-----\\nFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE\\n-----END RSA PRIVATE KEY-----"
        _mock_gate_engines(
            monkeypatch,
            bl_passes=[[{
                "raw": fake_key, "rule_id": "private-key",
                "entropy": 3.9, "line": 1,
            }]],
        )
        share_id, share = self._share(conn, content=f"key: {fake_key}")
        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert manifest["blocked"] is True
        assert manifest["block_reason"] == "secret-scan-findings"
        finding = manifest["blocked_sessions"][0]["findings"][0]
        assert finding["tier"] == "review"
        assert finding["rule"] == "private-key"

    def test_ignored_decision_downgrades_to_warn_and_ships(self, conn, monkeypatch):
        # Allowlisting/ignoring a value used to make the redactor skip
        # it and the gate then re-found and blocked it. Now it warns.
        _mock_gate_engines(
            monkeypatch,
            bl_passes=[[{
                "raw": self.RAW, "rule_id": "slack-bot-token",
                "entropy": 4.4, "line": 1,
            }]],
        )
        share_id, share = self._share(conn, content=f"keep {self.RAW}")
        conn.execute(
            "INSERT INTO findings (finding_id, session_id, revision, engine, rule,"
            " entity_type, entity_hash, entity_length, field, message_index,"
            " offset, length, confidence, status, decided_by, created_at)"
            " VALUES ('f-allow', 'sess-1', 'v1:t', 'betterleaks', 'slack-bot-token',"
            " 'slack-bot-token', ?, ?, 'content', 0, 5, ?, 0.9, 'ignored', 'user',"
            " '2026-07-01T00:00:00+00:00')",
            (hash_entity(self.RAW), len(self.RAW), len(self.RAW)),
        )
        conn.commit()

        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert manifest.get("blocked") is not True
        assert self._status(conn, share_id) in ("shared", "exported")
        # The ignored value survives in the bundle (user's standing
        # decision) and is recorded as a warning.
        assert self.RAW in (export_dir / "sessions.jsonl").read_text()
        scan = manifest["redaction_summary"]["secret_scan"]
        assert scan["tier_counts"].get("warn") == 1
        assert scan["examples"][0]["tier_reason"] == "decision_ignored"

    def test_allowlisted_but_verified_requires_review(self, conn, monkeypatch):
        # A confirmed-live credential never ships silently, even when
        # the user allowlisted the value — it earns a human checkpoint
        # instead of a hard wall.
        _mock_gate_engines(
            monkeypatch,
            th_passes=[[{
                "raw": self.RAW, "detector": "GitHub",
                "status": "verified", "line": 1,
            }]],
        )
        share_id, share = self._share(conn, content=f"keep {self.RAW}")
        conn.execute(
            "INSERT INTO findings (finding_id, session_id, revision, engine, rule,"
            " entity_type, entity_hash, entity_length, field, message_index,"
            " offset, length, confidence, status, decided_by, created_at)"
            " VALUES ('f-allow', 'sess-1', 'v1:t', 'trufflehog', 'GitHub',"
            " 'GitHub', ?, ?, 'content', 0, 5, ?, 1.0, 'ignored', 'allowlist',"
            " '2026-07-01T00:00:00+00:00')",
            (hash_entity(self.RAW), len(self.RAW), len(self.RAW)),
        )
        conn.commit()

        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert manifest["blocked"] is True
        finding = manifest["blocked_sessions"][0]["findings"][0]
        assert finding["tier"] == "review"
        scan = manifest["redaction_summary"]["secret_scan"]
        assert scan["examples"][0]["tier_reason"] == "allowlisted_but_verified"

    def test_soft_rule_warns_and_ships(self, conn, monkeypatch):
        _mock_gate_engines(
            monkeypatch,
            bl_passes=[[{
                "raw": self.RAW, "rule_id": "generic-api-key",
                "entropy": 4.4, "line": 1,
            }]],
        )
        share_id, share = self._share(conn, content=f"cfg {self.RAW}")
        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert manifest.get("blocked") is not True
        scan = manifest["redaction_summary"]["secret_scan"]
        assert scan["tier_counts"].get("warn") == 1
        assert scan["examples"][0]["tier_reason"] == "soft_rule"

    def test_non_convergent_redaction_escalates_to_review(self, conn, monkeypatch):
        # An engine that keeps reporting the same finding after redaction
        # (placeholder collision, scanner quirk) must never loop forever
        # or silently ship — the stragglers escalate to review.
        finding = {
            "raw": self.RAW, "rule_id": "slack-bot-token",
            "entropy": 4.4, "line": 1,
        }
        _mock_gate_engines(
            monkeypatch, bl_passes=[[finding], [finding], [finding], [finding]]
        )
        share_id, share = self._share(conn, content=f"leak {self.RAW}")
        export_dir, manifest = export_share_to_disk(conn, share_id, share)

        assert manifest["blocked"] is True
        scan = manifest["redaction_summary"]["secret_scan"]
        assert scan["converged"] is False
        assert scan["rescan_passes"] == 3
        entry = manifest["blocked_sessions"][0]["findings"][0]
        assert entry["tier"] == "review"

    def test_missing_binary_blocks_with_install_hint(self, conn, monkeypatch):
        from clawjournal.redaction import betterleaks, trufflehog

        monkeypatch.delenv(trufflehog.SKIP_ENV_VAR, raising=False)
        monkeypatch.delenv(betterleaks.SKIP_ENV_VAR, raising=False)
        monkeypatch.setattr(trufflehog, "is_available", lambda: True)
        monkeypatch.setattr(betterleaks, "is_available", lambda: False)
        monkeypatch.setattr(trufflehog, "_scan_text_for_raw_matches", lambda text: [])

        share_id, share = self._share(conn)
        export_dir, manifest = export_share_to_disk(conn, share_id, share)
        assert manifest["blocked"] is True
        assert manifest["block_reason"] == "scanner-not-installed"
        assert "clawjournal betterleaks install" in manifest["block_message"]

    def test_scan_error_blocks_with_deterministic_reason(self, conn, monkeypatch):
        from clawjournal.redaction import betterleaks, trufflehog

        _mock_gate_engines(monkeypatch)
        monkeypatch.setattr(
            betterleaks,
            "scan_file_with_raws",
            lambda path: (
                betterleaks.BetterleaksReport(
                    scanned_path=str(path),
                    scanned_sha256="sha256:0",
                    scan_error="unexpected exit status 2",
                ),
                [],
            ),
        )
        share_id, share = self._share(conn)
        pre_status = self._status(conn, share_id)

        export_dir, manifest = export_share_to_disk(conn, share_id, share)
        assert export_dir is not None
        assert manifest["blocked"] is True
        assert manifest["block_reason"] == "scanner-error"
        assert "unexpected exit status 2" in manifest["block_message"]
        assert self._status(conn, share_id) == pre_status
        assert (export_dir / "secret-scan.json").exists()

    def test_bypass_env_var_recorded_in_manifest(self, conn):
        # Autouse fixture sets the bypass vars — verify the manifest
        # records the bypass so reviewers can tell scanned shares from
        # bypassed ones.
        share_id, share = self._share(conn)
        export_dir, manifest = export_share_to_disk(conn, share_id, share)
        assert manifest.get("blocked") is not True
        scan = manifest["redaction_summary"]["secret_scan"]
        assert scan["bypassed"] is True
        assert manifest["redaction_summary"]["trufflehog"]["bypassed"] is True


@pytest.mark.parametrize("compact", [True, False])
@pytest.mark.parametrize("scope", [None, "[]", "{", '["antigravity:other"]'])
def test_antigravity_share_rejects_missing_or_conflicting_index_scope(conn, compact, scope):
    from clawjournal.workbench import index

    index.upsert_sessions(conn, [_antigravity_session("reviewed", compact=compact)])
    assert not index.antigravity_ownership_blockers(conn, ["reviewed"])
    with conn:
        conn.execute("UPDATE sessions SET project_memberships = ? WHERE session_id = 'reviewed'", (scope,))
    assert index.antigravity_ownership_blockers(conn, ["reviewed"])
    assert not index.get_share_ready_stats(conn, include_unapproved=True)["sessions"]
    with pytest.raises(index.RevisionConflictError):
        index.create_share(conn, ["reviewed"])


def test_empty_workspace_lists_are_not_proof_even_if_both_match(conn):
    from clawjournal.workbench import index

    trace = _antigravity_session("empty", compact=True)
    trace["project_memberships"] = []
    index.upsert_sessions(conn, [trace])
    assert index.antigravity_ownership_blockers(conn, ["empty"])
    assert not index.get_session_detail(conn, "empty").get("_antigravity_compact_ownership_verified")
