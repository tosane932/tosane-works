"""候補の登録、承認、復元、照合、切り替えを管理するローカル処理。"""

import configparser
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from uuid import uuid4

import production_backup_guard as guard
import recovery
import recovery_restore
import recovery_snapshot
import recovery_target


RENDER_ID = re.compile(r"dpg-[a-z0-9]+-[a-z0-9]+")
SERVICE_ID = re.compile(r"srv-[a-z0-9]+")
COMMIT = re.compile(r"[0-9a-f]{40}")
OPERATION_ID = re.compile(r"[0-9a-f]{32}")
APPROVAL_WINDOW = timedelta(minutes=15)
TECHNICAL_FAILURES = (OSError, ValueError, KeyError, TypeError, configparser.Error, subprocess.SubprocessError)
PROGRESS = {
    "preflight": "接続先・バックアップ・バージョンを照合しています。",
    "restoring": "承認した候補DBに復元しています。",
    "comparing": "取得時点の全表・構造・参照整合性と照合しています。",
    "matched": "照合に合格しました。次は別承認でWebサービスの接続を切り替えます。",
}
STAGES = {
    "prepared": "復元の承認待ち",
    "restore_started": "書き込み結果の確認が必要",
    "restore_uncertain": "停止・復元結果の読み取り確認が必要",
    "empty_after_stop": "空DBを確認・新しい準備と承認が必要",
    "restored": "復元済み・照合が必要",
    "mismatch": "照合不一致・切り替え不可",
    "matched": "一致検証済み・接続変更の承認待ち",
    "environment_approved": "接続変更を承認済み・設定の適用確認待ち",
    "environment_confirmed": "設定適用を確認・デプロイの承認待ち",
    "deploy_approved": "指定コミットのデプロイを承認済み・実稼働の確認待ち",
    "web_verified": "読み取り動作を確認・書き込み再開の判断待ち",
    "writes_resumed": "書き込み再開・差分保全を伴う復旧が必要",
}


def fail(code, message, remedy):
    return recovery.RecoveryError(f"phase4_{code}", message, remedy)


def timestamp(value):
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("Expected a timestamp with timezone")
    return moment


def fingerprint(value):
    return hashlib.sha256(recovery.json_bytes(value)).hexdigest()


def state_directory(folder):
    parent = guard.private_directory(folder.parent)
    directory = parent / "recovery-phase4"
    directory.mkdir(mode=0o700, exist_ok=True)
    return guard.private_directory(directory)


def candidate_path(directory, render_id):
    if not RENDER_ID.fullmatch(render_id):
        raise ValueError("Invalid Render PostgreSQL ID")
    return directory / f"candidate-{render_id}.json"


def candidate_preview(config, service):
    try:
        directory = Path(config).expanduser().resolve(strict=True)
        candidate, _ = recovery_target.inspect(directory, service)
        return directory, candidate
    except TECHNICAL_FAILURES:
        raise fail("candidate_config", "候補DBの接続設定を確認できません。",
                   "専用ディレクトリの権限、service名、外部ホスト、TLS verify-fullを確認してください。") from None


def register(settings, directory, candidate, *, confirmed_id):
    """利用者がDashboardで照合した接続先をローカルに登録する。"""
    running = recovery.approved_source(settings)
    if directory == settings.config.resolve() or confirmed_id != candidate.render_id:
        raise fail("candidate_approval", "復元先候補を登録できません。",
                   "稼働中の設定とは別のディレクトリと、確認したRender IDを指定してください。")
    reject_overlap(candidate, [asdict(running)])
    if candidate_preview(directory, candidate.service) != (directory, candidate):
        raise fail("candidate_changed", "候補の設定が変わりました。", "表示を更新して候補を確認してください。")
    try:
        folder = guard.backup_directory()
        with recovery.exclusive_backup(folder):
            path = candidate_path(state_directory(folder), candidate.render_id)
            if os.path.lexists(path):
                guard.private_file(path)
            recovery.save_private_json(path, {"version": 1, "directory": str(directory),
                                               "candidate": asdict(candidate), "confirmed_at": recovery.now()},
                                       replace=True)
    except TECHNICAL_FAILURES:
        raise fail("journal_write", "候補をローカルに保存できません。",
                   "G580の空き容量・保存先の権限を確認してください。") from None
    return candidate


def read_candidate(directory, render_id):
    row = recovery.read_private_json(candidate_path(directory, render_id))
    candidate = recovery_target.Candidate(**row["candidate"])
    if row["version"] != 1 or candidate.render_id != render_id or not Path(row["directory"]).is_absolute():
        raise ValueError("Invalid candidate registration")
    return Path(row["directory"]), candidate


