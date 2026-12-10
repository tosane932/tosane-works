"""Use only disposable PostgreSQL/age and optional local Docker in synthetic CI."""

from contextlib import contextmanager
import copy
from datetime import UTC, date, datetime
import os
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from flask import Flask
from flask_migrate import Migrate, upgrade
import psycopg2
from psycopg2 import sql
import pytest

import production_backup_guard as guard
from models import (
    DailySales, Dataset, Product, RegisterPriceHistory, RegisterProduct, RegisterTransaction,
    RegisterTransactionLine, ShopShift, ShopStaff, db,
)
import recovery
import recovery_diagnostics
import recovery_restore
import recovery_snapshot


pytestmark = pytest.mark.skipif(os.environ.get("RECOVERY_SNAPSHOT_SYNTHETIC_TEST") != "1",
                                reason="requires disposable PostgreSQL 18 servers")
SOURCE = "recovery_snapshot_source"
TARGET = "recovery_snapshot_target"
ROOT = Path(__file__).resolve().parents[1]


def connect(port, database):
    return psycopg2.connect(host="127.0.0.1", port=port, dbname=database,
                            user="ci_test_user", password="ci_test_password")


@contextmanager
def new_database(port, initial, name):
    connection = connect(port, initial)
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield
        finally:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    finally:
        connection.close()


