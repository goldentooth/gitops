"""The registry logs "you asked for something I don't have" as an error; drop those probes and no others.

Run: uv run --with pytest pytest infrastructure/alloy
"""

import json
import re
from pathlib import Path

RELEASE = (Path(__file__).parent / "release.yaml").read_text()
REASON = 'drop_counter_reason = "registry_not_found"'


def dropped(line):
    assert REASON in RELEASE
    stage = RELEASE.split(REASON)[0]
    # The River string uses the same escapes as JSON.
    literal = re.findall(r'expression\s*=\s*(".*")', stage)[-1]
    return re.search(json.loads(literal), line) is not None


def line(code, status, method="HEAD"):
    return (
        'time="2026-12-21T22:54:00Z" level=error msg="response completed with error" '
        f'err.code="{code}" err.message="{code} to registry" http.request.method={method} '
        f"http.response.status={status} service=registry"
    )


def test_drops_not_found_probes():
    assert dropped(line("blob unknown", 404))
    assert dropped(line("manifest unknown", 404))


def test_keeps_missing_data():
    assert not dropped(line("blob unknown", 404, "GET"))
    assert not dropped(line("manifest unknown", 404, "GET"))


def test_keeps_other_errors():
    assert not dropped(line("unknown", 500))
    assert not dropped(line("unauthorized", 401))
    assert not dropped(line("blob upload unknown", 404))
    assert not dropped(line("digest invalid", 400))
    assert not dropped('level=error msg="response completed with error" http.response.status=503')