def reject_overlap(candidate, protected, identity=None):
    for source in protected:
        if (candidate.render_id == source.get("render_id") or candidate.host == source.get("host")
                or candidate.database == source.get("database")
                or (identity and (identity["address"], identity["port"]) ==
                    (source.get("address"), source.get("port")))):
            raise fail("protected_db", "取得元または稼働中のDBと候補先を区別できません。",
                       "新規の専用DBと独立した設定を確認してください。")


def eligible_generation(folder, backup_id):
    if not isinstance(backup_id, str):
        raise fail("generation", "復元する世代を選んでください。", "取得日時と隔離照合の状態を確認してください。")
    archive, receipt, source = recovery.existing(folder, backup_id)
    try:
        revision = recovery_restore.verify_source(source)
        baseline = source["snapshot"]
        restored = recovery.operation_record(folder, source, recovery.RESTORE_SUFFIX)
        usb = recovery.operation_record(folder, source, recovery.USB_SUFFIX)
        if (not restored or not usb or restored["status"] != "matched" or restored["comparison"] != "matched"
                or restored["problems"] != [] or usb["status"] != "saved"
                or recovery_snapshot.compare(baseline, restored["isolated"], revision) != ("matched", [])):
            raise ValueError("Generation is missing a valid match")
        versions = recovery.recorded_archive_versions(source) or restored["archive_versions"]
        if restored["archive_versions"] != versions:
            raise ValueError("Archive release record mismatch")
        for row in (restored, usb):
            if timestamp(row["finished_at"]) < timestamp(source["finished_at"]):
                raise ValueError("Operation result predates its archive")
        metadata = {
            "backup_id": backup_id, "acquired_at": source["finished_at"], "started_at": source["started_at"],
            "archive_sha256": source["sha256"], "receipt_sha256": fingerprint(source),
            "isolated_sha256": fingerprint(restored), "usb_record_sha256": fingerprint(usb),
            "source": {key: source["before"][key] for key in ("database", "address", "port")}
            | {key: source[key] for key in ("host", "render_id")},
            "revision": revision, "versions": versions, "tables": len(baseline["tables"]),
        }
    except (recovery.RecoveryError, *TECHNICAL_FAILURES):
        raise fail("generation", "取得時点との一致・USB保存を確認できる世代が必要です。",
                   "同じ世代の隔離復元とUSB保存を確認してください。旧世代は既存の手動復旧手順を参照してください。") from None
    return archive, receipt, source, metadata


def require_running(settings, render_id, mode):
    running = recovery.approved_source(settings)
    if running.render_id != render_id:
        raise fail("running_db", "稼働中として確認したDBと取得元設定が一致しません。",
                   "Render DashboardでWebサービスが現在参照しているDBを確認してください。")
    with recovery.approved_connection(settings) as (live, _, env):
        if live != running:
            raise fail("running_db", "稼働中DBの設定が変わりました。", "設定を照合し直してください。")
        try:
            data = recovery.live_identity(live, env)
        except recovery.RecoveryError as error:
            if mode != "disaster" or error.code != "source_connection":
                raise
            identity = None
        else:
            if mode == "disaster":
                raise fail("mode", "旧DBに読み取り接続できるため、障害復旧経路で進めません。",
                           "書き込みを停止し、計画切り替えの手順を使ってください。")
            identity = {key: data[key] for key in ("database", "port", "address", "postgres_version", "revision")}
    return asdict(running) | {"connection": identity}


@contextmanager
def verified_usb(settings, folder, archive, receipt, source):
    with recovery.mounted_usb(settings.usb, folder) as usb:
        backups = recovery.open_directory("backups", parent=usb)
        try:
            database = recovery.open_directory("database", parent=backups)
            try:
                with receipt.open("rb") as stream:
                    receipt_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
                if (os.fstat(database).st_dev != os.fstat(usb).st_dev
                        or recovery.hash_at(database, archive.name) != source["sha256"]
                        or recovery.hash_at(database, receipt.name) != receipt_sha256):
                    raise ValueError("USB copy differs from protected generation")
            finally:
                os.close(database)
        finally:
            os.close(backups)
        with recovery.usb_identity(usb) as key:
            versions = recovery_restore.verify_archive(archive, source, key)
            yield key, versions


def operation_path(directory, operation_id):
    if not OPERATION_ID.fullmatch(operation_id):
        raise ValueError("Invalid recovery operation ID")
    return directory / f"operation-{operation_id}.json"


