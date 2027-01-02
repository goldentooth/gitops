"""The Alloy tailer-removed drop must match vanished-file errors and nothing else."""
import re
from pathlib import Path

RELEASE = Path(__file__).with_name("release.yaml").read_text()
REASON = "alloy_tailed_file_removed_with_pod"


def pattern():
    lines = RELEASE.splitlines()
    i = next(n for n, l in enumerate(lines) if REASON in l)
    expr = next(l for l in reversed(lines[:i]) if l.strip().startswith("expression"))
    raw = expr.split("=", 1)[1].strip()[1:-1]  # inside the Alloy string
    return re.compile(raw.replace('\\\\', '\\').replace('\\"', '"'))


PATH = "/var/log/pods/ns_pod-0_uid/seaweedfs/0.log"


def test_drops_vanished_file_forms():
    p = pattern()
    assert p.search('msg="position timer: error getting tail position and/or size, stopping tailer" err="stat %s: no such file or directory"' % PATH)
    assert p.search('stopping tailer err=stat %s: no such file or directory' % PATH)
    assert p.search('stopping tailer error="stat %s: no such file or directory"' % PATH)
    assert p.search('stopping tailer error="file does not exist"')


def test_keeps_other_tailer_errors():
    p = pattern()
    assert not p.search('stopping tailer err=read %s: input/output error' % PATH)
    assert not p.search('stopping tailer error="permission denied"')
