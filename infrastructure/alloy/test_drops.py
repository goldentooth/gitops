"""Loki logs a client dropping its query as an error; drop those lines and no others."""

import json
import re
from pathlib import Path

RELEASE = (Path(__file__).parent / "release.yaml").read_text()
CANCELED = 'err="rpc error: code = Canceled desc = context canceled"'


def dropped(line):
    stage = RELEASE.split('drop_counter_reason = "loki_query_cancelled"')[0]
    # The River string uses the same escapes as JSON.
    literal = re.findall(r'expression\s*=\s*(".*")', stage)[-1]
    return re.search(json.loads(literal), line) is not None


def line(msg, err):
    return f'level=error ts=2026-12-19T00:00:00Z caller=x.go:1 msg="{msg}" {err} addr=10.0.0.1:9095'


def test_drops_cancelled_queries():
    assert dropped(line("error notifying scheduler about finished query", "err=EOF"))
    assert dropped(line("error notifying scheduler about finished query", CANCELED))
    assert dropped(line("error notifying frontend about finished query", CANCELED))
    assert dropped(line("error processing requests from scheduler", CANCELED))
    assert dropped(line("error health checking", CANCELED))


def test_keeps_real_failures():
    refused = 'err="rpc error: code = Unavailable desc = connection refused"'
    assert not dropped(line("error notifying frontend about finished query", refused))
    assert not dropped(line("error processing requests from scheduler", refused))
    assert not dropped(line("error health checking", "err=EOF"))
    assert not dropped(line("error notifying scheduler about finished query", 'err="unexpected EOF"'))
    assert not dropped(line("error flushing chunks", CANCELED))