def read_operation(directory, operation_id):
    row = recovery.read_private_json(operation_path(directory, operation_id))
    if (row["version"] != 1 or row["id"] != operation_id or row["stage"] not in STAGES
            or row["mode"] not in {"planned", "disaster"} or not row["history"]
            or row["history"][-1]["stage"] != row["stage"]):
        raise ValueError("Invalid operations record")
    return row


def record_event(directory, row, stage, **values):
    event = {"stage": stage, "at": recovery.now()} | values
    updated = row | {"stage": stage, "history": [*row["history"], event]}
    path = operation_path(directory, row["id"])
    recovery.save_private_json(path, updated, replace=bool(row["history"]))
    return updated


def confirm_restore_text(row):
    return f"{row['target']['render_id']} {row['generation']['backup_id']}"


def protected_databases(running, metadata):
    return [running | (running["connection"] or {}), metadata["source"]]


def candidate_state(candidate, env, *, expected=None, empty=False):
    detected = recovery_target.probe(candidate, env)
    if not detected["exclusive"] or (empty and not detected["empty"]):
        raise fail("candidate_not_empty", "候補DBの空状態または専用状態を確認できません。",
                   "Web・ジョブ・他の接続を外し、既存オブジェクトは保持してください。")
    if expected is not None and detected["identity"] != expected:
        raise fail("candidate_changed", "承認時から候補DBの識別情報が変わりました。",
                   "Render Dashboardと候補設定を照合し、準備からやり直してください。")
    return detected


def prepare(settings, render_id, backup_id, *, running_id, mode, freeze_at=None, notify=lambda stage: None):
    if mode not in {"planned", "disaster"} or (mode == "planned") != (freeze_at is not None):
        raise fail("mode", "移行方法と保守開始時刻を確認できません。",
                   "計画切り替えでは書き込み停止を始めた時刻を、障害復旧ではdisasterを選んでください。")
    try:
        folder = guard.backup_directory()
        with recovery.exclusive_backup(folder):
            directory = state_directory(folder)
            target_directory, candidate = read_candidate(directory, render_id)
            running = require_running(settings, running_id, mode)
            archive, receipt, source, metadata = eligible_generation(folder, backup_id)
            if freeze_at is not None and timestamp(freeze_at) > timestamp(metadata["started_at"]):
                raise fail("freeze", "選択世代の取得が書き込み停止より前に始まっています。",
                           "書き込み停止中に取得し、隔離照合した最終世代を選んでください。")
            reject_overlap(candidate, protected_databases(running, metadata))
            notify("preflight")
            with (recovery_target.connection(target_directory, candidate) as env,
                  verified_usb(settings, folder, archive, receipt, source) as (_, versions)):
                detected = candidate_state(candidate, env, empty=True)
                reject_overlap(candidate, protected_databases(running, metadata), detected["identity"])
                runtime = recovery_target.require_compatible(versions, detected["identity"], env)
            row = {"version": 1, "id": uuid4().hex, "mode": mode, "freeze_at": freeze_at,
                   "running": running, "target": asdict(candidate), "target_directory": str(target_directory),
                   "identity": detected["identity"], "generation": metadata, "runtime": runtime, "history": []}
            return record_event(directory, row, "prepared")
    except TECHNICAL_FAILURES:
        raise fail("preflight", "候補DB・復元世代の事前検査が合格しませんでした。",
                   "DBのTLS・権限、PostgreSQL 18の版、原本とUSB記録を確認してください。") from None


@contextmanager
def operation(operation_id):
    try:
        folder = guard.backup_directory()
        with recovery.exclusive_backup(folder):
            directory = state_directory(folder)
            yield folder, directory, read_operation(directory, operation_id)
    except TECHNICAL_FAILURES:
        raise fail("operation", "処理状態を確定できませんでした。",
                   "操作履歴を確認し、候補のDBには再度書き込まず、読み取りで結果を確認してください。") from None


def status(operation_id):
    with operation(operation_id) as (_, _, row):
        return row


def unchanged(folder, directory, row):
    target_directory, candidate = read_candidate(directory, row["target"]["render_id"])
    archive, receipt, source, metadata = eligible_generation(folder, row["generation"]["backup_id"])
    if asdict(candidate) != row["target"] or str(target_directory) != row["target_directory"] or metadata != row["generation"]:
        raise fail("approval_changed", "候補設定または世代の記録が変わりました。",
                   "変更内容を確認して、準備からやり直してください。")
    return target_directory, candidate, archive, receipt, source


