from contextlib import contextmanager
import copy
from datetime import timedelta
import json
import os
import subprocess

import pytest

import recovery
import recovery_phase4 as phase
import recovery_target as target
from test_recovery import ARCHIVE, approve, fake_tools, setup


CANDIDATE_ID = "dpg-newdb-b"
RUNNING_ID = "dpg-synthetic-a"
WEB_SERVICE = "srv-synthetic"
COMMIT = "1" * 40


@pytest.fixture
def scenario(setup, monkeypatch, tmp_path):
    approve(setup)
    fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    _, _, source = recovery.existing(setup.folder, ARCHIVE)
    recovery.save_operation(setup.folder, source, recovery.RESTORE_SUFFIX, {
        "status": "matched", "comparison": "matched", "problems": [],
        "isolated": source["snapshot"] | {"sequence_states": []},
        "archive_versions": recovery.recorded_archive_versions(source),
    })
    candidate = tmp_path / "candidate"
    candidate.mkdir(mode=0o700)
    config = candidate / "pg_service.conf"
    config.write_text("[new_candidate]\nhost=dpg-newdb-b.example-postgres.render.com\n"
                      "dbname=bakery_future\nuser=owner\nsslmode=verify-full\n")
    config.chmod(0o600)
    (candidate / "pgpass").touch(mode=0o600)
    directory, profile = phase.candidate_preview(candidate, "new_candidate")
    phase.register(setup.settings, directory, profile, confirmed_id=CANDIDATE_ID)
    detected = {"identity": {"database": "bakery_future", "address": "192.0.2.24", "port": 5432,
                             "version_num": 180007, "role": "owner", "role_oid": 9, "database_oid": 5,
                             "tls": True, "owns_database": True, "superuser": False, "can_create": True},
                "empty": True, "exclusive": True}
    monkeypatch.setattr(target, "probe", lambda candidate, env: copy.deepcopy(detected))
    monkeypatch.setattr(phase.recovery_restore, "verify_archive",
                        lambda archive, row, key: recovery.recorded_archive_versions(row))
    writes = []

    def restore(candidate, identity, archive, key, env, private_dir):
        assert candidate == profile
        assert archive.parent.parent == private_dir
        assert archive.read_bytes() == (setup.folder / ARCHIVE).read_bytes()
        assert identity == detected["identity"]
        writes.append("restored")
        detected["empty"] = False

    monkeypatch.setattr(target, "restore", restore)
    monkeypatch.setattr(target, "compare", lambda *args: ("matched", [], 1))
    return setup, config, detected, writes, source


def prepare(scenario):
    setup, _, _, _, source = scenario
    return phase.prepare(setup.settings, CANDIDATE_ID, ARCHIVE, running_id=RUNNING_ID, mode="planned",
                         freeze_at=source["started_at"])


def execute(scenario, plan, confirmation=None):
    return phase.execute(scenario[0].settings, plan["id"],
                         confirmation if confirmation is not None else phase.confirm_restore_text(plan))


def test_approval_bound_to_target_and_generation_then_separate_web_approvals(scenario):
    plan = prepare(scenario)
    with pytest.raises(recovery.RecoveryError, match="最終承認"):
        execute(scenario, plan, "dpg-wrong-a")
    assert scenario[3] == []
    matched = execute(scenario, plan)
    assert matched["stage"] == "matched"
    assert [item["stage"] for item in matched["history"]] == ["prepared", "restore_started", "restored", "matched"]
    assert scenario[3] == ["restored"]
    assert phase.public_status(matched)["バックアップ取得元"] == "bakery_test"
    assert "password" not in json.dumps(matched)
    with pytest.raises(recovery.RecoveryError, match="工程"):
        phase.cutover(scenario[0].settings, matched["id"], "approve-deploy", "ignored")
    current = matched
    for action in phase.CUTOVER:
        confirmed, _ = phase.cutover_confirmation(current, action, WEB_SERVICE, COMMIT)
        current = phase.cutover(scenario[0].settings, matched["id"], action, confirmed,
                                service=WEB_SERVICE, commit=COMMIT)
    assert current["stage"] == "writes_resumed"
    assert scenario[3] == ["restored"]
    assert current["history"][-1]["web"] == {"service": WEB_SERVICE, "commit": COMMIT}


@pytest.mark.parametrize("condition", ["existing", "other_session", "same_endpoint", "setting_drift", "expired",
                                       "usb_changed", "restored_metadata_changed"])
