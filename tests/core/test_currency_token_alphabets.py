"""Price tokens arrive in standard base64; both alphabets must decode alike."""

import base64
import warnings

from fli.core.currency import extract_currency_from_price_token

# A live row token (2026-11-24): field 1 is a session-id string, field 3.3 "USD".
TOKEN = (
    "CjRIM3VhTV9IRkFmSGtBQlZNZ3dCRy0tLS0tLW9rZWsyMS1uMkFBQUFBR3NGOGNZSkNRTGNB"
    "EgZETDEwODAaCgiIRRACGgNVU0Q4HXCIRQ=="
)


def _with_standard_only_characters() -> str:
    """Rewrite the session-id string so its base64 contains '+' and '/'."""
    raw = bytearray(base64.b64decode(TOKEN))
    for offset in range(2, 2 + 0x34):
        raw[offset] = ord("?") if offset % 2 else ord(">")
    token = base64.b64encode(bytes(raw)).decode()
    assert "+" in token or "/" in token
    return token


def test_standard_and_urlsafe_tokens_decode_the_same():
    standard = _with_standard_only_characters()
    urlsafe = standard.replace("+", "-").replace("/", "_")
    with warnings.catch_warnings():
        # Python 3.15 warns that '+' / '/' will be discarded by urlsafe decoding.
        warnings.simplefilter("error")
        assert extract_currency_from_price_token(standard) == "USD"
        assert extract_currency_from_price_token(urlsafe) == "USD"


def test_standard_characters_are_not_dropped(monkeypatch):
    """The decoded bytes must be exactly the token's bytes."""
    import fli.core.currency as currency_module

    seen = []
    monkeypatch.setattr(currency_module, "_extract_currency_from_message", seen.append)
    currency_module._decode_token.cache_clear()
    standard = _with_standard_only_characters()
    currency_module._decode_token(standard)
    assert seen == [base64.b64decode(standard)]