def comparison_result(directory, row, candidate, env, source, notify):
    notify("comparing")
    comparison, problems, tables = recovery_target.compare(candidate, row["identity"], source["snapshot"],
                                                            row["generation"]["revision"], env)
    stage = "matched" if comparison == "matched" and not problems else "mismatch"
    return record_event(directory, row, stage, comparison=comparison, problems=problems, tables=tables)


def execute(settings, operation_id, confirmation, *, notify=lambda stage: None):
    with operation(operation_id) as (folder, directory, row):
        if (row["stage"] != "prepared" or confirmation != confirm_restore_text(row)
                or not timedelta(0) <= timestamp(recovery.now()) - timestamp(row["history"][0]["at"]) <= APPROVAL_WINDOW):
            raise fail("restore_approval", "復元の最終承認を確認できません。",
                       "表示した候補IDと世代を確認し、新しい準備の後で承認してください。")
        notify("preflight")
        target_dir, candidate, archive, receipt, source = unchanged(folder, directory, row)
        running = require_running(settings, row["running"]["render_id"], row["mode"])
        if running != row["running"]:
            raise fail("running_db", "稼働中DBの確認結果が変わりました。", "準備からやり直してください。")
        with (recovery_target.connection(target_dir, candidate) as env,
              verified_usb(settings, folder, archive, receipt, source) as (key, versions),
              tempfile.TemporaryDirectory(prefix="encrypted-", dir=directory) as tmp):
            pinned = Path(tmp)
            fd = recovery.open_directory(pinned)
            try:
                recovery.copy_checked(archive, fd, row["generation"]["archive_sha256"])
            finally:
                os.close(fd)
            detected = candidate_state(candidate, env, expected=row["identity"], empty=True)
            reject_overlap(candidate, protected_databases(running, row["generation"]), detected["identity"])
            if recovery_target.require_compatible(versions, detected["identity"], env) != row["runtime"]:
                raise fail("versions_changed", "準備後にPostgreSQLの版が変わりました。",
                           "クライアントとDBを確認し、準備からやり直してください。")
            row = record_event(directory, row, "restore_started")
            start = time.monotonic()
            try:
                notify("restoring")
                recovery_target.restore(candidate, row["identity"], pinned / archive.name, key, env, directory)
            except (*TECHNICAL_FAILURES, KeyboardInterrupt):
                record_event(directory, row, "restore_uncertain", reason="restore_commit_unconfirmed")
                raise fail("restore_uncertain", "復元結果が確定できないため停止しました。",
                           "同じ操作IDの読み取り確認を実行してください。再度の書き込みは行わないでください。") from None
            row = record_event(directory, row, "restored", restore_seconds=round(time.monotonic() - start, 3))
            return comparison_result(directory, row, candidate, env, source, notify)


def resume(operation_id, *, notify=lambda stage: None):
    with operation(operation_id) as (folder, directory, row):
        if row["stage"] not in {"restore_started", "restore_uncertain", "restored", "mismatch"}:
            raise fail("resume_stage", "この工程からの読み取り再確認は不要です。", STAGES[row["stage"]])
        target_dir, candidate, _, _, source = unchanged(folder, directory, row)
        with recovery_target.connection(target_dir, candidate) as env:
            detected = candidate_state(candidate, env, expected=row["identity"])
            if detected["empty"]:
                return record_event(directory, row, "empty_after_stop")
            return comparison_result(directory, row, candidate, env, source, notify)


CUTOVER = {
    "approve-environment": ("matched", "environment_approved"),
    "confirm-environment": ("environment_approved", "environment_confirmed"),
    "approve-deploy": ("environment_confirmed", "deploy_approved"),
    "verify-web": ("deploy_approved", "web_verified"),
    "record-writes": ("web_verified", "writes_resumed"),
}
CUTOVER_CHECK = {
    "approve-environment": "旧DBが利用可能なら書き込み停止を維持してください。障害復旧ではDashboardで旧DBが利用不能であることと選んだ復元点を確認してください。所有者・ACL、関数本体、外部ファイルなど照合対象外の項目を別途確認してください。",
    "confirm-environment": "Render Dashboardで、このサービスに候補DBの接続設定を Save only で保存したことと、自動・フック経由のデプロイが停止中であることを確認してください。",
    "approve-deploy": "Render Dashboardで自動デプロイがオフであること、書き込みを止めた状態で、このサービスに指定コミットだけをデプロイすることを確認してください。",
    "verify-web": "実際に動作するサービスのDB識別子・デプロイコミット・起動ガード・主要画面を読み取りで確認してください。Webの稼働確認だけではDBの接続先は確認できません。",
    "record-writes": "接続が切り替わり書き込みを再開したことを記録します。以後は旧DBへ直接戻さず、新DBの差分を保全してください。",
}


