"""S3-compatible session storage backend.

Supports AWS S3, Cloudflare R2, MinIO, and other S3-compatible storage services.

Environment Variables:
    AWS_ACCESS_KEY_ID: AWS access key ID (or R2/MinIO equivalent)
    AWS_SECRET_ACCESS_KEY: AWS secret access key (or R2/MinIO equivalent)
    AWS_REGION: AWS region (optional, set to 'auto' for Cloudflare R2)

Configuration:
    - bucket: S3 bucket name for session storage
    - region: AWS region (use 'auto' for Cloudflare R2)
    - endpoint_url: Custom endpoint for R2/MinIO (e.g., https://<account>.r2.cloudflarestorage.com)
    - max_retries: Maximum retry attempts for transient failures (default: 3)
    - base_delay: Base delay in seconds for exponential backoff (default: 1.0)

Storage Structure:
    sessions/{name}/session.pickle - Encrypted session data
    sessions/{name}/metadata.json - Session metadata

A slot is a session only while its metadata.json exists; deleting a session
removes every object under sessions/{name}/.
"""

import json
import random
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, NamedTuple

from graftpunk._distribution import install_command
from graftpunk.exceptions import SessionExpiredError, SessionNotFoundError, StorageError
from graftpunk.logging import get_logger
from graftpunk.storage.base import (
    UNCHANGED,
    SessionMetadata,
    SlotChangedError,
    check_slot_name,
    dict_to_metadata,
    is_slot_file,
    is_slot_name,
    metadata_to_dict,
    stored_metadata,
)

LOG = get_logger(__name__)

_PREFIX = "sessions/"

# How often a metadata update is tried again when the metadata changed meanwhile.
_METADATA_ATTEMPTS = 5

# How a store that has no conditional writes may refuse one.
_REFUSED_CONDITION = frozenset(
    {"NotImplemented", "501", "MethodNotAllowed", "405", "InvalidArgument", "InvalidRequest"}
)


class _SlotVersion(NamedTuple):
    """The ETags of a slot's two objects, and the session they were read with, to
    put back when a save fails between the two."""

    session_etag: str | None
    metadata_etag: str | None
    encrypted_data: bytes


