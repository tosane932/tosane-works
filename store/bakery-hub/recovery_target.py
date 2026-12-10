"""読み取り検査と、承認済み候補だけに向ける単一接続の復元。"""

import configparser
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import tempfile

import production_backup_guard as guard
import recovery
import recovery_postgres as postgres
import recovery_snapshot


IDENTITY = """
SELECT jsonb_build_object(
    'database', current_database(),
    'database_oid', oid::bigint,
    'role', current_user,
    'role_oid', (SELECT oid::bigint FROM pg_roles WHERE rolname = current_user),
    'address', host(inet_server_addr()),
    'port', inet_server_port(),
    'version_num', current_setting('server_version_num')::int,
    'tls', (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()),
    'owns_database', pg_get_userbyid(datdba) = current_user,
    'superuser', current_setting('is_superuser')::boolean,
    'can_create', has_schema_privilege(current_user, 'public', 'USAGE')
                  AND has_schema_privilege(current_user, 'public', 'CREATE')
) FROM pg_database WHERE datname = current_database()
"""
EXCLUSIVE = """NOT EXISTS (
    SELECT 1 FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid()
) AND NOT EXISTS (
    SELECT 1 FROM pg_prepared_xacts WHERE database = current_database()
)"""
EMPTY = """
    NOT EXISTS (SELECT 1 FROM pg_namespace
                WHERE nspname NOT IN ('public','pg_catalog','information_schema','pg_toast')
                  AND nspname !~ '^pg_(temp|toast_temp)_[0-9]+$')
AND NOT EXISTS (SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_type WHERE typnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_collation WHERE collnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_operator WHERE oprnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_conversion WHERE connamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_opclass WHERE opcnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_opfamily WHERE opfnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_ts_dict WHERE dictnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_ts_parser WHERE prsnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_ts_template WHERE tmplnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_statistic_ext WHERE stxnamespace = 'public'::regnamespace)
AND NOT EXISTS (SELECT 1 FROM pg_cast WHERE oid >= 16384)
AND NOT EXISTS (SELECT 1 FROM pg_language WHERE lanname NOT IN ('internal','c','sql','plpgsql'))
AND NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname <> 'plpgsql')
AND NOT EXISTS (SELECT 1 FROM pg_event_trigger)
AND NOT EXISTS (SELECT 1 FROM pg_largeobject_metadata)
AND NOT EXISTS (SELECT 1 FROM pg_publication)
AND NOT EXISTS (SELECT 1 FROM pg_foreign_data_wrapper)
AND NOT EXISTS (SELECT 1 FROM pg_foreign_server)
AND NOT EXISTS (SELECT 1 FROM pg_default_acl)
AND NOT EXISTS (SELECT 1 FROM pg_seclabel)
"""
PROBE = f"""
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog;
SELECT json_build_object('identity', ({IDENTITY}), 'empty', ({EMPTY}), 'exclusive', ({EXCLUSIVE}));
COMMIT;
"""
SEQUENCE_SAFETY = r"""
SELECT format($fmt$
    SELECT json_build_object('kind','sequence_risk','unsafe',
        next_value NOT BETWEEN %1$s AND %2$s OR
        (SELECT CASE WHEN %3$s > 0 THEN max(%4$I) >= next_value
                     ELSE min(%4$I) <= next_value END FROM %5$I.%6$I) IS TRUE)
    FROM (SELECT last_value::numeric + CASE WHEN is_called THEN %3$s ELSE 0 END AS next_value
          FROM %7$I.%8$I) AS sequence_value;
$fmt$, s.seqmin, s.seqmax, s.seqincrement, a.attname, tn.nspname, t.relname, sn.nspname, c.relname)
FROM pg_sequence s
JOIN pg_class c ON c.oid = s.seqrelid
JOIN pg_namespace sn ON sn.oid = c.relnamespace
JOIN pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = c.oid
    AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a','i')
JOIN pg_class t ON t.oid = d.refobjid
JOIN pg_namespace tn ON tn.oid = t.relnamespace
JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
WHERE sn.nspname NOT IN ('pg_catalog','pg_toast','information_schema')
\gexec
"""
WRITE_TIMEOUT = 1500
COMMIT_MARKER = "BAKERY_RECOVERY_COMMIT_OK"
# pipefail と ON_ERROR_STOP の両方を使い、復号・SQL生成の完走前に COMMIT を渡さない。
STREAM = r'''
set -euo pipefail
{
    cat -- "$1" || exit $?
    age --decrypt --identity "$2" "$3" |
        pg_restore --exit-on-error --no-owner --no-acl --file=- || exit $?
    printf '\n'
    cat -- "$4"
} | psql -X -w -qAt -v ON_ERROR_STOP=1 -v "target_identity=$5" --dbname "service=$6" -f -
'''


@dataclass(frozen=True)
class Candidate:
    service: str
    database: str
    host: str
    render_id: str
    role: str
    port: int
    config_sha256: str


def inspect(directory, service):
    guard.private_directory(directory)
    config_path = guard.private_file(directory / "pg_service.conf")
    guard.private_file(directory / "pgpass")
    config = configparser.ConfigParser(interpolation=None)
    with config_path.open(encoding="utf-8") as stream:
        config.read_file(stream)
    if config.defaults() or not guard.SERVICE.fullmatch(service):
        raise ValueError("Invalid candidate service")
    record = dict(config[service])
    match = recovery.RENDER_HOST.fullmatch(record.get("host", ""))
    if (not match or record.keys() - {"host", "port", "dbname", "user", "sslmode"}
            or record.get("sslmode") != "verify-full"
            or not all(guard.DATABASE.fullmatch(record.get(key, "")) for key in ("dbname", "user"))
            or not re.fullmatch(r"[0-9]{1,5}", record.get("port", "5432"))):
        raise ValueError("Candidate requires one explicit TLS host, database and role")
    record.setdefault("port", "5432")
    port = int(record["port"])
    if not 1 <= port <= 65535:
        raise ValueError("Invalid candidate port")
    digest = hashlib.sha256(recovery.json_bytes(record)).hexdigest()
    return Candidate(service, record["dbname"], record["host"], match[1], record["user"], port, digest), record


