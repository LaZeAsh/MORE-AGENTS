import hmac
from hashlib import sha256

from more_agents.github_app import mention_command, verify_webhook_signature


def test_verify_webhook_signature_accepts_real_hmac():
    body = b'{"action":"created"}'
    secret = "webhook-secret"
    signature = "sha256=" + hmac.new(secret.encode(), body, sha256).hexdigest()

    assert verify_webhook_signature(secret, body, signature)


def test_verify_webhook_signature_rejects_mismatch():
    assert not verify_webhook_signature("secret", b"{}", "sha256=bad")


def test_mention_command_requires_prefix_and_allowed_command():
    assert mention_command("@more-agents resolve this", "@more-agents", ["resolve"]) == "resolve"
    assert mention_command("please @more-agents resolve", "@more-agents", ["resolve"]) is None
    assert mention_command("@more-agents noop", "@more-agents", ["resolve"]) is None
