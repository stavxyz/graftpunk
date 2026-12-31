"""Base protocols and data classes for session storage backends."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from graftpunk.exceptions import StorageError

if TYPE_CHECKING:
    from typing import Any


def check_slot_name(name: str) -> None:
    """Raise ``ValueError`` when deleting under the slot *name* is unsafe.

    Every backend calls it before deleting anything under a slot. Refused: an
    empty name, ``.``, ``..``, a name holding ``/`` or ``\\``, and one holding
    NUL or another control character, each of which could reach the sessions
    directory itself, a parent of it, or a bucket's root. Nothing else is: a
    name an older release saved and today's session-name rules refuse
    (``MyShop``) still names its own slot, and it must stay clearable.
    """
    if name in ("", ".", ".."):
        raise ValueError(f"Not a session slot: {name!r}")
    if "/" in name or "\\" in name:
        raise ValueError(f"A session slot name cannot hold a path separator: {name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError(f"A session slot name cannot hold a control character: {name!r}")


# The two files graftpunk writes in a slot. A file whose name starts with one of
# them (session.pickle, metadata.json.pre-test2) is graftpunk's or a copy of it.
SLOT_FILE_NAMES = ("session.pickle", "metadata.json")


def is_slot_file(file_name: str) -> bool:
    """Whether *file_name* (one path component) is a file graftpunk writes in a
    slot, or a leftover named after one (``metadata.json.pre-test2``). A folder,
    prefix or directory holding none is never an incomplete slot, so nothing a
    clear sweeps was written by anyone else (#382)."""
    return file_name.startswith(SLOT_FILE_NAMES)


def is_slot_name(name: str) -> bool:
    """Whether *name* passes :func:`check_slot_name`."""
    try:
        check_slot_name(name)
    except ValueError:
        return False
    return True


def log_in_again(name: str) -> str:
    """What to do about a stored session that cannot be loaded, for its error.

    The command is left out for a name an older release saved that it would not
    take as that session: one with a space or a leading dash, or one with a dot,
    which it reads as a domain.
    """
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_@-]*", name):
        return "Log in again."
    return f"Log in again, or remove it with 'gp session clear {name}'."


def parse_datetime_iso(value: str | None) -> datetime | None:
    """Parse ISO datetime string to datetime with UTC timezone.

    Handles both standard ISO format and Supabase format (with Z suffix).
    Returns None for empty/None values. Makes naive datetimes UTC-aware.

    Args:
        value: ISO datetime string, or None

    Returns:
        datetime with UTC timezone, or None if value is empty/None

    Examples:
        >>> parse_datetime_iso("2024-01-15T12:00:00+00:00")
        datetime.datetime(2024, 1, 15, 12, 0, tzinfo=datetime.timezone.utc)
        >>> parse_datetime_iso("2024-01-15T12:00:00Z")
        datetime.datetime(2024, 1, 15, 12, 0, tzinfo=datetime.timezone.utc)
        >>> parse_datetime_iso(None)
        None
    """
    if not value:
        return None
    try:
        # Handle Supabase Z suffix (ISO 8601 format)
        value = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(value)
        # Make naive datetimes UTC-aware
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class SessionMetadata:
    """Immutable metadata for cached sessions.

    This dataclass stores metadata about a session without the actual session data.
    Used for querying, TTL checks, and display without loading the full session.

    Note:
        Frozen dataclass prevents accidental modification.
        Use dataclasses.replace() to create modified copies.

    Attributes:
        name: Session identifier (e.g., "humaninterest")
        checksum: SHA-256 hash of the unencrypted session pickle data
        created_at: When the session was first cached
        modified_at: When the session was last updated
        expires_at: TTL expiration time (None = no expiration)
        domain: Primary domain the session was created for
        current_url: URL when session was cached
        cookie_count: Number of cookies in the session
        cookie_domains: List of domains cookies belong to
        status: Session status ("active", "logged_out")
        storage_backend: Backend that stored this session (e.g., "local", "s3")
        storage_location: Where the session is stored (path or URI)
        account_identifier: The unslugified login identifier recorded at login
            (what the user typed, not server-verified), or None for
            legacy/no-identity sessions.
        account_rule: The account-label rule that recorded *account_identifier*
            (:data:`graftpunk.session_identity.ACCOUNT_RULE`), or None for a
            slot written by graftpunk 1.24.0 or earlier.
        login_id: Made anew each time a whole session is saved (a login), and
            kept by write-backs, so a program still holding the session before
            it can tell that it was replaced. None for a slot last written by
            graftpunk 1.48.1 or earlier.
    """

    name: str
    checksum: str
    created_at: datetime
    modified_at: datetime
    expires_at: datetime | None
    domain: str | None
    current_url: str | None
    cookie_count: int
    cookie_domains: list[str]
    status: str = "active"
    storage_backend: str = ""
    storage_location: str = ""
    account_identifier: str | None = None
    account_rule: int | None = None
    login_id: str | None = None


