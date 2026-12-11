"""Validate the temporary rehearsal files without touching the user manager."""

from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from ops import phase5_synthetic_trial as trial


def test_trial_unit_passes_parser_and_uses_pinned_working_directory(tmp_path):
    app = tmp_path / "work tree" / "store" / "bakery-hub"
    app.mkdir(parents=True)
    stage = tmp_path / "bakeryhub-phase5-trial-test"
    stage.mkdir()
    generated = trial.units(app, "a" * 40, Path(sys.executable), stage)
    service = generated[f"{stage.name}.service"]
    timer = generated[f"{stage.name}.timer"]
    assert f"WorkingDirectory={app}\n" in service
    assert "RestrictAddressFamilies=AF_UNIX" in service
    assert "runner.py" in service and "recovery_cli.py" not in service
    assert "Persistent=true" in timer
    paths = []
    for name, content in generated.items():
        path = stage / name
        path.write_text(content, encoding="utf-8")
        paths.append(path)
    if shutil.which("systemd-analyze"):
        subprocess.run(["systemd-analyze", "verify", *paths], check=True, capture_output=True)


def test_prepare_rejects_wrong_commit_before_creating_trial_files(tmp_path, monkeypatch):
    app = tmp_path / "store" / "bakery-hub"
    app.mkdir(parents=True)
    outputs = iter((str(tmp_path), "b" * 40))
    monkeypatch.setattr(trial, "output", lambda *args, **kwargs: next(outputs))
    with pytest.raises(ValueError, match="HEAD"):
        trial.prepare(app, "a" * 40, Path(sys.executable), tmp_path)
    assert list(tmp_path.iterdir()) == [tmp_path / "store"]
