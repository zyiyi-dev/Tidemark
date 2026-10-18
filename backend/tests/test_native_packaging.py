from pathlib import Path

SOURCES = Path(__file__).resolve().parents[2] / "macos/Sources/TidemarkApp"


def test_native_client_has_no_webview_and_keeps_credentials_out_of_the_keychain() -> None:
    swift = "\n".join(path.read_text(encoding="utf-8") for path in SOURCES.glob("*.swift"))
    credential_store = (SOURCES / "CredentialStore.swift").read_text(encoding="utf-8")

    assert "WKWebView" not in swift
    # Credentials live in a 0600 file: this App is ad-hoc signed, so its code
    # identity changes on every rebuild and a Keychain item would prompt each time.
    # Security itself is allowed: the updater checks code signatures with it.
    assert not any(api in swift for api in ("SecItem", "SecKeychain", "kSecClass"))
    assert "credentials.json" in credential_store and "0o600" in credential_store
    assert '@AppStorage("api' not in swift