def metadata_to_dict(metadata: SessionMetadata) -> dict[str, "Any"]:
    """Convert SessionMetadata to JSON-serializable dict.

    Args:
        metadata: Session metadata object

    Returns:
        Dictionary suitable for JSON serialization
    """
    return {
        "name": metadata.name,
        "checksum": metadata.checksum,
        "created_at": metadata.created_at.isoformat(),
        "modified_at": metadata.modified_at.isoformat(),
        "expires_at": metadata.expires_at.isoformat() if metadata.expires_at else None,
        "domain": metadata.domain,
        "current_url": metadata.current_url,
        "cookie_count": metadata.cookie_count,
        "cookie_domains": metadata.cookie_domains,
        "status": metadata.status,
        "storage_backend": metadata.storage_backend,
        "storage_location": metadata.storage_location,
        "account_identifier": metadata.account_identifier,
        "account_rule": metadata.account_rule,
        "login_id": metadata.login_id,
    }


def dict_to_metadata(data: dict[str, "Any"]) -> SessionMetadata:
    """Convert dict to SessionMetadata.

    Args:
        data: Dictionary from JSON deserialization

    Returns:
        SessionMetadata object
    """
    return SessionMetadata(
        name=data.get("name", ""),
        checksum=data.get("checksum", ""),
        created_at=parse_datetime_iso(data.get("created_at")) or datetime.now(UTC),
        modified_at=parse_datetime_iso(data.get("modified_at")) or datetime.now(UTC),
        expires_at=parse_datetime_iso(data.get("expires_at")),
        domain=data.get("domain"),
        current_url=data.get("current_url"),
        cookie_count=data.get("cookie_count", 0),
        cookie_domains=data.get("cookie_domains", []),
        status=data.get("status", "active"),
        storage_backend=data.get("storage_backend", ""),
        storage_location=data.get("storage_location", ""),
        account_identifier=data.get("account_identifier"),
        account_rule=data.get("account_rule"),
        login_id=data.get("login_id"),
    )


def stored_metadata(name: str, stored: bytes) -> SessionMetadata:
    """The metadata in *stored*, what a store holds for the session *name*.

    Without a usable ``modified_at`` it is broken: :func:`dict_to_metadata` puts the
    present time there, which would make each read look like a new save.

    Raises:
        StorageError: *stored* is not whole metadata.
    """
    try:
        data = json.loads(stored)
        if parse_datetime_iso(data["modified_at"]) is not None:
            return dict_to_metadata(data)
        problem = "it does not say when the session was saved"
    except Exception as exc:  # noqa: BLE001 (it may hold anything)
        problem = type(exc).__name__
    raise StorageError(f"The metadata stored for '{name}' is broken: {problem}")


class SlotChangedError(Exception):
    """A slot no longer holds what ``load_for_update`` read from it."""


