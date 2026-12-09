import json
import subprocess
import sys

import pytest

import recovery_diagnostics as diagnostics


def test_postgres_client_classification_discards_context_and_connection_details():
    script = """
import sys
print('psql:/secret path:14: ERROR:  57P01: terminating connection with secret customer', file=sys.stderr)
print('CONTEXT: confidential record', file=sys.stderr)
sys.exit(3)
"""
    with pytest.raises(diagnostics.CommandFailure) as caught:
        diagnostics.run([sys.executable, "-c", script], tool="psql", env=None, timeout=5)
    assert diagnostics.diagnostic("manifest_sql", caught.value, "unknown") == {
        "stage": "manifest_sql", "category": "connection_lost",
        "commands": [{"tool": "psql", "exit_code": 3, "category": "connection_lost"}],
    }
    assert "secret" not in str(caught.value)


def test_stream_records_both_exit_codes_without_plain_rows():
    producer = [sys.executable, "-c", "raise SystemExit(10)"]
    consumer = [sys.executable, "-c", """
import sys
print('pg_restore: error: could not execute query: ERROR: extension "secret-extension" is not available', file=sys.stderr)
print('DETAIL: secret local path', file=sys.stderr)
print('Command was: secret production SQL', file=sys.stderr)
sys.exit(1)
"""]
    with pytest.raises(diagnostics.CommandFailure) as caught:
        diagnostics.restore_pipe(producer, consumer, env=None, timeout=5)
    saved = diagnostics.diagnostic("restore_stream", caught.value, "unknown")
    assert saved == {"stage": "restore_stream", "category": "extension_unavailable", "commands": [
        {"tool": "age", "exit_code": 10, "category": "command_failed"},
        {"tool": "pg_restore", "exit_code": 1, "category": "extension_unavailable"},
    ]}
    assert "secret" not in json.dumps(saved)


def test_age_error_is_distinct_from_a_downstream_invalid_archive():
    producer = [sys.executable, "-c", """
import sys
print('age: error: no identity matched any of the recipients: secret key path', file=sys.stderr)
sys.exit(1)
"""]
    consumer = [sys.executable, "-c", """
import sys
print('pg_restore: error: input file does not appear to be a valid archive', file=sys.stderr)
sys.exit(1)
"""]
    with pytest.raises(diagnostics.CommandFailure) as caught:
        diagnostics.restore_pipe(producer, consumer, env=None, timeout=5)
    assert diagnostics.diagnostic("restore_stream", caught.value, "unknown")["category"] == "decryption_key"


def test_timeout_and_unrecognized_stderr_are_safe():
    with pytest.raises(diagnostics.CommandFailure) as caught:
        diagnostics.run([sys.executable, "-c", "import time; time.sleep(2)"], tool="docker", env=None, timeout=.1)
    status, = caught.value.commands
    assert (status.exit_code, status.category) == (None, "timeout")

    text = "private text " + "a" * 13000 + "psql: error: connection refused"
    program = "import sys; sys.stderr.write(sys.argv[1]); sys.exit(5)"
    with pytest.raises(diagnostics.CommandFailure) as caught:
        diagnostics.run([sys.executable, "-c", program, text], tool="psql", env=None, timeout=5)
    status, = caught.value.commands
    assert (status.exit_code, status.category) == (5, "command_failed")
