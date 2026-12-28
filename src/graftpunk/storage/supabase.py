"""Supabase session storage backend for Lambda/stateless environments.

Uses Supabase Storage bucket for both session data and metadata.
Follows the same file-pair pattern as local and S3 backends:
- {session_name}/session.pickle - Encrypted session data
- {session_name}/metadata.json - Session metadata (JSON)

A slot folder is a session only while its metadata.json exists; deleting a
session removes every file in the folder.

This is a BREAKING CHANGE from the previous implementation that used
Supabase database table for metadata. Users with existing sessions
will need to re-login.
"""

import json
import random
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from graftpunk._distribution import install_command
from graftpunk.exceptions import (
    SessionExpiredError,
    SessionNotFoundError,
    SessionNotFullyClearedError,
    StorageError,
)
from graftpunk.logging import get_logger
from graftpunk.storage.base import (
    UNCHANGED,
    SessionMetadata,
    check_slot_name,
    dict_to_metadata,
    is_slot_file,
    is_slot_name,
    metadata_to_dict,
    stored_metadata,
)

LOG = get_logger(__name__)

# Storage configuration
CACHE_CONTROL_SECONDS = 3600  # 1 hour
# Entries per list call, and paths per remove call.
_LIST_PAGE = 100


class SupabaseSessionStorage:
    """Supabase session storage for Lambda/stateless environments.

    Storage architecture (file-pair pattern):
    - {session_name}/session.pickle - Encrypted session bytes
    - {session_name}/metadata.json - Session metadata (JSON)

    This matches the local and S3 storage patterns, storing both
    session data and metadata in the same Supabase Storage bucket.
    """

    def __init__(
        self,
        url: str,
        service_key: str,
        bucket_name: str = "sessions",
        max_retries: int = 5,
        base_delay: float = 1.0,
    ) -> None:
        """Initialize Supabase session storage.

        Args:
            url: Supabase project URL
            service_key: Supabase service role key
            bucket_name: Storage bucket name for sessions
            max_retries: Maximum retry attempts
            base_delay: Base delay in seconds for exponential backoff
        """
        try:
            from supabase import Client, create_client
        except ImportError as exc:
            raise StorageError(
                "supabase package is required for Supabase storage. "
                f"Install with: {install_command('supabase')}"
            ) from exc

        # Normalize URL (ensure trailing slash for Supabase client)
        normalized_url = url.rstrip("/") + "/"

        self.client: Client = create_client(normalized_url, service_key)
        self.bucket_name = bucket_name
        self.max_retries = max_retries
        self.base_delay = base_delay

        LOG.info(
            "supabase_session_storage_initialized",
            url=normalized_url,
            bucket=bucket_name,
        )

    @property
    def storage_backend(self) -> str:
        """Backend type identifier.

        Returns:
            Always "supabase"
        """
        return "supabase"

    @property
    def storage_location(self) -> str:
        """Display-friendly storage location URI.

        Returns:
            URI in the form "supabase://{bucket_name}"
        """
        return f"supabase://{self.bucket_name}"

    def _session_path(self, name: str) -> str:
        """Generate storage path for session pickle data.

        Args:
            name: Session identifier

        Returns:
            Storage path
        """
        return f"{name}/session.pickle"

    def _metadata_path(self, name: str) -> str:
        """Generate storage path for session metadata.

        Args:
            name: Session identifier

        Returns:
            Storage path
        """
        return f"{name}/metadata.json"

    def save_session(
        self,
        name: str,
        encrypted_data: bytes,
        metadata: SessionMetadata,
    ) -> str:
        """Save encrypted session to Supabase.

        Args:
            name: Session identifier
            encrypted_data: Already-encrypted session bytes
            metadata: Session metadata

        Returns:
            Storage location (bucket/path)

        Raises:
            StorageError: If save fails after retries
        """
        from httpx import HTTPStatusError

        last_exception = None

        for attempt in range(self.max_retries):
            try:
                return self._do_save(name, encrypted_data, metadata)
            except (HTTPStatusError, ConnectionError, TimeoutError, OSError) as e:
                last_exception = e
                if not self._is_retryable_error(e):
                    raise StorageError(f"Session save failed: {e}") from e

                delay = min(
                    self.base_delay * (2**attempt),
                    30.0,  # max delay
                )
                delay = delay * (0.5 + random.random() * 0.5)  # noqa: S311

                if attempt < self.max_retries - 1:
                    LOG.warning(
                        "session_save_retry",
                        attempt=attempt + 1,
                        max_attempts=self.max_retries,
                        delay=delay,
                        error=str(e),
                    )
                    time.sleep(delay)

        raise StorageError(
            f"Session save failed after {self.max_retries} attempts"
        ) from last_exception

    def _is_retryable_error(self, error: Exception) -> bool:
        """Check if an error is retryable (5xx, 429, connection/timeout errors)."""
        from httpx import HTTPStatusError

        if isinstance(error, HTTPStatusError):
            return error.response.status_code >= 500 or error.response.status_code == 429
        return isinstance(error, (ConnectionError, TimeoutError))

    def _do_save(
        self,
        name: str,
        encrypted_data: bytes,
        metadata: SessionMetadata,
    ) -> str:
        """Actual save logic without retry.

        Args:
            name: Session identifier
            encrypted_data: Already-encrypted session bytes
            metadata: Session metadata

        Returns:
            Storage location (bucket/path)
        """
        from storage3.exceptions import StorageApiError
        from storage3.types import FileOptions

        LOG.info("session_save_started", name=name, backend="supabase")

        # Ensure bucket exists
        self._ensure_bucket_exists()

        storage = self.client.storage.from_(self.bucket_name)

        # Build storage paths
        session_path = self._session_path(name)
        metadata_path = self._metadata_path(name)

        # Upload session pickle with upsert fallback
        session_options: FileOptions = {
            "cache-control": str(CACHE_CONTROL_SECONDS),
            "content-type": "application/octet-stream",
        }

        try:
            storage.upload(file=encrypted_data, path=session_path, file_options=session_options)
        except StorageApiError as e:
            if e.status == 409 or e.status == "409":
                # File exists, use update to replace it
                storage.update(file=encrypted_data, path=session_path, file_options=session_options)
            else:
                raise

        # Stamp storage identity onto metadata before serialization
        metadata = replace(
            metadata,
            storage_backend=self.storage_backend,
            storage_location=self.storage_location,
        )

        # Upload metadata JSON
        metadata_json = json.dumps(metadata_to_dict(metadata), indent=2)
        metadata_options: FileOptions = {
            "cache-control": str(CACHE_CONTROL_SECONDS),
            "content-type": "application/json",
        }

        try:
            storage.upload(
                file=metadata_json.encode("utf-8"),
                path=metadata_path,
                file_options=metadata_options,
            )
        except StorageApiError as e:
            if e.status == 409 or e.status == "409":
                storage.update(
                    file=metadata_json.encode("utf-8"),
                    path=metadata_path,
                    file_options=metadata_options,
                )
            else:
                raise

        location = f"{self.bucket_name}/{session_path}"
        LOG.info("session_save_completed", name=name, location=location, backend="supabase")
        return location

    def load_session(
        self,
        name: str,
    ) -> tuple[bytes, SessionMetadata]:
        """Load encrypted session from Supabase.

        Args:
            name: Session identifier

        Returns:
            Tuple of (encrypted_data, metadata)

        Raises:
            SessionNotFoundError: If session doesn't exist
            SessionExpiredError: If session TTL exceeded
        """
        from httpx import HTTPStatusError
        from storage3.exceptions import StorageApiError

        LOG.info("session_load_started", name=name, backend="supabase")

        storage = self.client.storage.from_(self.bucket_name)
        metadata_path = self._metadata_path(name)
        session_path = self._session_path(name)

        # Load metadata first (to check TTL before downloading large pickle)
        try:
            metadata_bytes = storage.download(metadata_path)
            metadata_json = metadata_bytes.decode("utf-8")
            metadata = dict_to_metadata(json.loads(metadata_json))
        except (HTTPStatusError, StorageApiError) as e:
            # A miss is a normal query result, not a problem: the raised
            # SessionNotFoundError is the signal callers act on (#178).
            LOG.debug("session_metadata_not_found", name=name, error=str(e))
            raise SessionNotFoundError(f"Session '{name}' not found") from e

        # Check TTL
        if metadata.expires_at and datetime.now(UTC) > metadata.expires_at:
            expires_at_str = metadata.expires_at.isoformat()
            LOG.warning("session_expired_ttl", name=name, expires_at=expires_at_str)
            raise SessionExpiredError(
                f"Session '{name}' has expired (TTL). Run 'gp clear' and re-login."
            )

        # Download encrypted session data
        try:
            encrypted_data = storage.download(session_path)
        except (HTTPStatusError, StorageApiError) as e:
            LOG.error("session_download_failed", name=name, path=session_path, error=str(e))
            raise SessionNotFoundError(f"Session '{name}' not found in storage") from e

        LOG.info("session_load_completed", name=name, backend="supabase")
        return encrypted_data, metadata

    def load_for_update(self, name: str) -> tuple[bytes, SessionMetadata, None]:
        """:meth:`load_session`; the version is None, since Supabase Storage is
        given no condition to save on."""
        return *self.load_session(name), None

    def save_if_unchanged(
        self, name: str, encrypted_data: bytes, metadata: SessionMetadata, version: None
    ) -> str:
        """:meth:`save_session`, without a check: of two overlapping saves the
        later one stands."""
        return self.save_session(name, encrypted_data, metadata)

    def _list_all(self, storage: Any, path: str) -> list[dict[str, Any]]:
        """Every entry directly under *path*, across as many pages as it takes.

        ``list`` returns at most ``limit`` entries per call (storage3's default
        is 100), so a single call drops the rest. One request per page.
        """
        entries: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = storage.list(path, {"limit": _LIST_PAGE, "offset": offset}) or []
            entries.extend(page)
            if len(page) < _LIST_PAGE:
                return entries
            offset += _LIST_PAGE

    def _slot_files(self, storage: Any, folder: str) -> list[str]:
        """Paths of every file under *folder*, descending into subfolders, each once."""
        files: dict[str, None] = {}
        for entry in self._list_all(storage, folder):
            name = entry.get("name", "")
            if not name:
                continue
            path = f"{folder}/{name}"
            # storage-api lists a folder with a null id and a file with its
            # object's id (storage.search in its tenant migrations).
            if entry.get("id") is None:
                files.update(dict.fromkeys(self._slot_files(storage, path)))
            else:
                files[path] = None
        return list(files)

    def _has_object(self, storage: Any, path: str) -> bool:
        """Whether the object at exactly *path* exists, by ``info`` (no prefix search).

        Raises:
            StorageApiError: For any failure other than not found
        """
        from storage3.exceptions import StorageApiError

        try:
            storage.info(path)
        except StorageApiError as e:
            if e.status in (404, "404"):
                return False
            raise
        return True

    def _slots(self) -> dict[str, bool]:
        """Each slot folder at the bucket root, mapped to whether it holds ``metadata.json``.

        A root folder holding no file graftpunk writes, nor one named after it
        (:func:`~graftpunk.storage.base.is_slot_file`), is not a slot and is
        left out, so another tool's folder in the bucket is never listed or
        swept.

        Whether a folder is a session, an incomplete slot, or neither is decided
        by ``info`` on exact paths, never by the listing alone: storage-api
        matches a folder listing without regard to letter case (``lower(name)``
        in its current search, ``ILIKE`` in older ones, where ``_`` also matches
        any character) and groups root folders the same way, keeping one
        spelling. So ``MyShop``'s listing can hold ``myshop``'s files, and a
        root entry ``MyShop`` can stand for both. Each root entry is judged under
        its own spelling and under its lower-case one: a session when
        ``<folder>/metadata.json`` exists, an incomplete slot when another
        slot-named file it listed exists at ``<folder>/<file>``. So another
        tool's ``MyShop/avatar.png`` beside a complete ``myshop/`` is never
        listed, and ``myshop`` still is. Costs one request per page of the root,
        one per root folder (more for one of over 100 entries), and one ``info``
        per session (1 + 2N for N sessions), plus one per slot-named file
        checked in a folder that is not a session. storage3 2.27.2 has no call
        that lists every slot's files at once.

        Raises:
            StorageError: If listing fails due to Supabase errors
        """
        from httpx import HTTPStatusError
        from storage3.exceptions import StorageApiError

        try:
            storage = self.client.storage.from_(self.bucket_name)
            slots: dict[str, bool] = {}
            for entry in self._list_all(storage, ""):
                name = entry.get("name", "")
                if not name or name.startswith(".") or entry.get("id") is not None:
                    continue
                files = [
                    item.get("name", "")
                    for item in self._list_all(storage, name)
                    if item.get("id") is not None
                ]
                slot_files = [file for file in files if is_slot_file(file)]
                if not slot_files:
                    continue
                # The listing may hold a differently cased sibling's files, and
                # the root may list that sibling under this entry's spelling, so
                # the folder is judged by exact paths, under its own spelling and
                # the lower-case one a session name takes.
                for folder in dict.fromkeys((name, name.lower())):
                    if folder in slots:
                        continue
                    if "metadata.json" in slot_files and self._has_object(
                        storage, self._metadata_path(folder)
                    ):
                        slots[folder] = True
                    elif any(self._has_object(storage, f"{folder}/{file}") for file in slot_files):
                        slots[folder] = False
        except (HTTPStatusError, StorageApiError) as e:
            LOG.error("failed_to_list_sessions", error=str(e), backend="supabase")
            raise StorageError(f"Failed to list sessions: {e}") from e
        return slots

    def list_sessions(self) -> list[str]:
        """List the session slots in the bucket.

        A slot folder is a session only when its ``metadata.json`` exists. Any
        other file in it does not make it a session, so it can never become a
        candidate for account resolution (#382). Costs 1 + 2N requests for N
        sessions (:meth:`_slots`).

        Returns:
            Sorted list of session names

        Raises:
            StorageError: If listing fails due to Supabase errors
        """
        sessions = sorted(name for name, complete in self._slots().items() if complete)
        LOG.debug("session_list_completed", count=len(sessions), backend="supabase")
        return sessions

    def incomplete_sessions(self) -> list[str]:
        """Slot folders holding files but no ``metadata.json``, under a safe name.

        They are not sessions (:meth:`list_sessions` leaves them out), but
        clearing every session removes them too. A root folder holding no file
        graftpunk writes is never one. Costs what :meth:`list_sessions` does.
        """
        return sorted(
            name for name, complete in self._slots().items() if not complete and is_slot_name(name)
        )

    def remove_session(self, name: str) -> list[str]:
        """Delete every file under the slot folder ``<name>/``; return the paths deleted.

        Only the paths ``remove`` reports deleting are returned: a path that went
        between the listing and the delete, or one an older server's prefix
        search listed from another folder (:meth:`_slots`), is not.

        Raises:
            ValueError: *name* is not a session name; no request is sent
            SessionNotFullyClearedError: The delete reported fewer paths than it
                was given and the others are still there
            StorageError: If listing or a delete fails due to Supabase errors
        """
        check_slot_name(name)
        from httpx import HTTPStatusError
        from storage3.exceptions import StorageApiError

        storage = self.client.storage.from_(self.bucket_name)
        try:
            paths = self._slot_files(storage, name)
        except (HTTPStatusError, StorageApiError) as e:
            LOG.error("session_files_list_failed", name=name, error=str(e))
            raise StorageError(f"Failed to list files for '{name}': {e}") from e

        removed: list[str] = []
        for start in range(0, len(paths), _LIST_PAGE):
            batch = paths[start : start + _LIST_PAGE]
            try:
                result = storage.remove(batch)
            except (HTTPStatusError, StorageApiError) as e:
                LOG.error("session_file_delete_failed", name=name, paths=batch, error=str(e))
                raise StorageError(f"Failed to delete '{batch[0]}': {e}") from e
            # storage-api answers with the object rows it deleted, each named by
            # its full path.
            gone = {item.get("name") for item in result or [] if isinstance(item, dict)}
            removed.extend(path for path in batch if path in gone)

        try:
            # A path remove() did not report: gone already, listed from another
            # folder by an older server's search (_slots), or kept by the server
            # (a row-level policy refusing the delete answers 200 with no rows).
            # Only the last is still there.
            done = set(removed)
            remaining = [
                path for path in paths if path not in done and self._has_object(storage, path)
            ]
        except (HTTPStatusError, StorageApiError) as e:
            LOG.error("session_files_check_failed", name=name, error=str(e))
            raise StorageError(f"Failed to check what '{name}' kept: {e}") from e
        if remaining:
            LOG.warning("session_files_kept", name=name, paths=remaining, backend="supabase")
            raise SessionNotFullyClearedError(name, removed, remaining)

        LOG.info("session_delete_completed", name=name, paths=removed, backend="supabase")
        return removed

    def delete_session(self, name: str) -> bool:
        """Delete every file in the session's slot folder.

        Args:
            name: Session identifier

        Returns:
            True if any file was deleted, False if there was none

        Raises:
            StorageError: If delete fails due to Supabase errors
        """
        return bool(self.remove_session(name))

    def get_session_metadata(self, name: str) -> SessionMetadata | None:
        """Get session metadata without loading the full session.

        Args:
            name: Session identifier

        Returns:
            SessionMetadata if session exists, None otherwise

        Raises:
            StorageError: If fetch fails due to Supabase errors (except NotFound)
        """
        stored = self._fetch_metadata(name)
        return None if stored is None else dict_to_metadata(json.loads(stored.decode("utf-8")))

    def read_session_metadata(self, name: str) -> SessionMetadata | None:
        """The session's metadata, or None only when there is no such session.

        Raises:
            StorageError: The metadata could not be read, or is broken
        """
        from httpx import HTTPError

        try:
            stored = self._fetch_metadata(name)
        except HTTPError as e:
            LOG.error("get_session_metadata_failed", name=name, error=str(e))
            raise StorageError(f"Failed to get metadata for '{name}': {e}") from e
        return None if stored is None else stored_metadata(name, stored)

    def _fetch_metadata(self, name: str) -> bytes | None:
        """The bytes of the session's metadata, or None when there is none."""
        from httpx import HTTPStatusError
        from storage3.exceptions import StorageApiError

        try:
            storage = self.client.storage.from_(self.bucket_name)
            return storage.download(self._metadata_path(name))
        except (HTTPStatusError, StorageApiError) as e:
            # 404/NotFound means session doesn't exist - return None
            response = getattr(e, "response", None)
            status = getattr(e, "status", None) or getattr(response, "status_code", None)
            if status in (404, "404"):
                return None
            LOG.error("get_session_metadata_failed", name=name, error=str(e))
            raise StorageError(f"Failed to get metadata for '{name}': {e}") from e

    def update_session_metadata(
        self,
        name: str,
        status: str | None = None,
        *,
        account_identifier: Any = UNCHANGED,
        account_rule: Any = UNCHANGED,
    ) -> bool:
        """Update session metadata fields.

        Args:
            name: Session identifier
            status: New status value
            account_identifier: New account identifier (None clears it);
                left alone when not given.
            account_rule: New account rule; left alone when not given.

        Returns:
            True if updated, False if session not found

        Raises:
            ValueError: If status is not a valid value
            StorageError: If update fails due to Supabase errors
        """
        from httpx import HTTPStatusError
        from storage3.exceptions import StorageApiError
        from storage3.types import FileOptions

        if status is not None and status not in ("active", "logged_out"):
            raise ValueError(f"Invalid status '{status}'. Must be 'active' or 'logged_out'")

        # Fetch current metadata
        metadata = self.get_session_metadata(name)
        if metadata is None:
            return False

        # Create updated metadata
        updates: dict[str, Any] = {"modified_at": datetime.now(UTC)}
        if status is not None:
            updates["status"] = status
        if account_identifier is not UNCHANGED:
            updates["account_identifier"] = account_identifier
        if account_rule is not UNCHANGED:
            updates["account_rule"] = account_rule

        new_metadata = replace(metadata, **updates)

        # Re-upload metadata JSON
        try:
            storage = self.client.storage.from_(self.bucket_name)
            metadata_path = self._metadata_path(name)
            metadata_json = json.dumps(metadata_to_dict(new_metadata), indent=2)
            metadata_options: FileOptions = {
                "cache-control": str(CACHE_CONTROL_SECONDS),
                "content-type": "application/json",
            }

            try:
                storage.upload(
                    file=metadata_json.encode("utf-8"),
                    path=metadata_path,
                    file_options=metadata_options,
                )
            except StorageApiError as e:
                if e.status == 409 or e.status == "409":
                    storage.update(
                        file=metadata_json.encode("utf-8"),
                        path=metadata_path,
                        file_options=metadata_options,
                    )
                else:
                    raise

            LOG.info("session_metadata_updated", name=name, status=status, backend="supabase")
            return True
        except (HTTPStatusError, StorageApiError) as e:
            LOG.error("failed_to_update_session_metadata", name=name, error=str(e))
            raise StorageError(f"Failed to update metadata for '{name}': {e}") from e

    def _ensure_bucket_exists(self) -> None:
        """Create sessions bucket if it doesn't exist."""
        from httpx import HTTPStatusError
        from storage3.exceptions import StorageApiError

        try:
            self.client.storage.create_bucket(
                self.bucket_name,
                options={"public": False},
            )
            LOG.info("session_bucket_created", bucket=self.bucket_name)
        except HTTPStatusError as e:
            if e.response.status_code == 409:
                LOG.debug("session_bucket_already_exists", bucket=self.bucket_name)
                return
            raise
        except StorageApiError as e:
            if e.status == 409 or e.status == "409":
                LOG.debug("session_bucket_already_exists", bucket=self.bucket_name)
                return
            raise