def prepare_source(db):
    with connect(5432, db) as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE datasets(
                    id integer PRIMARY KEY,
                    kind varchar NOT NULL DEFAULT 'admin',
                    CONSTRAINT synthetic_kind CHECK (kind IN ('admin', 'guest'))
                );
                CREATE TABLE products(id serial PRIMARY KEY, dataset_id integer REFERENCES datasets(id), value json);
                CREATE TABLE daily_sales(id integer PRIMARY KEY, product_id integer REFERENCES products(id));
                CREATE TABLE alembic_version(version_num text PRIMARY KEY);
                CREATE SCHEMA training;
                CREATE TABLE training."dynamic items"(id integer, value bytea);
                CREATE FUNCTION training.pass() RETURNS trigger LANGUAGE plpgsql AS
                    'BEGIN RETURN NEW; END';
                CREATE TRIGGER verify_row BEFORE INSERT ON training."dynamic items"
                    FOR EACH ROW EXECUTE FUNCTION training.pass();
                CREATE INDEX dynamic_items_id ON training."dynamic items"(id);
                CREATE TABLE training.composite_parent(a int,b int,PRIMARY KEY(a,b));
                CREATE TABLE training.composite_child(a int,b int,CONSTRAINT paired FOREIGN KEY(a,b)
                    REFERENCES training.composite_parent MATCH FULL);
                INSERT INTO datasets VALUES (1);
                INSERT INTO products(dataset_id,value) VALUES (1,'{"key":1, "key":2}');
                INSERT INTO daily_sales VALUES (1,1);
                INSERT INTO alembic_version VALUES ('synthetic-revision');
                INSERT INTO training.composite_parent VALUES(3,4);
                INSERT INTO training.composite_child VALUES(3,4),(NULL,NULL);
                INSERT INTO training."dynamic items" VALUES (1,'\\x4242'),(1,'\\x4242');
            """)


def prepare_migrated_source(database):
    app = Flask("recovery_migrated_fixture", static_folder=str(ROOT / "static"))
    app.config.update(SQLALCHEMY_DATABASE_URI=(f"postgresql+psycopg2://ci_test_user:ci_test_password"
                                             f"@127.0.0.1:5432/{database}"),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    Migrate(app, db, directory=str(ROOT / "migrations"))
    with app.app_context():
        try:
            upgrade(directory=str(ROOT / "migrations"), revision="head")
            owner = Dataset.query.filter_by(system_key="admin").one()
            item = Product(dataset_id=owner.id, year=2026, month=12, name="fixture bread", price=280)
            db.session.add(item)
            db.session.flush()
            db.session.add(DailySales(product_id=item.id, date=date(2026, 12, 1), quantity=2))
            product = RegisterProduct(dataset_id=owner.id, name="fixture photo", price_yen=390,
                                      photo_webp=b"synthetic-photo")
            sale = RegisterTransaction(dataset_id=owner.id, submission_key=uuid4(), request_digest="a" * 64,
                                       business_date=date(2026, 12, 1), kind="sale",
                                       total_yen=780, received_yen=1000, change_yen=220)
            staff = ShopStaff(dataset_id=owner.id, display_name="fixture staff", role="sales")
            db.session.add_all((product, sale, staff))
            db.session.flush()
            db.session.add(RegisterPriceHistory(dataset_id=owner.id, register_product_id=product.id,
                                                event="created", new_price_yen=390))
            db.session.add(RegisterTransactionLine(dataset_id=owner.id, transaction_id=sale.id,
                                                  register_product_id=product.id, product_name_snapshot=product.name,
                                                  unit_price_yen=390, quantity=2, line_total_yen=780))
            db.session.add(ShopShift(dataset_id=owner.id, staff_id=staff.id, business_date=date(2026, 12, 1),
                                     status="work", starts_at=datetime(2026, 12, 1, 0, tzinfo=UTC),
                                     ends_at=datetime(2026, 12, 1, 8, tzinfo=UTC)))
            db.session.commit()
        finally:
            db.session.remove()
            db.engine.dispose()
    with connect(5432, database) as connection:
        with connection.cursor() as cursor:
            # A stock extension exercises extension restore on the official image.
            cursor.execute("CREATE EXTENSION pgcrypto")
            cursor.execute("SELECT version_num FROM alembic_version")
            revision, = cursor.fetchone()
            cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            tables = {name for (name,) in cursor.fetchall()}
    return revision, tables


@pytest.fixture
def acquired(tmp_path, monkeypatch, request):
    fixture_kind = getattr(request, "param", "minimal")
    migrated = fixture_kind.startswith("migrated")
    with new_database(5432, "sales_data_app_test", SOURCE):
        if migrated:
            revision, tables = prepare_migrated_source(SOURCE)
            failing_expression = {
                "migrated_bad_setting": "set_config('TimeZone', 'fixture-private-zone', true)",
                "migrated_bad_function": "jsonb_array_length('false'::jsonb)",
            }.get(fixture_kind)
            if failing_expression:
                with connect(5432, SOURCE) as connection, connection.cursor() as cursor:
                    cursor.execute(f"""
                        CREATE FUNCTION public.fixture_private_check(n integer) RETURNS integer
                        LANGUAGE plpgsql IMMUTABLE AS $func$
                        BEGIN
                            IF pg_catalog.current_database() = 'isolated_restore' THEN
                                PERFORM pg_catalog.{failing_expression};
                            END IF;
                            RETURN n;
                        END;
                        $func$;
                        CREATE INDEX fixture_private_index ON public.products (public.fixture_private_check(id));
                    """)
        else:
            prepare_source(SOURCE)
            revision, tables = "synthetic-revision", None
        folder = tmp_path / "BakeryHub-Backup" / "database"
        folder.mkdir(parents=True, mode=0o700)
        folder.parent.chmod(0o700)
        monkeypatch.setattr(guard, "BACKUP_DIR", folder)
        service = tmp_path / "pg_service.conf"
        service.write_text(f"[snapshot_source]\nhost=127.0.0.1\nport=5432\ndbname={SOURCE}\n"
                           "user=ci_test_user\nsslmode=disable\noptions=-c default_transaction_read_only=on\n")
        pgpass = tmp_path / "pgpass"
        pgpass.write_text(f"127.0.0.1:5432:{SOURCE}:ci_test_user:ci_test_password\n")
        for path in (service, pgpass):
            path.chmod(0o600)
        monkeypatch.setenv("PGSERVICEFILE", str(service))
        monkeypatch.setenv("PGPASSFILE", str(pgpass))
        monkeypatch.delenv("PGPASSWORD", raising=False)
        env = dict(os.environ)
        usb = tmp_path / "synthetic-usb"
        keys = usb / "keys"
        keys.mkdir(parents=True)
        identity = keys / recovery.IDENTITY_NAME
        subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
        identity.chmod(0o600)
        recipient = tmp_path / "recipient"
        recipient.write_bytes(subprocess.check_output(["age-keygen", "-y", str(identity)]))
        recipient.chmod(0o600)
        if fixture_kind == "migrated_snapshot":
            with recovery_snapshot.capture("snapshot_source", env, recovery.run) as (token, baseline):
                archive, size, digest = guard.encrypted_backup("snapshot_source", SOURCE, SOURCE, True, recipient, token)
        elif migrated:
            with monkeypatch.context() as backup_tool:
                if fixture_kind == "migrated_legacy_dump":
                    # The old client connects only to this CI runner's synthetic source
                    # through the fixture's read-only service configuration.
                    pipe_commands = guard.pipe_commands

                    def old_client_pipe(producer, consumer, **kwargs):
                        assert producer[0] == "pg_dump"
                        command = [
                            *recovery_restore.DOCKER, "run", "--rm", "--pull=never", "--network=host",
                            "--env", "PGSERVICEFILE=/tmp/fixture-service", "--env", "PGPASSFILE=/tmp/fixture-pgpass",
                            "--mount", f"type=bind,source={service},target=/tmp/fixture-service,readonly",
                            "--mount", f"type=bind,source={pgpass},target=/tmp/fixture-pgpass,readonly",
                            "--entrypoint", "pg_dump", "postgres:18.6", *producer[1:],
                        ]
                        return pipe_commands(command, consumer, **kwargs)

                    backup_tool.setattr(guard, "pipe_commands", old_client_pipe)
                archive, size, digest = guard.encrypted_backup("snapshot_source", SOURCE, SOURCE, True, recipient)
            baseline = None
        else:
            archive, size, digest, baseline = capture_with_concurrent_writes(env, recipient)
        if baseline and tables is None:
            assert len(baseline["tables"]) == 7
        timestamp = recovery.now()
        source = {"database": SOURCE, "address": "192.0.2.18", "port": 5432,
                  "tls": True, "revision": revision, "postgres_major": 18}
        record = {"backup_id": archive.name, "size": size, "sha256": digest, "version": 1,
                  "host": "dpg-fixture-a.example-postgres.render.com", "render_id": "dpg-fixture-a",
                  "service": "snapshot_source", "approval_at": timestamp, "started_at": timestamp,
                  "finished_at": timestamp, "before": source, "after": source}
        if baseline:
            record["snapshot"] = baseline
        if fixture_kind == "migrated_snapshot":
            with connect(5432, SOURCE) as connection, connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('server_version_num')::integer")
                source.update(postgres_version=recovery.postgres.server_release(cursor.fetchone()[0]), read_only=True)
            record["tools"] = recovery.capture_versions(source["postgres_version"], env)
        recovery.save_private_json(folder / (archive.name + recovery.RECORD_SUFFIX), record)
        yield archive, folder, identity, record, tables


def capture_with_concurrent_writes(env, recipient):
    with recovery_snapshot.capture("snapshot_source", env, recovery.run) as (token, baseline):
        # Mutate after the source manifest was captured but before pg_dump starts.
        with connect(5432, SOURCE) as writer:
            with writer.cursor() as cursor:
                cursor.execute("""UPDATE products SET value='{"key":2}'""")
                cursor.execute("DELETE FROM training.\"dynamic items\"")
                cursor.execute("SELECT nextval('products_id_seq')")
        archive, size, digest = guard.encrypted_backup("snapshot_source", SOURCE, SOURCE, True, recipient, token)
    return archive, size, digest, baseline


def inspect_synthetic(database):
    result = subprocess.run(["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1",
                             "-p", "5433", "-U", "ci_test_user", "-d", database, "-f", "-"],
                            input=recovery_snapshot.isolated_sql(), capture_output=True, text=True, check=True,
                            env={**os.environ, "PGPASSWORD": "ci_test_password"})
    return recovery_snapshot.parse_manifest(result.stdout)


def test_exported_snapshot_dump_keeps_original_rows_despite_live_writes(acquired):
    archive, _, identity, record, _ = acquired
    assert guard.verify_encrypted_archive(archive, identity, record["sha256"],
                                          expected_major=18, expected_database=SOURCE)[0] == record["size"]
    with pytest.raises(ValueError, match="version differs"):
        guard.verify_encrypted_archive(archive, identity, record["sha256"], expected_major=19)
    with pytest.raises(ValueError, match="database differs"):
        guard.verify_encrypted_archive(archive, identity, record["sha256"], expected_database=TARGET)
    with new_database(5433, "restore_test", TARGET):
        guard.pipe_commands(["age", "--decrypt", "--identity", str(identity), str(archive)],
                            ["pg_restore", "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl",
                             "-h", "127.0.0.1", "-p", "5433", "-U", "ci_test_user", "-d", TARGET],
                            env={**os.environ, "PGPASSWORD": "ci_test_password"}, timeout=60)
        actual = inspect_synthetic(TARGET)
        assert recovery_snapshot.compare(record["snapshot"], actual, "synthetic-revision") == ("matched", [])
        assert recovery_snapshot.compare(None, actual, "synthetic-revision") == ("unavailable", [])
        assert actual["sequence_states"][0]["last_value"] == 2  # Sequence state is outside the snapshot.
        with connect(5433, TARGET) as restored:
            with restored.cursor() as cursor:
                cursor.execute("ALTER TABLE datasets DROP CONSTRAINT synthetic_kind, "
                               "ADD CONSTRAINT synthetic_kind CHECK (kind IN ('admin', 'visitor'))")
        changed_rule = inspect_synthetic(TARGET)
        assert changed_rule["tables"] == actual["tables"]
        assert changed_rule["objects"]["constraint"]["count"] == actual["objects"]["constraint"]["count"]
        assert changed_rule["objects"]["constraint"]["sha256"] != actual["objects"]["constraint"]["sha256"]
        assert recovery_snapshot.compare(record["snapshot"], changed_rule, "synthetic-revision")[0] == "mismatch"
        with connect(5433, TARGET) as restored:
            with restored.cursor() as cursor:
                cursor.execute("""UPDATE products SET value='{"key":2}'""")
                cursor.execute("ALTER TABLE training.composite_child DISABLE TRIGGER ALL")
                cursor.execute("INSERT INTO training.composite_child VALUES (3,NULL)")
        altered = inspect_synthetic(TARGET)
        assert recovery_snapshot.compare(record["snapshot"], altered, "synthetic-revision")[0] == "mismatch"
        assert any(row["check"] == "paired" and row["count"] == 1 for row in altered["orphans"])
        prior = next(row for row in actual["tables"] if row["name"] == "products")
        changed = next(row for row in altered["tables"] if row["name"] == "products")
        assert prior["rows"] == changed["rows"] == 1 and prior["sha256"] != changed["sha256"]


@pytest.fixture
def offline_restore_settings(acquired, monkeypatch, tmp_path):
    _, folder, identity, _, _ = acquired

    @contextmanager
    def usb(path, backup_directory):
        assert path == identity.parent.parent and backup_directory == folder
        fd = recovery.open_directory(path)
        try:
            yield fd
        finally:
            os.close(fd)

    settings = recovery.Settings(tmp_path / "no-source-settings", identity.parent.parent)
    monkeypatch.setattr(recovery, "mounted_usb", usb)
    # Only this synthetic CI fixture can bypass the G580 RAM/swap check.
    monkeypatch.setattr(recovery_restore, "require_memory", lambda: None)
    monkeypatch.delenv("PGSERVICEFILE")
    monkeypatch.delenv("PGPASSFILE")
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
    monkeypatch.setattr(recovery, "live_identity", lambda *args: pytest.fail("source contact"))
    return settings


@pytest.mark.skipif(os.environ.get("RECOVERY_DOCKER_SYNTHETIC_TEST") != "1", reason="requires local disposable Docker")
@pytest.mark.parametrize(("acquired", "old_client"), [
    ("minimal", False), ("migrated", False), ("migrated_snapshot", False), ("migrated_legacy_dump", True),
], indirect=["acquired"])
def test_docker_restores_without_source_and_cleans_up(acquired, offline_restore_settings, old_client, monkeypatch):
    archive, folder, identity, record, tables = acquired
    admin = connect(5432, "sales_data_app_test")
    admin.autocommit = True
    try:
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(SOURCE)))
    finally:
        admin.close()

    if old_client:
        receipt = folder / (archive.name + recovery.RECORD_SUFFIX)
        original_receipt = receipt.read_bytes()
        schema = recovery_diagnostics.restore_pipe(
            ["age", "--decrypt", "--identity", str(identity), str(archive)],
            ["pg_restore", "--schema-only", "--file=-"], env=recovery_restore.local_environment(),
            capture=True, allow_producer_early_exit=True, timeout=60,
        )
        assert b"pg_attver=" in schema
        with monkeypatch.context() as old_target:
            old_target.setattr(recovery_restore, "IMAGE", "postgres:18.6")
            # Keep the actual database failure reproducible as well as checking
            # that the operator workflow now stops before sending any SQL.
            with recovery_restore.isolated_container() as (container, label):
                with pytest.raises(recovery_diagnostics.CommandFailure) as raw_failure:
                    recovery_restore.restore_stream(container, label, archive, identity)
            failed_restore = next(item for item in raw_failure.value.commands if item.tool == "pg_restore")
            assert failed_restore.sqlstate == "22023"
            assert failed_restore.context["toc_kind"] == "table"
            with pytest.raises(recovery.RecoveryError) as protected:
                recovery_restore.restore_backup(offline_restore_settings, archive.name, confirmed=True)
        failure = recovery.operation_record(folder, record, recovery.RESTORE_SUFFIX)
        assert protected.value.code == "restore_pg_attver"
        assert failure["archive_versions"] == {"pg_dump_version": "18.6", "source_version": "18.7"}
        assert failure["diagnostic"]["stage"] == "restore_compatibility"
        assert failure["diagnostic"]["commands"] == []
        assert failure["restore_versions"]["server"] == "18.6"
        assert not recovery_restore.docker("container", "ls", "-aq", "--filter",
                                           f"label={recovery_restore.ACTIVITY_LABEL}")

    events = []
    try:
        result = recovery_restore.restore_backup(offline_restore_settings, archive.name, confirmed=True,
                                                 notify=lambda stage, _: events.append(stage))
    except recovery.RecoveryError as error:
        pytest.fail(f"Synthetic isolated restore stopped at {events}: {error.code}")
    comparison = "matched" if "snapshot" in record else "unavailable"
    assert result.status == ("matched" if comparison == "matched" else "validated")
    assert events == ["archive_checked", "isolated_ready", "restored", "restore_checked"]
    saved = recovery.operation_record(folder, record, recovery.RESTORE_SUFFIX)
    assert saved["comparison"] == comparison and saved["problems"] == []
    assert saved["restore_versions"]["server"] == saved["restore_versions"]["pg_restore"] == "18.7"
    if tables:
        assert len(tables) >= 20
        assert {item["name"] for item in saved["isolated"]["tables"]} == tables
        rows = {item["name"]: item["rows"] for item in saved["isolated"]["tables"]}
        assert rows["register_price_history"] == rows["register_transactions"] == rows["register_transaction_lines"] == 1
        assert rows["products"] == rows["daily_sales"] == rows["shop_staff"] == rows["shop_shifts"] == 1
        assert saved["isolated"]["revision"] == record["before"]["revision"]
        if comparison == "matched":
            assert saved["archive_versions"] == recovery.recorded_archive_versions(record)
            assert record["snapshot"]["tables"] == saved["isolated"]["tables"]
            assert record["snapshot"]["objects"] == saved["isolated"]["objects"]
    else:
        assert saved["comparison"] == "matched" and len(saved["isolated"]["tables"]) == 7
    assert not recovery_restore.docker("container", "ls", "-aq", "--filter",
                                       f"label={recovery_restore.ACTIVITY_LABEL}")
    if old_client:
        assert receipt.read_bytes() == original_receipt
        assert guard.encrypted_file_digest(archive) == (record["size"], record["sha256"])

    if not tables:
        old = copy.deepcopy(record)
        old.pop("snapshot")
        recovery.save_private_json(folder / (archive.name + recovery.RECORD_SUFFIX), old, replace=True)
        assert recovery_restore.restore_backup(offline_restore_settings, archive.name, confirmed=True).status == "validated"
        assert recovery.operation_record(folder, old, recovery.RESTORE_SUFFIX)["comparison"] == "unavailable"


@pytest.mark.skipif(os.environ.get("RECOVERY_DOCKER_SYNTHETIC_TEST") != "1", reason="requires local disposable Docker")
@pytest.mark.parametrize("acquired", ["migrated"], indirect=True)
def test_restore_records_postgres_sqlstate_when_target_extension_is_missing(acquired, offline_restore_settings, monkeypatch):
    archive, folder, _, record, _ = acquired
    docker = recovery_restore.docker
    image = f"bakeryhub-missing-extension-{uuid4().hex}"
    dockerfile = f"""FROM {recovery_restore.IMAGE}
