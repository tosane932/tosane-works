"""Allowlist restore diagnostics. Child stderr is consumed in memory and never saved."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import os
import re
import signal
import subprocess
from threading import Thread

import production_backup_guard as guard


SQLSTATES = {
    b"08001": "connection_unavailable", b"08006": "connection_lost", b"57P01": "connection_lost",
    b"57P03": "server_starting", b"42501": "permission_denied", b"0A000": "unsupported_feature",
    b"42704": "missing_database_object", b"42P01": "missing_database_object",
    b"23503": "constraint_violation", b"23505": "constraint_violation", b"53100": "storage_full",
}
# Only match tool diagnostic lines. PostgreSQL's context, SQL and row text are ignored.
PG_LINE = re.compile(rb"^(?:psql:.*?:\s+|pg_restore: error: (?:could not execute query: |COPY failed for table .*?: )?)?"
                     rb"(?:fatal|error):\s+(?:(?P<sqlstate>[0-9a-z]{5}):\s+)?(?P<detail>.*)", re.I)
DOCKER_LINE = re.compile(rb"^(?:docker: |error response from daemon: |error: |oci runtime exec failed: )", re.I)


@dataclass(frozen=True)
class CommandStatus:
    tool: str
    exit_code: int | None
    category: str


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
        if pg["sqlstate"] and (category := SQLSTATES.get(pg["sqlstate"].upper())):
            return category
        detail = pg["detail"]
        if detail.startswith(b"extension ") and b" is not available" in detail:
            return "extension_unavailable"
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


class StderrSummary:
    def __init__(self, tool):
        self.tool = tool
        self.category = None

    def consume(self, reader):
        with reader:
            continuation = False
            while line := reader.readline(4096):
                if not continuation:
                    category = classify_line(self.tool, line)
                    if category and self.category in {None, "sql_error", "docker_command_failed"}:
                        self.category = category
                continuation = not line.endswith(b"\n")

    def result(self, code):
        category = self.category or ("pipe_closed" if code == -signal.SIGPIPE else "command_failed")
        tool = "docker" if category.startswith("docker_") or category == "container_unavailable" else self.tool
        return CommandStatus(tool, code, category)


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
            "commands": [asdict(item) for item in commands]}
