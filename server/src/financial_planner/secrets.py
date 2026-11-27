"""Cross-platform OS Keyring secret management (zero plaintext secrets on disk)."""

from __future__ import annotations

from typing import Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

SERVICE_NAME = "antigravity-financial-planner"


class SecretStore(Protocol):
    """Protocol for secret storage backends."""

    def set_secret(self, connector_id: str, field: str, value: str) -> None: ...
    def get_secret(self, connector_id: str, field: str) -> str | None: ...
    def delete_secret(self, connector_id: str, field: str) -> None: ...
    def has_secret(self, connector_id: str, field: str) -> bool: ...


def _secret_key(connector_id: str, field: str) -> str:
    return f"{connector_id.strip()}:{field.strip()}"


class KeyringSecretStore:
    """Stores credentials in Windows Credential Manager / macOS Keychain / Linux Secret Service."""

    def __init__(self, service_name: str = SERVICE_NAME) -> None:
        self.service_name = service_name

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        keyring.set_password(self.service_name, _secret_key(connector_id, field), value)

    def get_secret(self, connector_id: str, field: str) -> str | None:
        try:
            return keyring.get_password(self.service_name, _secret_key(connector_id, field))
        except KeyringError:
            return None

    def delete_secret(self, connector_id: str, field: str) -> None:
        try:
            keyring.delete_password(self.service_name, _secret_key(connector_id, field))
        except (PasswordDeleteError, KeyringError):
            pass

    def has_secret(self, connector_id: str, field: str) -> bool:
        val = self.get_secret(connector_id, field)
        return bool(val)


class MemorySecretStore:
    """Ephemeral in-memory store for automated tests (never persisted)."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def set_secret(self, connector_id: str, field: str, value: str) -> None:
        if not value:
            raise ValueError("Secret value cannot be empty")
        self._data[_secret_key(connector_id, field)] = value

    def get_secret(self, connector_id: str, field: str) -> str | None:
        return self._data.get(_secret_key(connector_id, field))

    def delete_secret(self, connector_id: str, field: str) -> None:
        self._data.pop(_secret_key(connector_id, field), None)

    def has_secret(self, connector_id: str, field: str) -> bool:
        return bool(self._data.get(_secret_key(connector_id, field)))