RUN rm /usr/share/postgresql/18/extension/pgcrypto.control
"""
    docker("build", "--network", "none", "--tag", image, "-", input_text=dockerfile, timeout=120)
    original_record = folder / (archive.name + recovery.RECORD_SUFFIX)
    source_bytes = original_record.read_bytes()

    monkeypatch.setattr(recovery_restore, "IMAGE", image)
    events = []
    try:
        with pytest.raises(recovery.RecoveryError, match="隔離DBへの復元で停止"):
            recovery_restore.restore_backup(offline_restore_settings, archive.name, confirmed=True,
                                            notify=lambda stage, _: events.append(stage))
    finally:
        docker("image", "rm", image)

    assert events == ["archive_checked", "isolated_ready"]
    saved = recovery.operation_record(folder, record, recovery.RESTORE_SUFFIX)
    assert saved["status"] == "failed"
    detail = saved["diagnostic"]
    assert detail["stage"] == "restore_stream"
    assert detail["category"] == "extension_unavailable"
    command = next(item for item in detail["commands"] if item["tool"] == "pg_restore")
    assert (command["exit_code"], command["category"], command["sqlstate"]) == (1, "extension_unavailable", "0A000")
    assert command["context"]["operation"] == "create_extension"
    assert command["context"]["reason"] == "extension_unavailable"
    assert "pgcrypto" not in repr(saved)
    assert guard.encrypted_file_digest(archive) == (record["size"], record["sha256"])
    assert original_record.read_bytes() == source_bytes
    assert not docker("container", "ls", "-aq", "--filter", f"label={recovery_restore.ACTIVITY_LABEL}")


@pytest.mark.skipif(os.environ.get("RECOVERY_DOCKER_SYNTHETIC_TEST") != "1", reason="requires local disposable Docker")
@pytest.mark.parametrize(("acquired", "reason", "setting", "backend"), [
    ("migrated_bad_setting", "invalid_setting", "timezone", "guc.c"),
    ("migrated_bad_function", "invalid_json_argument", None, "jsonfuncs.c"),
], indirect=["acquired"])
def test_restore_distinguishes_setting_and_function_failures_with_same_sqlstate(
    acquired, offline_restore_settings, reason, setting, backend,
):
    archive, folder, _, record, _ = acquired
    original_record = folder / (archive.name + recovery.RECORD_SUFFIX)
    source_bytes = original_record.read_bytes()
    with pytest.raises(recovery.RecoveryError, match="隔離DBへの復元で停止"):
        recovery_restore.restore_backup(offline_restore_settings, archive.name, confirmed=True)

    saved = recovery.operation_record(folder, record, recovery.RESTORE_SUFFIX)
    assert saved["status"] == "failed"
    detail = saved["diagnostic"]
    assert detail["stage"] == "restore_stream"
    command = next(item for item in detail["commands"] if item["tool"] == "pg_restore")
    assert (command["exit_code"], command["category"], command["sqlstate"]) == (1, "invalid_parameter_value", "22023")
    context = command["context"]
    assert context["reason"] == reason and context.get("setting") == setting
    assert (context["operation"], context["restore_phase"], context["toc_kind"]) == ("create_index", "processing_toc", "index")
    assert context["toc_id"] > 0
    assert context["server_source"].split(":")[0] == backend
    assert saved["archive_versions"].keys() == {"source_version", "pg_dump_version"}
    assert all(version.startswith("18.") for version in saved["archive_versions"].values())
    assert "fixture_private" not in repr(saved) and "fixture-private" not in repr(saved)
    assert guard.encrypted_file_digest(archive) == (record["size"], record["sha256"])
    assert original_record.read_bytes() == source_bytes
    assert not recovery_restore.docker("container", "ls", "-aq", "--filter",
                                       f"label={recovery_restore.ACTIVITY_LABEL}")


@pytest.mark.skipif(os.environ.get("RECOVERY_DOCKER_SYNTHETIC_TEST") != "1", reason="requires local disposable Docker")
def test_restore_never_accepts_the_entrypoint_temporary_postmaster(monkeypatch):
    docker = recovery_restore.docker
    image = f"bakeryhub-init-boundary-{uuid4().hex}"
    dockerfile = f"""FROM {recovery_restore.IMAGE}
