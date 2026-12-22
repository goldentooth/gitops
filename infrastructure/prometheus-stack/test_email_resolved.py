"""Email is for failures: a RESOLVED notice is a success notice and must not be mailed."""

import re
from pathlib import Path

OPERATOR = (Path(__file__).parent / "operator.yaml").read_text()


def receiver(name):
    """The text of one Alertmanager receiver, up to the next one."""
    return re.split(r"- name: '[^']+'", OPERATOR.split(f"- name: '{name}'")[1])[0]


def test_email_critical_does_not_send_resolved():
    email = receiver("email-critical")
    assert "sns_configs:" in email
    assert re.findall(r"send_resolved: (\w+)", email) == ["false"]
