from app.redaction import redact, register_runtime_secrets


def test_redaction_removes_keys_home_paths_and_newlines(monkeypatch, tmp_path) -> None:
    vault = tmp_path / "private-vault"
    monkeypatch.setenv("TIDEMARK_VAULT_PATH", str(vault))
    result = redact(f"failed at {vault}/note.md\nsk-secret-abcdefghijk")
    assert "private-vault" not in result
    assert "sk-secret" not in result
    assert "\n" not in result


def test_redaction_handles_case_zwsp_and_registered_non_sk_secrets() -> None:
    register_runtime_secrets("custom-redact-token-value")
    zwsp = "sk-\u200bsecret-abcdefghijk"
    text = redact(f"SK-SECRET-ABCDEFGHIJK {zwsp} custom-redact-token-value")
    assert "sk-secret-abcdefghijk" not in text.casefold()
    assert "custom-redact-token-value" not in text
    assert "\u200b" not in text


def test_redaction_covers_split_quoted_and_bearer_secrets() -> None:
    secret = "registered-split-secret-value"
    register_runtime_secrets(secret)
    split = redact("prefix registered-split-\nsecret-value suffix")
    assert secret not in split
    assert "registered-split" not in split
    quoted = redact("https://example.invalid/?k=registered-split-secret-value")
    assert secret not in quoted
    bearer = redact("Authorization: Bearer abcdefghijklmnop")
    assert "abcdefghijklmnop" not in bearer
    assert "Bearer ***" in bearer or "bearer ***" in bearer.lower()