def cutover_confirmation(row, action, service=None, commit=None):
    if action == "approve-environment":
        if not SERVICE_ID.fullmatch(service or "") or not COMMIT.fullmatch(commit or ""):
            raise fail("cutover_target", "WebサービスIDまたはデプロイコミットを確認できません。",
                       "Render DashboardのサービスIDと承認する40桁のコミットを確認してください。")
        target = {"service": service, "commit": commit}
    else:
        target = next((event["web"] for event in row["history"] if event["stage"] == "environment_approved"), None)
        if target is None:
            raise fail("cutover_stage", "Webサービスの接続変更は承認されていません。",
                       "復元照合を確認し、接続変更の承認から始めてください。")
    suffix = " DISASTER" if row["mode"] == "disaster" and action == "approve-environment" else ""
    return f"{action} {target['service']} {row['target']['render_id']} {target['commit']}{suffix}", target


def verify_frozen_source(settings, row, source):
    current = require_running(settings, row["running"]["render_id"], row["mode"])
    if current != row["running"]:
        raise fail("running_db", "切り替え前に稼働中DBの確認結果が変わりました。",
                   "現行の接続先と書き込み停止状況を再点検してください。")
    if row["mode"] == "disaster":
        return
    with recovery.approved_connection(settings) as (live, _, env):
        if asdict(live) != {key: current[key] for key in asdict(live)}:
            raise fail("running_db", "比較中に稼働中DBの設定が変わりました。", "切り替えを中断してください。")
        with recovery_snapshot.capture(live.service, env, recovery.run) as (_, actual):
            baseline = source["snapshot"]
            fields = ("algorithm", "revision", "tables", "objects", "orphans")
            if any(actual[key] != baseline[key] for key in fields):
                raise fail("source_drift", "現行DBにバックアップ取得後の差分があります。",
                           "書き込み停止を確認し、新しい最終世代を取得・隔離検証してください。")


def cutover(settings, operation_id, action, confirmation, *, service=None, commit=None):
    with operation(operation_id) as (folder, directory, row):
        expected, following = CUTOVER[action]
        if row["stage"] != expected:
            raise fail("cutover_stage", "現在の工程からこの操作へ進めません。", STAGES[row["stage"]])
        text, web = cutover_confirmation(row, action, service, commit)
        if confirmation != text:
            raise fail("cutover_approval", "この操作の承認を確認できません。",
                       "サービスID、候補DB、指定コミットの表示を確認してください。")
        if action in {"confirm-environment", "verify-web"}:
            age = timestamp(recovery.now()) - timestamp(row["history"][-1]["at"])
            if not timedelta(0) <= age <= APPROVAL_WINDOW:
                raise fail("cutover_expired", "この作業承認の有効時間を過ぎています。",
                           "Render上の適用状況を確認し、操作を進めず運用ガイドの停止手順を使ってください。")
        if action in {"approve-environment", "approve-deploy"}:
            target_dir, candidate, _, _, source = unchanged(folder, directory, row)
            verify_frozen_source(settings, row, source)
            with recovery_target.connection(target_dir, candidate) as env:
                candidate_state(candidate, env, expected=row["identity"])
                comparison, problems, _ = recovery_target.compare(candidate, row["identity"], source["snapshot"],
                                                                   row["generation"]["revision"], env)
            if comparison != "matched" or problems:
                if action == "approve-environment":
                    record_event(directory, row, "mismatch", comparison=comparison, problems=problems)
                raise fail("mismatch", "候補先が取得時点と一致しません。", "接続設定やデプロイを進めないでください。")
        return record_event(directory, row, following, web=web, operator_confirmed=True)


def public_status(row):
    generation = row["generation"]
    event = next((item for item in reversed(row["history"]) if "comparison" in item), {})
    return {"操作ID": row["id"], "工程": STAGES[row["stage"]], "移行方法": row["mode"],
            "稼働中として確認したDB": row["running"]["database"], "復元先候補": row["target"]["database"],
            "候補のRender ID": row["target"]["render_id"], "バックアップ取得元": generation["source"]["database"],
            "バックアップID": generation["backup_id"], "取得完了": generation["acquired_at"],
            "原本SHA-256": generation["archive_sha256"], "隔離照合": "取得時点と一致",
            "復元後の比較": event.get("comparison"), "復元後の表数": event.get("tables")}
