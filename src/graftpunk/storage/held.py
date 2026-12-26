"""Session saves held back until the login that made them says that it worked."""

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from graftpunk.logging import get_logger
from graftpunk.storage.base import UNCHANGED, SessionMetadata

if TYPE_CHECKING:
    from graftpunk.storage.base import SessionStorageBackend

LOG = get_logger(__name__)


@dataclass
class HeldSaves:
    """The saves of one login that are not in the store yet, by slot name."""

    slots: dict[str, tuple[bytes, SessionMetadata]] = field(default_factory=dict)
    holding: bool = False

    def write(self, backend: "SessionStorageBackend") -> None:
        """Write every held save to *backend*. One that fails stays held, and raises."""
        for name in list(self.slots):
            try:
                location = backend.save_session(name, *self.slots[name])
            except Exception as exc:
                LOG.error("failed_to_cache_session", name=name, error=str(exc))
                raise
            del self.slots[name]
            LOG.info("wrote_session_to_backend", name=name, location=location)

    def drop(self) -> None:
        """Forget what is held."""
        for name in self.slots:
            LOG.info("failed_login_session_not_saved", name=name)
        self.slots.clear()


class HeldSavesBackend:
    """A session store as a login sees it: *backend*, with *saves* in front.

    A held slot reads as if it had been written, so a login can load and check the
    session it just saved while the stored one stays as it was. A write to a held slot
    is held too: the cookies an API call rotates during that check belong to the
    session that may still be refused. Every other write goes to *backend* at once.
    """

    def __init__(self, backend: "SessionStorageBackend", saves: HeldSaves) -> None:
        self._backend = backend
        self._saves = saves

    def save_session(self, name: str, encrypted_data: bytes, metadata: SessionMetadata) -> str:
        """Save the session, or hold it and return an empty string."""
        if not self._saves.holding and name not in self._saves.slots:
            return self._backend.save_session(name, encrypted_data, metadata)
        metadata = replace(
            metadata,
            storage_backend=self._backend.storage_backend,
            storage_location=self._backend.storage_location,
        )
        self._saves.slots[name] = (encrypted_data, metadata)
        return ""

    def load_session(self, name: str) -> tuple[bytes, SessionMetadata]:
        held = self._saves.slots.get(name)
        return held if held is not None else self._backend.load_session(name)

    def list_sessions(self) -> list[str]:
        return sorted({*self._backend.list_sessions(), *self._saves.slots})

    def incomplete_sessions(self) -> list[str]:
        return [n for n in self._backend.incomplete_sessions() if n not in self._saves.slots]

    def remove_session(self, name: str) -> list[str]:
        self._saves.slots.pop(name, None)
        return self._backend.remove_session(name)

    def delete_session(self, name: str) -> bool:
        was_held = self._saves.slots.pop(name, None) is not None
        return self._backend.delete_session(name) or was_held

    def get_session_metadata(self, name: str) -> SessionMetadata | None:
        held = self._saves.slots.get(name)
        return held[1] if held is not None else self._backend.get_session_metadata(name)

    def update_session_metadata(
        self,
        name: str,
        status: str | None = None,
        *,
        account_identifier: Any = UNCHANGED,
        account_rule: Any = UNCHANGED,
    ) -> bool:
        held = self._saves.slots.get(name)
        if held is None:
            return self._backend.update_session_metadata(
                name,
                status,
                account_identifier=account_identifier,
                account_rule=account_rule,
            )
        if status not in (None, "active", "logged_out"):
            raise ValueError(f"Invalid status '{status}'. Must be 'active' or 'logged_out'")
        changes = {
            "status": UNCHANGED if status is None else status,
            "account_identifier": account_identifier,
            "account_rule": account_rule,
        }
        given: dict[str, Any] = {k: v for k, v in changes.items() if v is not UNCHANGED}
        self._saves.slots[name] = (held[0], replace(held[1], **given))
        return True

    @property
    def storage_backend(self) -> str:
        return self._backend.storage_backend

    @property
    def storage_location(self) -> str:
        return self._backend.storage_location