@contextmanager
def connection(directory, expected):
    candidate, options = inspect(directory, expected.service)
    if candidate != expected:
        raise ValueError("Registered candidate configuration changed")
    with recovery.service_connection(directory, candidate.service, options) as env:
        yield env


def psql(candidate):
    return ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "--dbname", f"service={candidate.service}"]


def probe(candidate, env):
    result = json.loads(recovery.run(psql(candidate) + ["-c", PROBE], env=env, timeout=25))
    identity = result["identity"]
    if (identity["database"] != candidate.database or identity["role"] != candidate.role
            or identity["tls"] is not True or identity["owns_database"] is not True
            or identity["can_create"] is not True or identity["superuser"] is not False
            or postgres.release(postgres.server_release(identity["version_num"]))[0] != postgres.SUPPORTED_MAJOR
            or not ipaddress.ip_address(identity["address"])
            or type(identity["port"]) is not int or not 1 <= identity["port"] <= 65535
            or any(type(identity[key]) is not int or identity[key] <= 0 for key in ("database_oid", "role_oid"))
            or any(type(result[key]) is not bool for key in ("empty", "exclusive"))):
        raise ValueError("Candidate live identity, TLS or privileges failed")
    return result


def require_compatible(versions, identity, env):
    server = postgres.server_release(identity["version_num"])
    restore = recovery.local_client_release("pg_restore", env=env)
    psql_release = recovery.local_client_release("psql", env=env)
    if (any(postgres.release(version)[0] != postgres.SUPPORTED_MAJOR
            for version in (server, restore, psql_release, versions["pg_dump_version"], versions["source_version"]))
            or (postgres.uses_legacy_attribute_dump(versions["source_version"], versions["pg_dump_version"])
                and postgres.release(server) < postgres.ATTRIBUTE_VERSION_RELEASE)):
        raise ValueError("Unverified PostgreSQL release combination")
    return versions | {"target_server": server, "pg_restore": restore, "psql": psql_release}


def transaction_check(*, empty):
    requirements = f"({EXCLUSIVE}) AND ({EMPTY})" if empty else f"({EXCLUSIVE})"
    return f"""SET LOCAL search_path = pg_catalog;
SELECT (({IDENTITY}) IS NOT DISTINCT FROM :'target_identity'::jsonb AND {requirements}) AS target_ok \\gset
\\if :target_ok
\\else
SELECT 1 / 0;
\\endif
"""


def restore(candidate, identity, archive, key, env, private_dir):
    # 最初と最後の検査は復元SQLと同じ接続・トランザクションで行う。
    with tempfile.TemporaryDirectory(prefix="transaction-", dir=private_dir) as tmp:
        directory = Path(tmp)
        opening, closing = directory / "begin.sql", directory / "commit.sql"
        opening.write_text("BEGIN;\n"
                           "SET LOCAL lock_timeout = '10s';\n"
                           "SET LOCAL idle_in_transaction_session_timeout = '90s';\n"
                           + transaction_check(empty=True)
                           + "SELECT pg_advisory_xact_lock(1522988, 4);\n"
                           + transaction_check(empty=True) + "\\o /dev/null\n", encoding="utf-8")
        closing.write_text(transaction_check(empty=False) + "COMMIT;\n\\o\n"
                           f"\\echo {COMMIT_MARKER}\n", encoding="utf-8")
        env = {key: value for key, value in env.items()
               if key not in {"BASH_ENV", "ENV"} and not key.startswith("BASH_FUNC_")}
        result = recovery.run(
            ["bash", "--noprofile", "--norc", "-c", STREAM, "recovery", str(opening), str(key), str(archive),
             str(closing), json.dumps(identity), candidate.service], env=env, timeout=WRITE_TIMEOUT)
    if result.splitlines()[-1:] != [COMMIT_MARKER]:
        raise ValueError("Restore commit confirmation missing")


def compare(candidate, identity, baseline, revision, env):
    # 同じ読み取り接続上で候補の識別と排他を検査し、取得時点のマニフェストと比較する。
    script = recovery_snapshot.isolated_sql(baseline["algorithm"])
    begin, body = script.split("\n", 1)
    checked = (begin + "\n" + transaction_check(empty=False) + body.removesuffix("COMMIT;\n")
               + "SET LOCAL search_path = pg_catalog;\n" + SEQUENCE_SAFETY + "COMMIT;\n")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="compare-") as sql:
        sql.write(checked)
        sql.flush()
        output = recovery.run(psql(candidate) + ["-v", f"target_identity={json.dumps(identity)}", "-f", sql.name],
                              env=env, timeout=900)
    manifest_lines = []
    sequence_risk = False
    for line in output.splitlines():
        item = json.loads(line)
        if item.get("kind") == "sequence_risk":
            sequence_risk |= item["unsafe"] is not False
        else:
            manifest_lines.append(line)
    actual = recovery_snapshot.parse_manifest("\n".join(manifest_lines), baseline["algorithm"])
    comparison, problems = recovery_snapshot.compare(baseline, actual, revision)
    if sequence_risk:
        problems.append("シーケンスの次回採番")
    return comparison, problems, len(actual["tables"])
