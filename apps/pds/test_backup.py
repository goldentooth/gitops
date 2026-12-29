"""A deletion on the PDS volume must not delete the SeaweedFS copy (no versioning there)."""

import re
from pathlib import Path

SCRIPT = (Path(__file__).parent / "backup-configmap.yaml").read_text()


def verbs(destination):
    return re.findall(rf"rclone (\w+) \S+ {re.escape(destination)} ", SCRIPT)


def test_seaweedfs_keeps_deleted_actors_and_blocks():
    assert verbs("seaweedfs:pds-backup/actors/") == ["copy"]
    assert verbs("seaweedfs:pds-backup/blocks/") == ["copy"]


# --- the init container refuses to stage an empty or missing database ---

import os
import subprocess
import textwrap

CRONJOB = (Path(__file__).parent / "backup-cronjob.yaml").read_text()


def init_script():
    body = CRONJOB.split("name: sqlite-backup")[1].split("args:\n")[1].split("volumeMounts:")[0]
    return textwrap.dedent(body).removeprefix("- |\n")


def run_init(tmp_path, account, sequencer):
    """Run the init script with /pds and /tmp/backup moved under tmp_path and sqlite3 stubbed."""
    pds, staging, bin_dir = tmp_path / "pds", tmp_path / "staging", tmp_path / "bin"
    for d in (pds, bin_dir):
        d.mkdir()
    for name, content in (("account.sqlite", account), ("sequencer.sqlite", sequencer)):
        if content is not None:
            (pds / name).write_bytes(content)
    stub = bin_dir / "sqlite3"
    stub.write_text('#!/bin/sh\necho "$@" >> "$STUB_LOG"\n')
    stub.chmod(0o755)
    script = init_script().replace("/tmp/backup", str(staging)).replace("/pds", str(pds))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_LOG": str(tmp_path / "calls")}
    result = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return result, calls


def test_missing_database_stops_before_any_backup(tmp_path):
    result, calls = run_init(tmp_path, None, b"data")
    assert result.returncode != 0 and "account.sqlite" in result.stderr
    assert calls == ""


def test_empty_database_stops_before_any_backup(tmp_path):
    result, calls = run_init(tmp_path, b"data", b"")
    assert result.returncode != 0 and "sequencer.sqlite" in result.stderr
    assert calls == ""


def test_present_databases_are_backed_up(tmp_path):
    result, calls = run_init(tmp_path, b"data", b"data")
    assert result.returncode == 0, result.stderr
    assert calls.count(".backup") == 2
