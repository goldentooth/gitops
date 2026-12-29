"""The mcp ImageUpdateAutomation stays suspended while the registry takes unauthenticated pushes."""

import re
from pathlib import Path

AUTOMATION = (Path(__file__).parent / "image-update-automation.yaml").read_text()


def test_automation_is_suspended():
    assert re.search(r"^  suspend: true$", AUTOMATION, re.M)


def test_comment_says_how_to_resume():
    assert "To resume" in AUTOMATION
