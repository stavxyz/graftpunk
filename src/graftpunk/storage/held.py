"""Session saves held back until the login that made them says that it worked."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from graftpunk.exceptions import SessionExpiredError, SessionNotFoundError
from graftpunk.logging import get_logger
from graftpunk.storage.base import UNCHANGED, SessionMetadata, SlotChangedError

if TYPE_CHECKING:
    from graftpunk.storage.base import SessionStorageBackend

LOG = get_logger(__name__)


@dataclass
class HeldSaves:
    """What one login did to its slots that is not in the store yet, by slot name:
    the session it saved, or None for a slot it saved and then cleared."""

    slots: dict[str, tuple[bytes, SessionMetadata] | None] = field(default_factory=dict)

    def write(self, backend: "SessionStorageBackend") -> None:
        """Bring *backend* up to date with every held slot, then raise the first error."""
        errors: list[Exception] = []
        for name, held in list(self.slots.items()):
            try:
                if held is None:
                    backend.delete_session(name)
                else:
                    location = backend.save_session(name, *held)
                    LOG.info("wrote_session_to_backend", name=name, location=location)
            except Exception as exc:  # noqa: BLE001 (raised below, after the other slots)
                event = "failed_to_delete_session" if held is None else "failed_to_cache_session"
                LOG.error(event, name=name, error=str(exc))
                errors.append(exc)
            else:
                del self.slots[name]
        if errors:
            raise errors[0]

    def drop(self) -> None:
        """Forget what is held."""
        for name in self.slots:
            LOG.info("held_session_not_saved", name=name)
        self.slots.clear()


class HeldSavesBackend:
    """A session store as a login sees it: *backend*, with *saves* in front.

    A held slot reads as if it had been written, so a login can load and check the
    session it just saved while the stored one stays as it was. What is done to a held
    slot is held too: the cookies an API call rotates during that check belong to the
    session that may still be refused, and clearing the refused one must not clear the
    stored one. With *holding*, a save to any slot is held. Everything else goes to
    *backend* at once.
    """

    def __init__(
        self, backend: "SessionStorageBackend", saves: HeldSaves, *, holding: bool
    ) -> None:
        self._backend = backend
        self._saves = saves
        self._holding = holding

    def save_session(self, name: str, encrypted_data: bytes, metadata: SessionMetadata) -> str:
        """Save the session, or hold it and return an empty string."""
        if not self._holding and name not in self._saves.slots:
            return self._backend.save_session(name, encrypted_data, metadata)
        metadata = replace(
            metadata,
            storage_backend=self._backend.storage_backend,
            storage_location=self._backend.storage_location,
        )
        self._saves.slots[name] = (encrypted_data, metadata)
        return ""

    def load_session(self, name: str) -> tuple[bytes, SessionMetadata]:
        if name not in self._saves.slots:
            return self._backend.load_session(name)
        held = self._saves.slots[name]
        if held is None:
            raise SessionNotFoundError(f"Session '{name}' not found")
        expires_at = held[1].expires_at
        if expires_at is not None and datetime.now(UTC) > expires_at:
            raise SessionExpiredError(f"Session '{name}' has expired (TTL).")
        return held

    def load_for_update(self, name: str) -> tuple[bytes, SessionMetadata, Any]:
        if name not in self._saves.slots:
            return self._backend.load_for_update(name)
        return *self.load_session(name), self._saves.slots[name]

    def save_if_unchanged(
        self, name: str, encrypted_data: bytes, metadata: SessionMetadata, version: Any
    ) -> str:
        if name not in self._saves.slots and not self._holding:
            return self._backend.save_if_unchanged(name, encrypted_data, metadata, version)
        if name in self._saves.slots and self._saves.slots[name] is not version:
            raise SlotChangedError(name)
        return self.save_session(name, encrypted_data, metadata)

    def list_sessions(self) -> list[str]:
        names = {*self._backend.list_sessions(), *self._saves.slots}
        return sorted(n for n in names if self._saves.slots.get(n, ()) is not None)

    def incomplete_sessions(self) -> list[str]:
        return [n for n in self._backend.incomplete_sessions() if n not in self._saves.slots]

    def remove_session(self, name: str) -> list[str]:
        if name not in self._saves.slots:
            return self._backend.remove_session(name)
        return [name] if self.delete_session(name) else []

    def delete_session(self, name: str) -> bool:
        if name not in self._saves.slots:
            return self._backend.delete_session(name)
        was_there = self._saves.slots[name] is not None
        self._saves.slots[name] = None
        return was_there

    def get_session_metadata(self, name: str) -> SessionMetadata | None:
        if name not in self._saves.slots:
            return self._backend.get_session_metadata(name)
        held = self._saves.slots[name]
        return None if held is None else held[1]

    def read_session_metadata(self, name: str) -> SessionMetadata | None:
        if name not in self._saves.slots:
            return self._backend.read_session_metadata(name)
        return self.get_session_metadata(name)

    def update_session_metadata(
        self,
        name: str,
        status: str | None = None,
        *,
        account_identifier: Any = UNCHANGED,
        account_rule: Any = UNCHANGED,
    ) -> bool:
        if name not in self._saves.slots:
            return self._backend.update_session_metadata(
                name,
                status,
                account_identifier=account_identifier,
                account_rule=account_rule,
            )
        held = self._saves.slots[name]
        if held is None:
            return False
        if status not in (None, "active", "logged_out"):
            raise ValueError(f"Invalid status '{status}'. Must be 'active' or 'logged_out'")
        changes = {
            "status": UNCHANGED if status is None else status,
            "account_identifier": account_identifier,
            "account_rule": account_rule,
        }
        given: dict[str, Any] = {k: v for k, v in changes.items() if v is not UNCHANGED}
        metadata = replace(held[1], modified_at=datetime.now(UTC), **given)
        self._saves.slots[name] = (held[0], metadata)
        return True

    @property
    def storage_backend(self) -> str:
        return self._backend.storage_backend

    @property
    def storage_location(self) -> str:
        return self._backend.storage_location
