"""Test the actual TLS restore pipeline on an isolated local Docker database."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from shutil import copyfile, which
import subprocess
import time
from uuid import uuid4

import psycopg2
import pytest

import recovery
import recovery_phase4 as phase
import recovery_restore
import recovery_target as target
from test_recovery_snapshot_postgresql import SOURCE, acquired, offline_restore_settings


pytestmark = pytest.mark.skipif(os.environ.get("RECOVERY_DOCKER_SYNTHETIC_TEST") != "1",
                                reason="requires disposable local Docker")
HOST = "dpg-isolated-candidate.example-postgres.render.com"
CANDIDATE = "dpg-isolated-candidate"
DB = "bakery_phase4_fixture"
ROLE = "restore_fixture"


@pytest.fixture
def tls_target(tmp_path):
    tls = tmp_path / "certs"
    tls.mkdir()
    certificate, key = tls / "postgres.crt", tls / "postgres.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
                    "-keyout", str(key), "-out", str(certificate)], check=True, capture_output=True)
    name = f"recovery-phase4-fixture-{uuid4().hex}"
    recovery_restore.docker(
        "run", "-d", "--name", name, "--pull=never", "--label", "bakeryhub.recovery-phase4-test=1",
        "-e", "POSTGRES_PASSWORD=fixture_admin_password", "-p", "127.0.0.1::5432",
        "--mount", f"type=bind,source={tls},target=/fixture,readonly",
        "--entrypoint", "bash", "postgres:18.7", "-ceu",
        "install -o postgres -g postgres -m 0600 /fixture/postgres.key /tmp/test-key; "
        "install -o postgres -g postgres -m 0644 /fixture/postgres.crt /tmp/test-crt; "
        "exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/test-crt -c ssl_key_file=/tmp/test-key",
    )
    try:
        port = int(recovery_restore.docker("port", name, "5432/tcp").rsplit(":", 1)[1])
        deadline = time.monotonic() + 35
        while True:
            try:
                admin = psycopg2.connect(host=HOST, hostaddr="127.0.0.1", port=port, dbname="postgres",
                                         user="postgres", password="fixture_admin_password", sslmode="verify-full",
                                         sslrootcert=str(certificate), connect_timeout=2)
                break
            except psycopg2.OperationalError:
                if time.monotonic() > deadline:
                    pytest.fail("Disposable TLS database could not be reached")
                time.sleep(0.2)
        try:
            admin.autocommit = True
            with admin.cursor() as cursor:
                cursor.execute("CREATE ROLE restore_fixture LOGIN NOSUPERUSER PASSWORD 'fixture_restore_password'")
                cursor.execute("CREATE DATABASE bakery_phase4_fixture OWNER restore_fixture")
        finally:
            admin.close()
        yield port, certificate
    finally:
        recovery_restore.docker("rm", "-f", name)


@pytest.mark.parametrize("acquired", ["migrated_snapshot"], indirect=True)
@pytest.mark.parametrize("interrupt", [False, True])
def test_tls_restore_from_verified_generation(acquired, offline_restore_settings, tls_target, interrupt,
                                              monkeypatch, tmp_path):
    archive, folder, _, source, tables = acquired
    # Produce the trusted matching report through the real Phase 3 Docker workflow.
    assert recovery_restore.restore_backup(offline_restore_settings, archive.name, confirmed=True).status == "matched"
    destination = offline_restore_settings.usb / "backups/database"
    destination.mkdir(parents=True)
    for file in (archive, folder / (archive.name + recovery.RECORD_SUFFIX)):
        copyfile(file, destination / file.name)
    recovery.save_operation(folder, source, recovery.USB_SUFFIX, {"status": "saved"})

    settings = offline_restore_settings
    settings.config.mkdir(mode=0o700)
    (settings.config / "pgpass").touch(mode=0o600)
    src_config = settings.config / "pg_service.conf"
    src_config.write_text(f"[source]\nhost={source['host']}\ndbname={SOURCE}\nuser=fixture_reader\nsslmode=verify-full\n")
    src_config.chmod(0o600)
    recovery.approve_source(settings, recovery.inspect_source(settings, "source"), SOURCE)

    def expired(*args):
        raise recovery.RecoveryError("source_connection", "合成用の取得元停止", "")

    monkeypatch.setattr(recovery, "live_identity", expired)
    port, certificate = tls_target
    candidate_config = tmp_path / "candidate-configuration"
    candidate_config.mkdir(mode=0o700)
    service = candidate_config / "pg_service.conf"
    service.write_text(f"[candidate]\nhost={HOST}\nport={port}\ndbname={DB}\nuser={ROLE}\nsslmode=verify-full\n")
    password_file = candidate_config / "pgpass"
    password_file.write_text(f"{HOST}:{port}:{DB}:{ROLE}:fixture_restore_password\n")
    for path in (service, password_file):
        path.chmod(0o600)

    open_connection = recovery.service_connection

    @contextmanager
    def fixture_address(directory, service, options):
        if service == "candidate":
            # Keep hostname verification and pin only the test DNS address/CA.
            with open_connection(directory, service, options | {"hostaddr": "127.0.0.1"}) as env:
                yield env | {"PGSSLROOTCERT": str(certificate)}
        else:
            with open_connection(directory, service, options) as env:
                yield env

    monkeypatch.setattr(recovery, "service_connection", fixture_address)
    directory, profile = phase.candidate_preview(candidate_config, "candidate")
    phase.register(settings, directory, profile, confirmed_id=CANDIDATE)
    started = time.monotonic()
    plan = phase.prepare(settings, CANDIDATE, archive.name, running_id=source["render_id"], mode="disaster")
    if interrupt:
        tools = tmp_path / "fixture-tools"
        tools.mkdir()
        real_age = which("age")
        wrapped = tools / "age"
        wrapped.write_text(f'#!/bin/sh\n"{real_age}" "$@"\nexit 17\n')
        wrapped.chmod(0o700)
        actual_restore = target.restore

        def interrupted(candidate, identity, archive, key, env, private_dir):
            actual_restore(candidate, identity, archive, key, env | {"PATH": f"{tools}:{env['PATH']}"}, private_dir)

        monkeypatch.setattr(target, "restore", interrupted)
        with pytest.raises(recovery.RecoveryError, match="復元結果が確定できない"):
            phase.execute(settings, plan["id"], phase.confirm_restore_text(plan))
        assert phase.status(plan["id"])["stage"] == "restore_uncertain"
        assert phase.resume(plan["id"])["stage"] == "empty_after_stop"
    else:
        time_before_approval = time.monotonic()
        result = phase.execute(settings, plan["id"], phase.confirm_restore_text(plan))
        assert result["stage"] == "matched", result["history"]
        assert result["history"][-1]["tables"] == len(tables)
        restored, matched = result["history"][-2:]
        assert matched["comparison"] == "matched"
        print("RECOVERY_PHASE4_MEASURED " + json.dumps({
            "candidate_db": "synthetic", "table_count": len(tables),
            "restore_seconds": restored["restore_seconds"],
            "restore_approval_to_match_seconds": round(time.monotonic() - time_before_approval, 3),
            "prepare_through_match_seconds": round(time.monotonic() - started, 3),
            "simulated_operator_actions": ["confirm_candidate", "select_generation_and_check_target", "approve_restore"],
            "automatic_success_states": [event["stage"] for event in result["history"]],
        }))