def test_failed_preconditions_do_not_start_writes(scenario, monkeypatch, condition):
    setup, config, detected, writes, source = scenario
    plan = prepare(scenario)
    if condition == "existing":
        detected["empty"] = False
    elif condition == "other_session":
        detected["exclusive"] = False
    elif condition == "same_endpoint":
        detected["identity"]["address"] = "192.0.2.18"
    elif condition == "setting_drift":
        config.write_text(config.read_text().replace("user=owner", "user=other"))
    elif condition == "expired":
        later = phase.timestamp(recovery.now()) + timedelta(hours=1)
        monkeypatch.setattr(recovery, "now", lambda: later.isoformat())
    elif condition == "usb_changed":
        (setup.destination / ARCHIVE).write_bytes(b"changed")
    else:
        recovery.save_operation(setup.folder, source, recovery.RESTORE_SUFFIX, {
            "status": "validated", "comparison": "unavailable", "problems": [],
        })
    with pytest.raises(recovery.RecoveryError):
        execute(scenario, plan)
    assert writes == []
    assert phase.status(plan["id"])["stage"] == "prepared"


def test_uncertain_commit_only_rechecks_and_never_replays(scenario, monkeypatch):
    plan = prepare(scenario)

    def lost_response(*args):
        scenario[2]["empty"] = False
        scenario[3].append("restored")
        raise subprocess.TimeoutExpired("fixture-only", 1)

    monkeypatch.setattr(target, "restore", lost_response)
    with pytest.raises(recovery.RecoveryError, match="復元結果が確定できない"):
        execute(scenario, plan)
    assert phase.status(plan["id"])["stage"] == "restore_uncertain"
    with pytest.raises(recovery.RecoveryError, match="最終承認"):
        execute(scenario, plan)
    resumed = phase.resume(plan["id"])
    assert resumed["stage"] == "matched"
    assert scenario[3] == ["restored"]


def test_cutover_rejects_post_capture_changes_and_unmatched_candidate(scenario, monkeypatch):
    row = execute(scenario, prepare(scenario))
    approve_text, _ = phase.cutover_confirmation(row, "approve-environment", WEB_SERVICE, COMMIT)

    @contextmanager
    def changed_source(*args):
        altered = copy.deepcopy(scenario[4]["snapshot"])
        altered["tables"][0]["rows"] += 1
        yield "fixture", altered

    with monkeypatch.context() as patch:
        patch.setattr(phase.recovery_snapshot, "capture", changed_source)
        with pytest.raises(recovery.RecoveryError, match="取得後の差分"):
            phase.cutover(scenario[0].settings, row["id"], "approve-environment", approve_text,
                          service=WEB_SERVICE, commit=COMMIT)
    monkeypatch.setattr(target, "compare", lambda *args: ("mismatch", ["fixture"], 1))
    with pytest.raises(recovery.RecoveryError, match="一致しません"):
        phase.cutover(scenario[0].settings, row["id"], "approve-environment", approve_text,
                      service=WEB_SERVICE, commit=COMMIT)
    assert phase.status(row["id"])["stage"] == "mismatch"


def test_candidate_file_rejects_hostaddr_and_current_production(scenario):
    setup, config, _, _, _ = scenario
    config.write_text(config.read_text() + "hostaddr=127.0.0.1\n")
    with pytest.raises(recovery.RecoveryError, match="接続設定"):
        phase.candidate_preview(config.parent, "new_candidate")
    config.write_text(setup.service.read_text().replace("[ci_approved_backup]", "[new_candidate]"))
    directory, candidate = phase.candidate_preview(config.parent, "new_candidate")
    with pytest.raises(recovery.RecoveryError, match="区別できません"):
        phase.register(setup.settings, directory, candidate, confirmed_id=RUNNING_ID)


def test_restore_stream_does_not_send_commit_after_decrypt_error(tmp_path):
    opening, closing = tmp_path / "open", tmp_path / "close"
    opening.write_text("BEGIN;\n")
    closing.write_text("COMMIT;\n")
    scripts = {"age": "printf 'synthetic bytes'; exit 17", "pg_restore": "cat >/dev/null; echo 'SELECT 1;'",
               "psql": "cat"}
    for name, body in scripts.items():
        script = tmp_path / name
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o700)
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", target.STREAM, "fixture",
                             str(opening), "fixture-key", "fixture-archive", str(closing), "{}", "fixture"],
                            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
                            capture_output=True, text=True)
    assert result.returncode == 17
    assert result.stdout == "BEGIN;\nSELECT 1;\n"
