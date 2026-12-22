"""Every matchbox profile has a boot object (see matchbox-profiles.yaml).

Run: uv run --with pytest pytest infrastructure/netboot
"""

import json
import re
from pathlib import Path

PROFILES = Path(__file__).parent / "matchbox-profiles.yaml"


def test_every_profile_has_a_boot_object():
    text = PROFILES.read_text()
    keys = re.findall(r"^  \S+\.json:", text, re.MULTILINE)
    bodies = re.findall(r"^  \S+\.json: \|\n    (\{.+\})$", text, re.MULTILINE)
    assert keys and len(bodies) == len(keys), "a profile isn't one line of JSON"
    profiles = [json.loads(body) for body in bodies]
    assert [p["id"] for p in profiles if not isinstance(p.get("boot"), dict)] == []
