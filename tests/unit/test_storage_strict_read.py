"""``read_session_metadata`` tells "no such session" from "it could not be read", alike
for every store. ``get_session_metadata`` keeps its own answers."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from graftpunk.exceptions import StorageError
from graftpunk.storage.base import dict_to_metadata, metadata_to_dict
from graftpunk.storage.held import HeldSaves, HeldSavesBackend
from graftpunk.storage.local import LocalSessionStorage

NAME = "mysite@store1"
WHEN = datetime(2026, 1, 2, tzinfo=UTC).isoformat()
GOOD = json.dumps(
    metadata_to_dict(dict_to_metadata({"name": NAME, "created_at": WHEN, "modified_at": WHEN}))
).encode()


def local(stored: bytes | None, tmp_path: Path) -> Any:
    if stored is not None:
        (tmp_path / NAME).mkdir()
        (tmp_path / NAME / "metadata.json").write_bytes(stored)
    return LocalSessionStorage(tmp_path)


def s3(stored: bytes | None, tmp_path: Path) -> Any:
    from botocore.exceptions import ClientError

    from graftpunk.storage.s3 import S3SessionStorage

    client = MagicMock()
    if stored is None:
        client.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    else:
        client.get_object.side_effect = lambda **_: {"Body": io.BytesIO(stored), "ETag": "e"}
    return S3SessionStorage(bucket="test-bucket", client=client)


def supabase(stored: bytes | None, tmp_path: Path) -> Any:
    from storage3.exceptions import StorageApiError

    from graftpunk.storage.supabase import SupabaseSessionStorage

    client = MagicMock()
    download = client.storage.from_.return_value.download
    if stored is None:
        download.side_effect = StorageApiError("Not found", code="404", status=404)
    else:
        download.return_value = stored
    with patch("supabase.create_client", return_value=client):
        return SupabaseSessionStorage(
            url="https://test.supabase.co", service_key="test-key", bucket_name="test-bucket"
        )


Store = Callable[[bytes | None, Path], Any]
stores = pytest.mark.parametrize("store", [local, s3, supabase])


@stores
def test_a_session_and_no_session_are_told_apart(store: Store, tmp_path: Path) -> None:
    assert store(None, tmp_path).read_session_metadata(NAME) is None
    found = store(GOOD, tmp_path).read_session_metadata(NAME)
    assert (found.name, found.modified_at.isoformat()) == (NAME, WHEN)


@stores
@pytest.mark.parametrize(
    "stored", [b"", b"{", b"\xff", b"[]", b"{}", b'{"modified_at": 5}'], ids=repr
)
def test_broken_metadata_is_an_error(store: Store, stored: bytes, tmp_path: Path) -> None:
    with pytest.raises(StorageError, match=NAME):
        store(stored, tmp_path).read_session_metadata(NAME)


def test_a_local_file_that_cannot_be_opened_is_an_error(tmp_path: Path) -> None:
    (tmp_path / NAME / "metadata.json").mkdir(parents=True)
    store = LocalSessionStorage(tmp_path)
    with pytest.raises(StorageError, match=NAME):
        store.read_session_metadata(NAME)
    assert store.get_session_metadata(NAME) is None


def test_a_supabase_that_does_not_answer_is_an_error(tmp_path: Path) -> None:
    import httpx

    store = supabase(GOOD, tmp_path)
    away = httpx.ConnectError("no route")
    store.client.storage.from_.return_value.download.side_effect = away
    with pytest.raises(StorageError, match=NAME):
        store.read_session_metadata(NAME)
    with pytest.raises(httpx.ConnectError):
        store.get_session_metadata(NAME)


def test_a_held_save_is_read_first(tmp_path: Path) -> None:
    saves = HeldSaves()
    store = HeldSavesBackend(local(b"{", tmp_path), saves, holding=True)
    with pytest.raises(StorageError):
        store.read_session_metadata(NAME)
    metadata = dict_to_metadata(json.loads(GOOD))
    store.save_session(NAME, b"x", metadata)
    assert store.read_session_metadata(NAME).login_id == metadata.login_id
    store.delete_session(NAME)
    assert store.read_session_metadata(NAME) is None