RUN printf '%s\\n' '#!/bin/sh' 'touch /tmp/recovery-init-waiting' \\
    'while test ! -e /tmp/recovery-init-release; do sleep 0.1; done' \\
    'rm /tmp/recovery-init-waiting' > /docker-entrypoint-initdb.d/recovery-test.sh \\
    && chmod +x /docker-entrypoint-initdb.d/recovery-test.sh
"""
    docker("build", "--network", "none", "--tag", image, "-", input_text=dockerfile, timeout=120)
    monkeypatch.setattr(recovery_restore, "IMAGE", image)
    monkeypatch.setattr(recovery_restore, "require_memory", lambda: None)
    observations = []

    def overlap_temporary_server(*args, **kwargs):
        if args[:2] != ("exec", "-i") or args[-1] != recovery_restore.EMPTY_TARGET or observations:
            return docker(*args, **kwargs)
        container = args[2]
        deadline = time.monotonic() + 25
        while True:
            try:
                docker("exec", container, "test", "-f", "/tmp/recovery-init-waiting")
                break
            except recovery_diagnostics.CommandFailure:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        try:
            output = docker(*args, **kwargs)
            observations.append(True)
            return output
        except recovery_diagnostics.CommandFailure:
            observations.append(False)
            raise
        finally:
            docker("exec", container, "touch", "/tmp/recovery-init-release")

    monkeypatch.setattr(recovery_restore, "docker", overlap_temporary_server)
    try:
        with recovery_restore.isolated_container():
            assert observations == [False], "restore accepted the temporary initialization postmaster"
    finally:
        docker("image", "rm", image)
