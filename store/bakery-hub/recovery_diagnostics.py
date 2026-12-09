"""Allowlist restore diagnostics. Child stderr is consumed in memory and never saved."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import os
import re
import signal
import subprocess
from threading import Thread

import production_backup_guard as guard


SQLSTATES = {
    "08001": "connection_unavailable", "08006": "connection_lost", "57P01": "connection_lost",
    "57P03": "server_starting", "42501": "permission_denied", "0A000": "unsupported_feature",
    "22001": "value_too_long", "22003": "numeric_out_of_range", "22021": "invalid_encoding",
    "22023": "invalid_parameter_value",
    "22P02": "invalid_input_value", "23502": "not_null_violation", "23503": "foreign_key_violation",
    "23505": "unique_violation", "23514": "check_violation", "23P01": "exclusion_violation",
    "25006": "read_only_transaction", "3F000": "missing_schema", "42601": "sql_syntax",
    "42703": "missing_column", "42704": "missing_database_object", "42710": "duplicate_object",
    "42883": "missing_function", "42P01": "missing_table", "42P07": "duplicate_table",
    "53100": "storage_full", "53200": "out_of_memory", "54000": "program_limit",
    "55P03": "lock_unavailable", "57014": "query_canceled", "58P01": "missing_server_file",
    "P0001": "raised_exception", "XX000": "internal_database_error",
}
# Only fixed diagnostic values may be retained from PostgreSQL stderr.
PG_LINE = re.compile(rb"^(?:psql:.*?:\s+|pg_restore: error: (?:could not execute query: |COPY failed for table .*?: )?)?"
                     rb"(?:fatal|error):\s+(?:(?P<sqlstate>[0-9a-z]{5}):\s+)?(?P<detail>.*)", re.I)
DOCKER_LINE = re.compile(rb"^(?:docker: |error response from daemon: |error: |oci runtime exec failed: )", re.I)
SQL_ERROR_DETAILS = (
    (b"extension ", (b" is not available", b" has no installation script", b" has no update path"),
     "extension_unavailable"),
    (b"could not access file ", (b"no such file",), "missing_server_file"),
    (b"tablespace ", (b" does not exist",), "tablespace_missing"),
    (b"unrecognized configuration parameter ", (), "setting_unrecognized"),
    (b"invalid value for parameter ", (), "invalid_parameter_value"),
    (b"null value in column ", (b"not-null constraint",), "not_null_violation"),
    (b"insert or update on table ", (b"violates foreign key constraint",), "foreign_key_violation"),
    (b"duplicate key value violates unique constraint ", (), "unique_violation"),
    (b"new row for relation ", (b"violates check constraint",), "check_violation"),
    (b"conflicting key value violates exclusion constraint ", (), "exclusion_violation"),
)
SETTING_NAMES = frozenset("""
    check_function_bodies client_encoding client_min_messages datestyle default_table_access_method
    default_tablespace default_text_search_config default_transaction_read_only escape_string_warning
    idle_in_transaction_session_timeout
    intervalstyle lc_collate lc_ctype lc_messages lock_timeout row_security search_path session_replication_role
    standard_conforming_strings statement_timeout timezone transaction_timeout xmloption
    pg_stat_statements.track pg_stat_statements.track_utility
""".split())
FUNCTION_NAMES = frozenset("""
    set_config setval nextval currval jsonb_array_length json_array_length jsonb_each json_each
    jsonb_object_keys json_object_keys jsonb_path_query jsonb_path_exists to_char to_date to_timestamp
    date_trunc date_bin convert convert_from convert_to encode decode format lo_create
""".split())
BACKEND_FILES = frozenset("""
    guc.c guc_funcs.c guc_hooks.c sequence.c datetime.c timestamp.c formatting.c varlena.c
    json.c jsonb.c jsonfuncs.c jsonpath_exec.c arrayfuncs.c numeric.c locale.c pg_locale.c
    pg_locale_icu.c pg_locale_libc.c collationcmds.c extension.c tablecmds.c indexcmds.c index.c
    copy.c copyfrom.c copyfromparse.c encode.c pg_conversion.c mbutils.c multibyte.c
    px.c pgcrypto.c pgp-pgsql.c pl_exec.c
