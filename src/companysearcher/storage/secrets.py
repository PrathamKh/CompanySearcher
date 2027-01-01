import keyring
from keyring.errors import KeyringError

from companysearcher.errors import ConfigError

KEYS = ("adzuna_id", "adzuna_key", "smtp_password")


def _check(name: str) -> None:
    if name not in KEYS:
        raise ConfigError(f"Choose one of {', '.join(KEYS)}")


def set_secret(name: str, value: str) -> None:
    _check(name)
    if not value:
        raise ConfigError("A value is required")
    try:
        keyring.set_password("CompanySearcher", name, value)
    except KeyringError as exc:
        raise ConfigError("Cannot save to the OS keyring. Unlock your keyring.") from exc


def get_secret(name: str) -> str:
    _check(name)
    try:
        value = keyring.get_password("CompanySearcher", name)
    except KeyringError as exc:
        raise ConfigError("Cannot access the OS keyring. Unlock your keyring.") from exc
    if not value:
        raise ConfigError(f"Missing {name}", f"companysearcher secret {name}")
    return value
