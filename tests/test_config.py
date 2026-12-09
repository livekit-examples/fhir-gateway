"""GATEWAY_SECRET: one value that derives FERNET_KEYS, STORE_HMAC_SECRET, and GRANT_SECRET."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from fhir_gateway.config import Settings
from tests.support import env

MASTER = "demo-secret-demo-secret-demo-secret-0123"
DERIVED = ("FERNET_KEYS", "STORE_HMAC_SECRET", "GRANT_SECRET")
_EHRS = 'default = "a"\n[a]\nname = "A"\nfhir_base_url = "https://a.example/fhir"\nclient_id = "c"'


def _load(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> Settings:
    """Settings from env() plus overrides; an override of "" unsets that variable."""
    for name in ("GATEWAY_SECRET", "EHRS_FILE", "REDIS_URL", "VERCEL"):
        monkeypatch.delenv(name, raising=False)
    values = env(EHRS_TOML=_EHRS, **overrides)
    for name, value in values.items():
        if value:
            monkeypatch.setenv(name, value)
        else:
            monkeypatch.delenv(name, raising=False)
    return Settings.from_env()


def _derived(monkeypatch: pytest.MonkeyPatch, master: str = MASTER) -> Settings:
    return _load(monkeypatch, GATEWAY_SECRET=master, **dict.fromkeys(DERIVED, ""))


def test_gateway_secret_derives_three_distinct_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    built = _derived(monkeypatch)
    values = {built.fernet_keys[0], built.store_hmac_secret, built.grant_secret}
    assert len(built.fernet_keys) == 1
    assert len(values) == 3
    assert MASTER not in values


def test_derived_fernet_key_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _derived(monkeypatch).fernet_keys[0]
    assert Fernet(key).decrypt(Fernet(key).encrypt(b"token")) == b"token"


def test_derivation_is_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _derived(monkeypatch), _derived(monkeypatch)
    other = _derived(monkeypatch, "another-secret-another-secret-0123456")
    assert first.fernet_keys == second.fernet_keys
    assert first.store_hmac_secret == second.store_hmac_secret
    assert first.grant_secret == second.grant_secret
    assert other.grant_secret != first.grant_secret


def test_derivation_known_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pinned: changing a label or the encoding signs every GATEWAY_SECRET deployment out.
    built = _derived(monkeypatch)
    assert built.fernet_keys == ("rVKjMG2NQuVO7xGaZlzcs2tdGy2Qifjl5c5AOaflek4=",)
    assert built.store_hmac_secret == "dX-uKPI3IK62o1hOYYGc8kXFXr-QOeahgnU3iOhIcMM="
    assert built.grant_secret == "chFBx_78QetW5waIzF37Z_LRzrm0sq0QHdI3wL08g_w="


def test_explicit_variables_win_per_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    derived = _derived(monkeypatch)
    explicit_key = Fernet.generate_key().decode()
    mixed = _load(
        monkeypatch,
        GATEWAY_SECRET=MASTER,
        FERNET_KEYS=explicit_key,
        STORE_HMAC_SECRET="",
        GRANT_SECRET="x" * 32,
    )
    assert mixed.fernet_keys == (explicit_key,)
    assert mixed.grant_secret == "x" * 32
    assert mixed.store_hmac_secret == derived.store_hmac_secret


@pytest.mark.parametrize("name", DERIVED)
def test_missing_secret_without_gateway_secret_fails_as_before(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with pytest.raises(ValueError, match=f"^{name} is required$"):
        _load(monkeypatch, **{name: ""})


def test_short_gateway_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="GATEWAY_SECRET must be at least 32 characters"):
        _load(monkeypatch, GATEWAY_SECRET="x" * 31)


def test_service_api_key_is_still_required(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="^SERVICE_API_KEY is required$"):
        _load(monkeypatch, GATEWAY_SECRET=MASTER, SERVICE_API_KEY="")
