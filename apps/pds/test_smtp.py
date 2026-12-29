"""The PDS sends mail as pds@goldentooth.net through Fastmail; the URL (and its password) stays in the Secret."""

import re
from pathlib import Path

HERE = Path(__file__).parent
DEPLOYMENT = (HERE / "deployment.yaml").read_text()
SECRET = (HERE / "smtp-secret.yaml").read_text()


def test_sender_is_the_pds_address():
    assert re.search(r'name: PDS_EMAIL_FROM_ADDRESS\n\s+value: "pds@goldentooth.net"', DEPLOYMENT)


def test_smtp_url_comes_from_the_secret_not_the_deployment():
    assert re.search(r"name: PDS_EMAIL_SMTP_URL\n\s+valueFrom:\n\s+secretKeyRef:\n\s+name: pds-smtp\n\s+key: PDS_EMAIL_SMTP_URL", DEPLOYMENT)
    assert "smtps://" not in DEPLOYMENT


def test_secret_is_sops_encrypted_and_listed():
    assert "ENC[AES256_GCM" in SECRET and "\nsops:" in SECRET
    assert "smtp-secret.yaml" in (HERE / "kustomization.yaml").read_text()
