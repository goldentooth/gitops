"""A deletion on the PDS volume must not delete the SeaweedFS copy (no versioning there)."""

import re
from pathlib import Path

SCRIPT = (Path(__file__).parent / "backup-configmap.yaml").read_text()


def verbs(destination):
    return re.findall(rf"rclone (\w+) \S+ {re.escape(destination)} ", SCRIPT)


def test_seaweedfs_keeps_deleted_actors_and_blocks():
    assert verbs("seaweedfs:pds-backup/actors/") == ["copy"]
    assert verbs("seaweedfs:pds-backup/blocks/") == ["copy"]
