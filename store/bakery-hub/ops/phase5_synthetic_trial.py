"""Prepare an isolated systemd user timer rehearsal without installing any unit."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


TESTS = (
    "test_configurable_time_disable_and_one_missed_run",
    "test_busy_conflict_is_limited_and_never_writes",
    "test_usb_resume_from_existing_archive_without_db_access",
    "test_expiry_",
    "test_notifications_deduplicate",
    "test_resume_near_calendar_boundary_claims_only_one_slot_after_reopen",
    "test_failed_expiry_notice_stays_visible_without_repeated_attempts",
)
PYTEST_ENTRY = "import sys; sys.path.insert(0, sys.argv.pop(1)); import pytest; sys.exit(pytest.main(sys.argv[1:]))"


def output(args, *, directory=None):
    return subprocess.check_output(args, cwd=directory, text=True, stderr=subprocess.DEVNULL).strip()


def target(directory, commit):
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("照合対象のコミットを40桁で指定してください。")
    root = Path(output(["git", "rev-parse", "--show-toplevel"], directory=directory))
    if directory != root / "store/bakery-hub":
        raise ValueError("試験用worktree内のstore/bakery-hubを指定してください。")
    if output(["git", "rev-parse", "HEAD"], directory=root) != commit:
        raise ValueError("照合対象とworktreeのHEADが一致しません。")
    if output(["git", "status", "--porcelain"], directory=root):
        raise ValueError("試験用worktreeに変更があります。")


def literal(value):
    value = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("制御文字を含むパスは設定できません。")
    return value.replace("%", "%%")


def quote(value):
    return '"' + literal(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def units(directory, commit, interpreter, stage):
    basename = stage.name
    command = " ".join(quote(item) for item in
                       (interpreter, "-IB", stage / "runner.py", "run", "--directory", directory, "--commit", commit))
    service = f"""[Unit]
Description=Bakery Hub Recovery synthetic timer rehearsal

[Service]
Type=oneshot
WorkingDirectory={literal(directory)}
ExecStart=:{command}
UMask=0077
TimeoutStartSec=90s
NoNewPrivileges=true
RestrictAddressFamilies=AF_UNIX
"""
    timer = f"""[Unit]
Description=Bakery Hub Recovery synthetic calendar rehearsal

[Timer]
OnCalendar=*-*-* *:*:00 Asia/Tokyo
AccuracySec=1s
Persistent=true
Unit={basename}.service

[Install]
WantedBy=timers.target
"""
    return {f"{basename}.service": service, f"{basename}.timer": timer}


def prepare(directory, commit, interpreter, parent):
    target(directory, commit)
    if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
        raise ValueError("pytestを利用できるPythonの絶対パスを指定してください。")
    stage = Path(tempfile.mkdtemp(prefix="bakeryhub-phase5-trial-", dir=parent))
    shutil.copyfile(__file__, stage / "runner.py")
    for name, content in units(directory, commit, interpreter, stage).items():
        (stage / name).write_text(content, encoding="utf-8")
    return stage


def rehearse(directory, commit, stage):
    if Path.cwd() != directory or not stage.name.startswith("bakeryhub-phase5-trial-"):
        raise ValueError("試験ユニットの作業ディレクトリまたは試験用パスが一致しません。")
    target(directory, commit)
    with tempfile.TemporaryDirectory(prefix="fixtures-", dir=stage) as temporary:
        root = Path(temporary)
        for child in ("home", "config", "data", "cache"):
            (root / child).mkdir()
        env = {"PATH": os.defpath, "HOME": str(root / "home"), "TMPDIR": str(root),
               "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
               "XDG_CACHE_HOME": str(root / "cache"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        outcome = subprocess.run(
            [sys.executable, "-IB", "-c", PYTEST_ENTRY, str(directory), "-c", os.devnull, "-p",
             "no:cacheprovider", "-q", "tests/test_recovery_schedule.py", "-k", " or ".join(TESTS)],
            env=env, timeout=75)
    if outcome.returncode:
        return outcome.returncode
    print("TRIAL_SYNTHETIC_PASSED", flush=True)
    try:
        subprocess.run(["/usr/bin/notify-send", "--app-name=Bakery Hub Recovery",
                        "Bakery Hub Recovery 合成試験", "タイマーから合成試験が完了しました。"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)
    except subprocess.TimeoutExpired:
        print("TRIAL_NOTIFICATION_UNAVAILABLE reason=timeout", flush=True)
    except subprocess.CalledProcessError as error:
        print(f"TRIAL_NOTIFICATION_UNAVAILABLE reason=nonzero_exit code={error.returncode}", flush=True)
    except FileNotFoundError:
        print("TRIAL_NOTIFICATION_UNAVAILABLE reason=command_missing", flush=True)
    except OSError:
        print("TRIAL_NOTIFICATION_UNAVAILABLE reason=local_error", flush=True)
    else:
        print("TRIAL_NOTIFICATION_SENT", flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    args = parser.parse_args()
    try:
        directory = args.directory.resolve(strict=True)
        if args.action == "prepare":
            print(prepare(directory, args.commit, args.python.absolute(), Path.home()))
            return 0
        return rehearse(directory, args.commit, Path(__file__).resolve().parent)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(exc if isinstance(exc, ValueError) else "試験環境の照合または実行に失敗しました。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