class SessionStorageBackend(Protocol):
    """Protocol defining session storage backend interface.

    Implementations handle storage only - encryption is done by caller.
    This follows the existing StorageBackend pattern used for documents.

    All methods work with already-encrypted data, maintaining separation
    of concerns between encryption (encryption.py) and storage (this module).

    Session names match [a-z0-9][a-z0-9_-]* on each side of at most one '@'
    (never first/last); every backend's key scheme must round-trip that
    charset.
    """

    def save_session(
        self,
        name: str,
        encrypted_data: bytes,
        metadata: SessionMetadata,
    ) -> str:
        """Save encrypted session data and return storage location.

        Args:
            name: Session identifier (e.g., "humaninterest")
            encrypted_data: Already-encrypted session bytes (Fernet)
            metadata: Session metadata for querying and TTL

        Returns:
            Storage location identifier (path or URI)

        Raises:
            OSError: If save fails (local filesystem)
            StorageError: If save fails after retries (remote storage)
        """
        ...

    def load_session(
        self,
        name: str,
    ) -> tuple[bytes, SessionMetadata]:
        """Load encrypted session data and metadata.

        Args:
            name: Session identifier

        Returns:
            Tuple of (encrypted_data, metadata)

        Raises:
            SessionNotFoundError: If session doesn't exist
            SessionExpiredError: If session TTL exceeded
        """
        ...

    def load_for_update(self, name: str) -> tuple[bytes, SessionMetadata, "Any"]:
        """:meth:`load_session`, with a version to give :meth:`save_if_unchanged`.

        The version means something only to the backend that returned it.
        """
        ...

    def save_if_unchanged(
        self,
        name: str,
        encrypted_data: bytes,
        metadata: SessionMetadata,
        version: "Any",
    ) -> str:
        """:meth:`save_session`, only while the slot is still at *version*.

        A backend that cannot check (Supabase) saves regardless.

        Raises:
            SlotChangedError: The slot was saved or cleared since
                :meth:`load_for_update`; nothing of this save remains in it.
        """
        ...

    def list_sessions(self) -> list[str]:
        """List all session names.

        A slot is a session only while its metadata exists; other objects
        stored under the slot's name never make it one.

        Returns:
            Sorted list of session names
        """
        ...

    def incomplete_sessions(self) -> list[str]:
        """Slots holding objects but no complete session, sorted.

        :meth:`list_sessions` leaves them out; clearing every session removes
        them. Only a container holding a file graftpunk writes, or a
        leftover named after one (:func:`is_slot_file`), is one: any other
        folder, prefix or directory is never listed here, so a sweep never
        deletes it. Neither is a name :func:`check_slot_name` refuses.
        """
        ...

    def remove_session(self, name: str) -> list[str]:
        """Delete everything stored under the slot *name*.

        Returns:
            The keys or paths deleted; empty when there was nothing

        Raises:
            ValueError: *name* is not a session name (:func:`check_slot_name`),
                raised before the backend is called
        """
        ...

    def delete_session(self, name: str) -> bool:
        """Delete everything stored under the slot *name*.

        Args:
            name: Session identifier

        Returns:
            True if deleted, False if not found
        """
        ...

    def get_session_metadata(self, name: str) -> SessionMetadata | None:
        """Get session metadata without loading the full session.

        This is a lightweight way to check session status, timestamps, etc.
        without loading the encrypted session data.

        Args:
            name: Session identifier

        Returns:
            SessionMetadata if session exists, None otherwise
        """
        ...

    def read_session_metadata(self, name: str) -> SessionMetadata | None:
        """:meth:`get_session_metadata`, but None only means that there is no session.

        For a caller that must not take a store it could not read for an empty one.

        Raises:
            StorageError: The metadata could not be read, or is broken
                (:func:`stored_metadata`).
        """
        ...

    def update_session_metadata(
        self,
        name: str,
        status: str | None = None,
    ) -> bool:
        """Update session metadata fields, without reading or rewriting the session.

        Args:
            name: Session identifier
            status: New status value (e.g., "logged_out")

        Returns:
            True if updated, False if session not found

        Raises:
            ValueError: If status is not a valid value
        """
        ...

    @property
    def storage_backend(self) -> str:
        """Backend type identifier (e.g., "local", "s3", "r2", "supabase")."""
        ...

    @property
    def storage_location(self) -> str:
        """Display-friendly storage location (e.g., "s3://bucket", "~/.config/...")."""
        ...