def _error_code(exc: BaseException | None) -> str:
    """The S3 error code *exc* carries (``PreconditionFailed``, ``412``), or an empty string."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return ""
    return str(response.get("Error", {}).get("Code", ""))


class S3SessionStorage:
    """S3-compatible session storage backend.

    Stores sessions in S3-compatible storage (AWS S3, Cloudflare R2, MinIO).
    Each session is stored as:
    - sessions/{name}/session.pickle - Encrypted session bytes
    - sessions/{name}/metadata.json - JSON metadata for TTL/querying

    Features:
    - Supports AWS S3, Cloudflare R2, and MinIO
    - Exponential backoff retry for transient failures
    - Conditional writes, so programs sharing a session keep each other's changes
    - Client injection for testing
    - Region='auto' handling for Cloudflare R2
    """

    def __init__(
        self,
        bucket: str,
        region: str | None = None,
        endpoint_url: str | None = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        client: Any | None = None,
    ) -> None:
        """Initialize S3 session storage.

        Args:
            bucket: S3 bucket name for session storage
            region: AWS region (use 'auto' for Cloudflare R2, which ignores region)
            endpoint_url: Custom endpoint URL for R2/MinIO
            max_retries: Maximum retry attempts for transient failures
            base_delay: Base delay in seconds for exponential backoff
            client: Optional pre-configured boto3 S3 client (for testing)

        Raises:
            StorageError: If boto3 is not installed
        """
        self.bucket = bucket
        self.region = region
        self.endpoint_url = endpoint_url
        self.max_retries = max_retries
        self.base_delay = base_delay
        # Cleared by the first conditional write the store or boto3 refuses.
        self._conditional_writes = True

        if client is not None:
            self._client = client
        else:
            self._client = self._create_client()

        LOG.info(
            "s3_session_storage_initialized",
            bucket=bucket,
            region=region,
            endpoint_url=endpoint_url,
        )

    @property
    def storage_backend(self) -> str:
        """Backend type identifier, auto-detecting Cloudflare R2.

        Returns:
            "r2" if endpoint_url contains r2.cloudflarestorage.com, else "s3"
        """
        if self.endpoint_url and "r2.cloudflarestorage.com" in self.endpoint_url:
            return "r2"
        return "s3"

    @property
    def storage_location(self) -> str:
        """Display-friendly storage location URI.

        Returns:
            URI in the form "{backend}://{bucket}" (e.g., "s3://my-bucket")
        """
        return f"{self.storage_backend}://{self.bucket}"

    def _create_client(self) -> Any:
        """Create boto3 S3 client.

        Returns:
            Configured boto3 S3 client

        Raises:
            StorageError: If boto3 is not installed
        """
        try:
            import boto3
        except ImportError as exc:
            raise StorageError(
                "boto3 is required for S3 storage. "
                f"Install with: {install_command('s3')} or pip install boto3"
            ) from exc

        # Build client kwargs
        client_kwargs: dict[str, Any] = {}

        # Handle region='auto' for Cloudflare R2 (ignores region)
        if self.region and self.region != "auto":
            client_kwargs["region_name"] = self.region

        if self.endpoint_url:
            client_kwargs["endpoint_url"] = self.endpoint_url

        return boto3.client("s3", **client_kwargs)

    def _session_key(self, name: str) -> str:
        """Generate S3 key for session pickle data.

        Args:
            name: Session identifier

        Returns:
            S3 object key path
        """
        return f"sessions/{name}/session.pickle"

    def _metadata_key(self, name: str) -> str:
        """Generate S3 key for session metadata.

        Args:
            name: Session identifier

        Returns:
            S3 object key path
        """
        return f"sessions/{name}/metadata.json"

    def _with_retry(
        self, operation: str, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """Execute function with exponential backoff retry.

        Args:
            operation: Name of operation for logging
            func: Function to execute
            *args: Positional arguments for func
            **kwargs: Keyword arguments for func

        Returns:
            Result of func(*args, **kwargs)

        Raises:
            StorageError: If operation fails after max_retries attempts
        """
        from botocore.exceptions import ClientError, HTTPClientError
        from botocore.exceptions import ConnectionError as BotoConnectionError

        last_exception = None
        for attempt in range(self.max_retries):
            try:
                return func(*args, **kwargs)
            except ClientError as e:
                last_exception = e
                error_code = e.response.get("Error", {}).get("Code", "")
                status_code = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)

                # Non-retryable errors (4xx except throttling, and "not implemented")
                if status_code == 501 or error_code == "NotImplemented":
                    raise StorageError(f"{operation} failed: {e}") from e
                if status_code < 500 and error_code not in ("Throttling", "SlowDown"):
                    raise StorageError(f"{operation} failed: {e}") from e

                # Retryable - exponential backoff with jitter
                delay = min(self.base_delay * (2**attempt), 30.0)
                delay = delay * (0.5 + random.random() * 0.5)  # noqa: S311

                LOG.warning(
                    "s3_operation_retry",
                    operation=operation,
                    attempt=attempt + 1,
                    max_attempts=self.max_retries,
                    delay=delay,
                    error=str(e),
                )

                if attempt < self.max_retries - 1:
                    time.sleep(delay)
            except (OSError, HTTPClientError, BotoConnectionError) as e:
                last_exception = e
                delay = min(self.base_delay * (2**attempt), 30.0)
                delay = delay * (0.5 + random.random() * 0.5)  # noqa: S311

                LOG.warning(
                    "s3_connection_retry",
                    operation=operation,
                    attempt=attempt + 1,
                    delay=delay,
                    error=str(e),
                )

                if attempt < self.max_retries - 1:
                    time.sleep(delay)

        raise StorageError(
            f"{operation} failed after {self.max_retries} attempts"
        ) from last_exception

    def save_session(
        self,
        name: str,
        encrypted_data: bytes,
        metadata: SessionMetadata,
    ) -> str:
        """Save encrypted session to S3.

        Args:
            name: Session identifier
            encrypted_data: Already-encrypted session bytes
            metadata: Session metadata

        Returns:
            S3 URI (s3://bucket/key)

        Raises:
            StorageError: If save fails after retries
        """
        session_key = self._session_key(name)
        metadata_key = self._metadata_key(name)

        # Save encrypted session data with retry
        self._with_retry(
            "save_session_data",
            self._client.put_object,
            Bucket=self.bucket,
            Key=session_key,
            Body=encrypted_data,
            ContentType="application/octet-stream",
        )

        # Stamp storage identity onto metadata before serialization
        stamped = replace(
            metadata,
            storage_backend=self.storage_backend,
            storage_location=self.storage_location,
        )
        metadata_json = json.dumps(metadata_to_dict(stamped), indent=2)
        self._with_retry(
            "save_session_metadata",
            self._client.put_object,
            Bucket=self.bucket,
            Key=metadata_key,
            Body=metadata_json.encode("utf-8"),
            ContentType="application/json",
        )

        location = f"s3://{self.bucket}/{session_key}"
        LOG.info("session_saved", name=name, location=location)
        return location

    def _put_if_match(
        self, name: str, key: str, body: bytes, content_type: str, etag: str | None
    ) -> str | None:
        """Write *key* only while its ETag is *etag*; return the new ETag.

        Without an *etag*, or on a store or a boto3 that has no conditional
        writes, the write is made regardless.

        Raises:
            SlotChangedError: The object was written or deleted since *etag* was read.
            StorageError: The write failed.
        """
        from botocore.exceptions import ParamValidationError

        put = {"Bucket": self.bucket, "Key": key, "Body": body, "ContentType": content_type}
        if etag is None or not self._conditional_writes:
            return self._with_retry("save_session", self._client.put_object, **put).get("ETag")
        try:
            response = self._with_retry(
                "save_session", self._client.put_object, **put, IfMatch=etag
            )
        except (StorageError, ParamValidationError) as exc:
            code = _error_code(exc.__cause__)
            if isinstance(exc, ParamValidationError) or code in _REFUSED_CONDITION:
                try:
                    new_etag = self._put_if_match(name, key, body, content_type, None)
                except StorageError:
                    raise exc from exc.__cause__  # the condition was not what it refused
                self._conditional_writes = False
                LOG.warning(
                    "s3_conditional_write_unsupported",
                    hint="two programs saving one session at once can lose a change; "
                    "boto3 1.35.69 or later and a store with If-Match prevent it",
                )
                return new_etag
            if code in ("PreconditionFailed", "412"):
                # A write that landed and whose answer was lost is sent again, and
                # then fails on its own new ETag.
                found, found_etag = self._read_object(name, key)
                if found == body:
                    return found_etag
            if code in (
                "PreconditionFailed",
                "412",
                "ConditionalRequestConflict",
                "409",
                "NoSuchKey",
                "404",
            ):
                raise SlotChangedError(name) from exc
            raise
        return response.get("ETag")

    def _read_object(self, name: str, key: str) -> tuple[bytes, str | None]:
        """The bytes and ETag of *key*.

        Raises:
            SlotChangedError: There is no such object.
            StorageError: The read failed.
        """
        try:
            response = self._with_retry(
                "read_session", self._client.get_object, Bucket=self.bucket, Key=key
            )
        except StorageError as exc:
            if _error_code(exc.__cause__) in ("NoSuchKey", "404"):
                raise SlotChangedError(name) from exc
            raise
        return response["Body"].read(), response.get("ETag")

    def save_if_unchanged(
        self,
        name: str,
        encrypted_data: bytes,
        metadata: SessionMetadata,
        version: _SlotVersion,
    ) -> str:
        """:meth:`save_session`, only while the slot's objects have the ETags read.

        The session goes first and the metadata second, each on its own condition.
        Of two overlapping saves one loses the first condition and writes nothing.
        A login's unconditional save that starts in between makes the second
        condition fail, and the login's session stands. So does a metadata update
        in between; then the session read before is put back, for the caller to
        read the slot again. Only a process that ends between the two writes, or a
        store that stops answering there, leaves a pair that does not match.

        Raises:
            SlotChangedError: The slot was saved, updated or cleared meanwhile.
            StorageError: If save fails after retries
        """
        session_key, metadata_key = self._session_key(name), self._metadata_key(name)
        stamped = replace(
            metadata,
            storage_backend=self.storage_backend,
            storage_location=self.storage_location,
        )
        metadata_json = json.dumps(metadata_to_dict(stamped), indent=2).encode("utf-8")

        location = f"s3://{self.bucket}/{session_key}"

        content_type = "application/octet-stream"
        ours = self._put_if_match(
            name, session_key, encrypted_data, content_type, version.session_etag
        )
        try:
            self._put_if_match(
                name, metadata_key, metadata_json, "application/json", version.metadata_etag
            )
        except (SlotChangedError, StorageError):
            if not self._conditional_writes or ours is None:
                raise
            try:
                # Ours when its answer was lost, also with a status or an account
                # put in since; then the session belongs with it.
                found = json.loads(self._read_object(name, metadata_key)[0])
                landed = found.get("checksum") == stamped.checksum
                if not landed:
                    self._put_if_match(
                        name, session_key, version.encrypted_data, content_type, ours
                    )
            except SlotChangedError:
                landed = False  # cleared, or saved by another: theirs stands
            except StorageError as exc:
                landed = False
                LOG.warning("session_not_put_back", name=name, error=str(exc))
            if not landed:
                raise

        LOG.info("session_saved", name=name, location=location)
        return location

    def load_session(
        self,
        name: str,
    ) -> tuple[bytes, SessionMetadata]:
        """Load encrypted session from S3.

        Args:
            name: Session identifier

        Returns:
            Tuple of (encrypted_data, metadata)

        Raises:
            SessionNotFoundError: If session doesn't exist
            SessionExpiredError: If session TTL exceeded
            StorageError: If load fails after retries
        """
        encrypted_data, metadata, _version = self.load_for_update(name)
        return encrypted_data, metadata

    def load_for_update(self, name: str) -> tuple[bytes, SessionMetadata, _SlotVersion]:
        """:meth:`load_session`, with the ETags of the session and its metadata."""
        from botocore.exceptions import ClientError

        metadata_key = self._metadata_key(name)
        session_key = self._session_key(name)

        # Load metadata first (to check TTL before downloading large pickle)
        try:
            metadata_response = self._client.get_object(
                Bucket=self.bucket,
                Key=metadata_key,
            )
            metadata_json = metadata_response["Body"].read().decode("utf-8")
            metadata = dict_to_metadata(json.loads(metadata_json))
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code in ("NoSuchKey", "404"):
                raise SessionNotFoundError(f"Session '{name}' not found") from e
            raise StorageError(f"Failed to load session '{name}': {e}") from e

        # Check TTL
        if metadata.expires_at and datetime.now(UTC) > metadata.expires_at:
            raise SessionExpiredError(
                f"Session '{name}' expired at {metadata.expires_at.isoformat()}"
            )

        # Load encrypted session data
        try:
            session_response = self._client.get_object(
                Bucket=self.bucket,
                Key=session_key,
            )
            encrypted_data = session_response["Body"].read()
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code in ("NoSuchKey", "404"):
                raise SessionNotFoundError(
                    f"Session '{name}' data not found (metadata exists)"
                ) from e
            raise StorageError(f"Failed to load session '{name}': {e}") from e

        LOG.info("session_loaded", name=name, size=len(encrypted_data))
        version = _SlotVersion(
            session_response.get("ETag"), metadata_response.get("ETag"), encrypted_data
        )
        return encrypted_data, metadata, version

    def _slot_keys(self) -> dict[str, list[str]]:
        """Every key under ``sessions/``, grouped by the slot directory it sits in.

        Raises:
            StorageError: If listing fails due to S3 errors
        """
        from botocore.exceptions import BotoCoreError, ClientError

        slots: dict[str, list[str]] = {}
        paginator = self._client.get_paginator("list_objects_v2")
        try:
            for page in paginator.paginate(Bucket=self.bucket, Prefix=_PREFIX):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    name, sep, _rest = key[len(_PREFIX) :].partition("/")
                    if name and sep:
                        slots.setdefault(name, []).append(key)
        except (ClientError, BotoCoreError) as e:
            LOG.error("list_sessions_failed", error=str(e))
            raise StorageError(f"Failed to list sessions: {e}") from e
        return slots

    def list_sessions(self) -> list[str]:
        """List the session slots in the bucket.

        A slot is a session only when its ``metadata.json`` exists. Any other
        object under ``sessions/<name>/`` (a hand-made copy, a crashed save's
        pickle) does not make ``<name>`` a session, so it can never become a
        candidate for account resolution (#382).

        Returns:
            Sorted list of session names

        Raises:
            StorageError: If listing fails due to S3 errors
        """
        return sorted(
            name for name, keys in self._slot_keys().items() if self._metadata_key(name) in keys
        )

    def incomplete_sessions(self) -> list[str]:
        """Slot prefixes holding a file graftpunk writes, or one named after it,
        but no ``metadata.json``.

        They are not sessions (:meth:`list_sessions` leaves them out), but
        clearing every session removes them too. Any other prefix under
        ``sessions/`` (another tool's objects) is never listed, so a sweep
        never deletes it.
        """
        prefix_len = len(_PREFIX)
        return sorted(
            name
            for name, keys in self._slot_keys().items()
            if self._metadata_key(name) not in keys
            and is_slot_name(name)
            and any(
                is_slot_file(rest)
                for key in keys
                if "/" not in (rest := key[prefix_len + len(name) + 1 :])
            )
        )

    def remove_session(self, name: str) -> list[str]:
        """Delete every object under ``sessions/<name>/``; return the keys deleted.

        Raises:
            ValueError: *name* is not a session name; no request is sent
            StorageError: If listing or a delete fails due to S3 errors
                (except NotFound)
        """
        check_slot_name(name)
        from botocore.exceptions import BotoCoreError, ClientError

        prefix = f"{_PREFIX}{name}/"
        paginator = self._client.get_paginator("list_objects_v2")
        try:
            keys = [
                obj["Key"]
                for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix)
                for obj in page.get("Contents", [])
            ]
        except (ClientError, BotoCoreError) as e:
            LOG.error("list_session_objects_failed", name=name, error=str(e))
            raise StorageError(f"Failed to list objects for '{name}': {e}") from e

        removed: list[str] = []
        for key in keys:
            try:
                self._client.delete_object(Bucket=self.bucket, Key=key)
            except ClientError as e:
                error_code = e.response.get("Error", {}).get("Code", "")
                # Gone between the listing and the delete: nothing to remove.
                if error_code in ("NoSuchKey", "404"):
                    continue
                LOG.error("delete_object_failed", key=key, error=str(e))
                raise StorageError(f"Failed to delete '{key}': {e}") from e
            except BotoCoreError as e:
                LOG.error("delete_object_failed", key=key, error=str(e))
                raise StorageError(f"Failed to delete '{key}': {e}") from e
            removed.append(key)

        LOG.info("session_deleted", name=name, keys=removed)
        return removed

    def delete_session(self, name: str) -> bool:
        """Delete every object under the session's prefix.

        Args:
            name: Session identifier

        Returns:
            True if any object was deleted, False if there was none

        Raises:
            StorageError: If delete fails due to S3 errors (except NotFound)
        """
        return bool(self.remove_session(name))

    def get_session_metadata(self, name: str) -> SessionMetadata | None:
        """Get session metadata without loading session data.

        Args:
            name: Session identifier

        Returns:
            SessionMetadata if session exists, None otherwise

        Raises:
            StorageError: If fetch fails due to S3 errors (except NotFound)
        """
        found = self._read_metadata(name)
        return None if found is None else found[0]

    def read_session_metadata(self, name: str) -> SessionMetadata | None:
        """The session's metadata, or None only when there is no such session.

        Raises:
            StorageError: The metadata could not be read, or is broken
        """
        found = self._fetch_metadata(name)
        return None if found is None else stored_metadata(name, found[0])

    def _read_metadata(self, name: str) -> tuple[SessionMetadata, str | None] | None:
        """The slot's metadata and its ETag, or None when there is none."""
        found = self._fetch_metadata(name)
        if found is None:
            return None
        return dict_to_metadata(json.loads(found[0].decode("utf-8"))), found[1]

    def _fetch_metadata(self, name: str) -> tuple[bytes, str | None] | None:
        """The bytes of the slot's metadata and its ETag, or None when there is none."""
        from botocore.exceptions import BotoCoreError, ClientError

        metadata_key = self._metadata_key(name)

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=metadata_key)
            return response["Body"].read(), response.get("ETag")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code in ("NoSuchKey", "404"):
                return None
            LOG.error("get_session_metadata_failed", name=name, error=str(e))
            raise StorageError(f"Failed to get metadata for '{name}': {e}") from e
        except BotoCoreError as e:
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
        """Update session metadata fields, without reading or rewriting the session.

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
            StorageError: If update fails due to S3 errors
        """
        if status is not None and status not in ("active", "logged_out"):
            raise ValueError(f"Invalid status: {status}. Must be 'active' or 'logged_out'")

        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if account_identifier is not UNCHANGED:
            updates["account_identifier"] = account_identifier
        if account_rule is not UNCHANGED:
            updates["account_rule"] = account_rule

        # Conditional, and read again when it changed: metadata written over a newer
        # save's would name the older session's checksum.
        for _attempt in range(_METADATA_ATTEMPTS):
            found = self._read_metadata(name)
            if found is None:
                return False
            metadata, etag = found
            updated = replace(metadata, modified_at=datetime.now(UTC), **updates)
            body = json.dumps(metadata_to_dict(updated), indent=2).encode("utf-8")
            try:
                self._put_if_match(name, self._metadata_key(name), body, "application/json", etag)
            except SlotChangedError:
                continue
            except Exception as e:
                LOG.error("metadata_update_failed", name=name, error=str(e))
                if isinstance(e, StorageError):
                    raise
                raise StorageError(f"Failed to update metadata for '{name}': {e}") from e
            LOG.info("metadata_updated", name=name, status=status)
            return True
        raise StorageError(f"Failed to update metadata for '{name}': it kept changing")
