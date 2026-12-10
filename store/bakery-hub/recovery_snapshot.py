"""PostgreSQL 18 の同一スナップショットと比較用の集約記録。"""

from contextlib import contextmanager
import json
from pathlib import Path
import re
import selectors
import subprocess


LEGACY_ALGORITHM = "pg18-record-sha256-v1"
ALGORITHM = "pg18-record-sha256-v2"
MANIFEST_SQL = Path(__file__).resolve().parent / "docs/g580-recovery-manifest.sql"
BEGIN = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;"
SNAPSHOT_NAME = re.compile(r"[0-9A-Fa-f]+-[0-9A-Fa-f]+-[0-9]+")
DIGEST = re.compile(r"[0-9a-f]{64}")


def parse_manifest(output, algorithm=ALGORITHM):
    revisions, tables, objects, orphans, sequences = [], [], {}, [], []
    unsupported = 0
    for line in output.splitlines():
        item = json.loads(line)
        kind = item.pop("kind")
        if kind == "revision":
            revisions.append(item["value"])
        elif kind == "table":
            tables.append(item)
        elif kind == "object":
            objects[item.pop("category")] = item
        elif kind == "orphan":
            orphans.append(item)
        elif kind == "sequence_state":
            sequences.append(item)
        elif kind == "unsupported":
            unsupported += item["count"]
        else:
            raise ValueError("Unknown verification result")
    if (len(revisions) != 1 or not isinstance(revisions[0], str)
            or not revisions[0] or unsupported or not tables):
        raise ValueError("Revision, tables or object types cannot be verified")
    tables.sort(key=lambda row: (row["schema"], row["name"]))
    orphans.sort(key=lambda row: (row["schema"], row["table"], row["check"], row["count"]))
    sequences.sort(key=lambda row: (row["schema"], row["name"]))
    return {"algorithm": algorithm, "revision": revisions[0], "tables": tables,
            "objects": objects, "orphans": orphans, "sequence_states": sequences}


def validate_baseline(manifest, revision):
    if (not isinstance(manifest, dict) or manifest.get("algorithm") not in (LEGACY_ALGORITHM, ALGORITHM)
            or manifest.get("revision") != revision):
        raise ValueError("Unrecognized snapshot manifest")
    tables = manifest["tables"]
    if not isinstance(tables, list) or not tables:
        raise ValueError("Missing table inventory")
    keys = set()
    for row in tables:
        key = (row["schema"], row["name"])
        if (key in keys or not all(isinstance(part, str) and part for part in key)
                or type(row["rows"]) is not int or row["rows"] < 0
                or not DIGEST.fullmatch(row["sha256"])):
            raise ValueError("Invalid table fingerprint")
        keys.add(key)
    if not isinstance(manifest["objects"], dict) or not isinstance(manifest["orphans"], list):
        raise ValueError("Invalid object inventory")


@contextmanager
def exported_snapshot(connection, env):
    command = ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", connection, "-f", "-"]
    with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as process:
        try:
            process.stdin.write(f"{BEGIN}\nSELECT pg_export_snapshot();\n")
            process.stdin.flush()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                if not selector.select(25):
                    raise subprocess.TimeoutExpired(command, 25)
                token = process.stdout.readline(128).strip()
            if not SNAPSHOT_NAME.fullmatch(token):
                raise ValueError("Invalid exported snapshot")
            yield token
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


@contextmanager
def capture(service, env, run):
    """保持中のexporterと同じスナップショットを照合とpg_dumpへ渡す。"""
    connection = f"service={service}"
    with exported_snapshot(connection, env) as token:
        output = run(["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-v", "isolated=false",
                      "-v", "canonical_checks=true",
                      "-d", connection, "-c", BEGIN, "-c", f"SET TRANSACTION SNAPSHOT '{token}';",
                      "-f", str(MANIFEST_SQL), "-c", "COMMIT;"], env=env, timeout=900)
        yield token, parse_manifest(output)


def isolated_sql(algorithm=ALGORITHM):
    canonical = "true" if algorithm == ALGORITHM else "false"
    return (BEGIN + f"\n\\set isolated true\n\\set canonical_checks {canonical}\n"
            + MANIFEST_SQL.read_text(encoding="utf-8") + "\nCOMMIT;\n")


def compare(baseline, actual, revision):
    """復元DBの健全性と取得時点との照合結果を記録し、元DBには接続しない。"""
    problems = []
    if actual["revision"] != revision:
        problems.append("Alembic revision")
    if any(item["invalid"] for item in actual["objects"].values()):
        problems.append("制約・インデックス・内部トリガー")
    if any(item["count"] for item in actual["orphans"]):
        problems.append("孤立データ")
    if (len(actual["sequence_states"]) != actual["objects"].get("sequence", {}).get("count", 0)
            or any(type(item["last_value"]) is not int or type(item["is_called"]) is not bool
                   for item in actual["sequence_states"])):
        problems.append("シーケンスの状態")
    if baseline is None:
        comparison = "unavailable"
    else:
        matched = all(baseline[k] == actual[k] for k in ("algorithm", "tables", "objects", "orphans"))
        comparison = "matched" if matched else "mismatch"
        if not matched:
            problems.append("取得時点の表・構造・参照照合")
    return comparison, problems