""".split())
TOC = re.compile(rb"^pg_restore: from TOC entry ([1-9][0-9]{0,9}); [0-9]+ [0-9]+ (.+)", re.I)
RESTORE_PHASES = {
    b"pg_restore: while INITIALIZING:": "initializing",
    b"pg_restore: while PROCESSING TOC:": "processing_toc",
    b"pg_restore: while FINALIZING:": "finalizing",
}
TOC_KINDS = ("sequence set", "sequence owned by", "foreign table", "table data", "fk constraint",
             "materialized view data", "materialized view", "database properties",
             "operator class", "event trigger", "table", "sequence", "index", "constraint",
             "trigger", "extension", "function", "procedure", "schema", "collation",
             "type", "default", "domain", "operator", "policy", "comment", "acl", "view")
PARAMETER_MESSAGE = re.compile(rb'^\s*(invalid value for parameter|unrecognized configuration parameter) "([a-z_][a-z_0-9.]*)"', re.I)
SET_COMMAND = re.compile(rb'^set\s+(?:(?:local|session)\s+)?(?:"([a-z_][a-z_0-9.]*)"|([a-z_][a-z_0-9.]*))\s*(?:=|\bto\b)')
FUNCTION_COMMAND = re.compile(rb'^(?:select|call)\s+(?:(?:pg_catalog\.)?([a-z_][a-z_0-9]*)|[a-z_][a-z_0-9]*\.[a-z_][a-z_0-9]*)\s*\(')
COMMAND_TYPES = (
    (rb"^create\s+(?:unique\s+)?index\b", "create_index"),
    (rb"^create\s+extension\b", "create_extension"),
    (rb"^alter\s+extension\b", "alter_extension"),
    (rb"^create\s+collation\b", "create_collation"),
    (rb"^create\s+sequence\b", "create_sequence"),
    (rb"^alter\s+sequence\b", "alter_sequence"),
    (rb"^create\s+(?:or\s+replace\s+)?(?:function|procedure)\b", "create_routine"),
    (rb"^alter\s+(?:function|procedure)\b", "alter_routine"),
    (rb"^alter\s+table\b", "alter_table"),
    (rb"^create\s+table\b", "create_table"),
    (rb"^copy\b", "copy_data"),
    (rb"^insert\b", "insert_data"),
)
ARCHIVE_VERSION = re.compile(rb"^;[ \t]*Dumped (from database|by pg_dump) version:[ \t]*([0-9]{1,3}(?:\.[0-9]{1,3}){0,2})(?=[ \t\r\n]|$)", re.MULTILINE)


@dataclass(frozen=True)
class CommandStatus:
    tool: str
    exit_code: int | None
    category: str
    sqlstate: str | None = None
    context: dict | None = None


class CommandFailure(subprocess.SubprocessError):
    def __init__(self, *commands):
        super().__init__("An isolated restore command failed")
        self.commands = commands


def classify_line(tool, line):
    line = line.lower()
    if tool == "age" and line.startswith(b"age: error:"):
        if b"no identity matched" in line or b"failed to parse identity" in line:
            return "decryption_key"
        if b"authentication failed" in line or b"failed to decrypt" in line or b"unexpected eof" in line:
            return "ciphertext_invalid"
        if b"broken pipe" in line:
            return "pipe_closed"
    if DOCKER_LINE.match(line) and tool != "age":
        if b"no such container" in line or b"is not running" in line:
            return "container_unavailable"
        if b"permission denied" in line:
            return "docker_permission"
        if b"cannot connect to the docker daemon" in line:
            return "docker_unavailable"
        return "docker_command_failed"
    if tool not in {"psql", "pg_restore"}:
        return None
    pg = PG_LINE.match(line)
    if pg:
        detail = pg["detail"]
        for prefix, markers, category in SQL_ERROR_DETAILS:
            if detail.startswith(prefix) and (not markers or any(marker in detail for marker in markers)):
                return category
        if pg["sqlstate"] and (category := SQLSTATES.get(pg["sqlstate"].decode("ascii").upper())):
            return category
        if detail.startswith((b"terminating connection", b"the database system is shutting down")):
            return "connection_lost"
        if detail.startswith(b"the database system is starting up"):
            return "server_starting"
        if detail.startswith(b"permission denied"):
            return "permission_denied"
        if b"no space left on device" in detail:
            return "storage_full"
        return "sql_error"
    if line.startswith((b"pg_restore: error:", b"psql: error:")):
        if b"unsupported version" in line and b"file header" in line:
            return "archive_version_unsupported"
        if b"does not appear to be a valid archive" in line or b"could not read from input file" in line:
            return "archive_unreadable"
        if b"server closed the connection unexpectedly" in line or b"lost synchronization" in line:
            return "connection_lost"
        if b"connection " in line and (b"no such file" in line or b"connection refused" in line):
            return "connection_unavailable"
    return None


def restore_sql_failure(error, sqlstate, source=None):
    category = SQLSTATES.get(sqlstate)
    if not category:
        return error
    location = re.fullmatch(r"([a-z_][a-z_0-9-]*\.c):([1-9][0-9]{0,5})", source or "")
    backend = {"server_source": source} if location and location[1] in BACKEND_FILES else {}
    return CommandFailure(*(
        replace(item, sqlstate=sqlstate, category=category if item.category in {"command_failed", "sql_error"}
                else item.category, context=((item.context or {}) | backend) or None)
        if item.tool == "pg_restore" and item.exit_code is not None else item
        for item in error.commands
    ))


def setting_name(name):
    key = name.decode("ascii").lower()
    return {"setting": key} if key in SETTING_NAMES else {}


def error_context(detail):
    detail = detail.lower()
    if parameter := PARAMETER_MESSAGE.match(detail):
        reason = "invalid_setting" if parameter[1] == b"invalid value for parameter" else "unknown_setting"
        return {"reason": reason} | setting_name(parameter[2])
    if detail.startswith(b"setval: value ") and b" is out of bounds for sequence " in detail:
        return {"reason": "sequence_out_of_bounds", "function": "setval"}
    if detail.startswith((b"cannot get array length of a ", b"cannot extract elements from a ",
                          b"cannot call jsonb_each on a ", b"cannot call json_each on a ")):
        return {"reason": "invalid_json_argument"}
    if detail.startswith(b"extension ") and b" is not available" in detail:
        return {"reason": "extension_unavailable"}
    return {}


def statement_context(statement):
    command = statement.strip().lower()
    if match := SET_COMMAND.match(command):
        return {"operation": "set_parameter"} | setting_name(match[1] or match[2])
    if match := FUNCTION_COMMAND.match(command):
        function = match[1].decode("ascii") if match[1] else None
        if function in FUNCTION_NAMES:
            operation = {"setval": "sequence_setval", "set_config": "set_parameter"}.get(function, "function_call")
            return {"operation": operation, "function": function}
        return {"operation": "function_call"}
    for prefix, operation in COMMAND_TYPES:
        if re.match(prefix, command):
            return {"operation": operation}
    return {}


def archive_versions(listing):
    labels = {b"from database": "source_version", b"by pg_dump": "pg_dump_version"}
    return {labels[origin]: version.decode("ascii") for origin, version in ARCHIVE_VERSION.findall(listing)}


class RestoreContext:
    def __init__(self):
        self.phase = {}
        self.toc = {}
        self.error = None
        self.statement = {}
        self.read_statement = False
        self.statement_seen = False

    def consume(self, line, pg):
        if self.error is None:
            if phase := RESTORE_PHASES.get(line.rstrip(b"\r\n")):
                self.phase = {"restore_phase": phase}
            if toc := TOC.match(line):
                kind = next((kind for kind in TOC_KINDS if toc[2].lower().startswith(kind.encode() + b" ")), None)
                self.toc = {"toc_id": int(toc[1])}
                if kind:
                    self.toc["toc_kind"] = kind.replace(" ", "_")
            if pg:
                self.error = error_context(pg["detail"])
                if line.startswith(b'pg_restore: error: COPY failed for table '):
                    self.statement = {"operation": "copy_data"}
        elif not self.statement_seen:
            if line.startswith(b"Command was:"):
                self.read_statement = True
                line = line.removeprefix(b"Command was:")
            if self.read_statement and line.strip():
                self.statement |= statement_context(line)
                self.statement_seen = True

    def result(self):
        if self.error is None:
            return None
        return (self.phase | self.toc | self.statement | self.error) or None


class StderrSummary:
    def __init__(self, tool):
        self.tool = tool
        self.category = None
        self.sqlstate = None
        self.context = RestoreContext() if tool == "pg_restore" else None

    def consume(self, reader):
        with reader:
            continuation = False
            while line := reader.readline(4096):
                if not continuation:
                    category = classify_line(self.tool, line)
                    pg = PG_LINE.match(line) if self.tool in {"psql", "pg_restore"} else None
                    if self.context:
                        self.context.consume(line, pg)
                    if category and self.category in {None, "sql_error", "docker_command_failed"}:
                        self.category = category
                        state = pg["sqlstate"].decode("ascii").upper() if pg and pg["sqlstate"] else None
                        self.sqlstate = state if state in SQLSTATES else None
                continuation = not line.endswith(b"\n")

    def result(self, code):
        category = self.category or ("pipe_closed" if code == -signal.SIGPIPE else "command_failed")
        tool = "docker" if category.startswith("docker_") or category == "container_unavailable" else self.tool
        return CommandStatus(tool, code, category, self.sqlstate, self.context.result() if self.context else None)


@contextmanager
def observed_stderr(tool):
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as sink:
        source = os.fdopen(reader, "rb")
        summary = StderrSummary(tool)
        worker = Thread(target=summary.consume, args=(source,), daemon=True)
        try:
            worker.start()
        except RuntimeError:
            source.close()
            raise
        try:
            yield sink, summary
        finally:
            sink.close()
            worker.join()


def launch_failure(tool, exc):
    category = ("command_missing" if isinstance(exc, FileNotFoundError) else
                "command_permission" if isinstance(exc, PermissionError) else "command_launch")
    return CommandFailure(CommandStatus(tool, None, category))


def run(command, *, tool, env, timeout, input_text=None):
    with observed_stderr(tool) as (stderr, summary):
        try:
            result = subprocess.run(command, env=env, input=input_text, stdout=subprocess.PIPE,
                                    stderr=stderr, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise CommandFailure(CommandStatus(tool, None, "timeout")) from None
        except OSError as exc:
            raise launch_failure(tool, exc) from None
    if result.returncode:
        raise CommandFailure(summary.result(result.returncode))
    return result.stdout.strip()


def restore_pipe(producer, consumer, *, env, timeout, capture=False, allow_producer_early_exit=False):
    # In the Docker case, its exec client forwards PostgreSQL stderr and exit status.
    with observed_stderr("age") as (age_stderr, age), observed_stderr("pg_restore") as (pg_stderr, pg):
        try:
            return guard.pipe_commands(producer, consumer, env=env, timeout=timeout, capture=capture,
                                       allow_producer_early_exit=allow_producer_early_exit,
                                       producer_stderr=age_stderr, consumer_stderr=pg_stderr)
        except guard.StreamCommandError as exc:
            codes = exc.producer_code, exc.consumer_code
        except subprocess.TimeoutExpired as exc:
            tool = "age" if exc.cmd == producer else "pg_restore"
            raise CommandFailure(CommandStatus(tool, None, "timeout")) from None
        except OSError as exc:
            tool = "age" if exc.filename == producer[0] else "docker" if consumer[0] == "docker" else "pg_restore"
            raise launch_failure(tool, exc) from None
    commands = tuple(summary.result(code) for summary, code in zip((age, pg), codes) if code)
    raise CommandFailure(*commands)


def diagnostic(stage, error, fallback):
    commands = error.commands if isinstance(error, CommandFailure) else ()
    meaningful = next((item for item in commands if item.category not in {"pipe_closed", "command_failed"}), None)
    primary = meaningful or (commands[-1] if commands else None)
    return {"stage": stage, "category": primary.category if primary else fallback,
            "commands": [{key: value for key, value in asdict(item).items()
                          if key not in {"sqlstate", "context"} or value is not None}
                         for item in commands]}
