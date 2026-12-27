"""An S3 client double with ETags and conditional writes, for sessions shared by
several programs. Errors are botocore's own ``ClientError``."""

import hashlib
import io
import threading
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError


def client_error(code: str, status: int, operation: str) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},  # type: ignore[typeddict-item]
        },
        operation,
    )


class S3Double:
    """Objects in memory. ``before_put`` runs before each write with its key, outside
    the double's lock, so a test can write in between as another program would."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.before_put: Callable[[str], None] = lambda key: None
        self._lock = threading.Lock()

    @staticmethod
    def _etag(body: bytes) -> str:
        return f'"{hashlib.md5(body).hexdigest()}"'  # noqa: S324 (as S3 makes it)

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        with self._lock:
            if Key not in self.objects:
                raise client_error("NoSuchKey", 404, "GetObject")
            body = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": self._etag(body)}

    def put_object(
        self,
        *,
        Bucket: str,  # noqa: N803
        Key: str,  # noqa: N803
        Body: bytes,  # noqa: N803
        ContentType: str,  # noqa: N803
        IfMatch: str | None = None,  # noqa: N803
    ) -> dict[str, Any]:
        self.before_put(Key)
        with self._lock:
            if IfMatch is not None:
                if Key not in self.objects:
                    raise client_error("NoSuchKey", 404, "PutObject")
                if self._etag(self.objects[Key]) != IfMatch:
                    raise client_error("PreconditionFailed", 412, "PutObject")
            self.objects[Key] = Body
        return {"ETag": self._etag(Body)}

    def delete_object(self, *, Bucket: str, Key: str) -> None:  # noqa: N803
        with self._lock:
            self.objects.pop(Key, None)

    def get_paginator(self, _operation: str) -> "S3Double":
        return self

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:  # noqa: N803
        with self._lock:
            return [{"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)]}]
