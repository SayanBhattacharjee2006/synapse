import asyncio
import os
import tempfile
from unittest.mock import AsyncMock, patch

import aiofiles
import pytest
from botocore.exceptions import ClientError

from app.features.documents.application.exceptions import ObjectNotFoundError
from app.features.documents.infrastructure.storage.s3_storage_adapter import (
    DOWNLOAD_CHUNK_SIZE,
    S3StorageAdapter,
)


def _make_adapter_with_client(mock_client) -> S3StorageAdapter:
    adapter = S3StorageAdapter("bucket", "key", "secret", "us-east-1")

    class _Session:
        def client(self, *_args, **_kwargs):
            class _Ctx:
                async def __aenter__(self):
                    return mock_client

                async def __aexit__(self, *_exc):
                    return False

            return _Ctx()

    adapter._session = _Session()
    return adapter


@pytest.mark.asyncio
async def test_s3_download_streams_in_256kib_chunks_without_full_buffering():
    assert DOWNLOAD_CHUNK_SIZE == 256 * 1024

    chunk_1 = b"A" * DOWNLOAD_CHUNK_SIZE
    chunk_2 = b"B" * DOWNLOAD_CHUNK_SIZE
    chunk_3 = b"C" * (64 * 1024)
    chunks = [chunk_1, chunk_2, chunk_3, b""]

    read_sizes: list[int | None] = []
    disk_sizes_before_next_read: list[int] = []
    stream_closed = False

    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    class _FakeStream:
        def __init__(self):
            self._idx = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            nonlocal stream_closed
            stream_closed = True
            return False

        async def read(self, n: int | None = None) -> bytes:
            read_sizes.append(n)
            # Record bytes already flushed to disk before pulling the next chunk
            if self._idx > 0 and os.path.exists(dest_path):
                disk_sizes_before_next_read.append(os.path.getsize(dest_path))
            data = chunks[self._idx]
            self._idx += 1
            return data

    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": _FakeStream()}
    adapter = _make_adapter_with_client(mock_client)

    try:
        returned = await adapter.download_file("obj/large.pdf", dest_path)
        assert returned == dest_path
        assert stream_closed is True
        assert read_sizes == [DOWNLOAD_CHUNK_SIZE] * 4
        # Each chunk was written to disk before reading the next chunk
        assert disk_sizes_before_next_read == [
            len(chunk_1),
            len(chunk_1) + len(chunk_2),
            len(chunk_1) + len(chunk_2) + len(chunk_3),
        ]
        with open(dest_path, "rb") as f:
            assert f.read() == chunk_1 + chunk_2 + chunk_3
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)


@pytest.mark.asyncio
async def test_s3_download_cleans_up_partial_file_on_stream_failure():
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    stream_closed = False

    class _FailingStream:
        def __init__(self):
            self._reads = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            nonlocal stream_closed
            stream_closed = True
            return False

        async def read(self, _n: int = -1) -> bytes:
            self._reads += 1
            if self._reads == 1:
                return b"partial-bytes"
            raise ConnectionError("S3 stream reset")

    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": _FailingStream()}
    adapter = _make_adapter_with_client(mock_client)

    try:
        with pytest.raises(ConnectionError, match="S3 stream reset"):
            await adapter.download_file("obj/fail.pdf", dest_path)

        assert stream_closed is True
        assert not os.path.exists(dest_path)
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)


@pytest.mark.asyncio
async def test_s3_download_cleans_up_partial_file_on_disk_write_failure():
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    stream_closed = False
    handle_closed = False

    class _FakeStream:
        def __init__(self):
            self._reads = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            nonlocal stream_closed
            stream_closed = True
            return False

        async def read(self, _n: int = -1) -> bytes:
            self._reads += 1
            return b"chunk-1" if self._reads <= 2 else b""

    real_aio_open = aiofiles.open

    class _WriteFailCtx:
        def __init__(self, path, mode):
            self._inner = real_aio_open(path, mode)
            self._fh = None
            self._writes = 0

        async def __aenter__(self):
            self._fh = await self._inner.__aenter__()
            return self

        async def write(self, data: bytes):
            self._writes += 1
            if self._writes == 2:
                raise OSError("No space left on device")
            return await self._fh.write(data)

        async def __aexit__(self, exc_type, exc, tb):
            nonlocal handle_closed
            handle_closed = True
            return await self._inner.__aexit__(exc_type, exc, tb)

    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": _FakeStream()}
    adapter = _make_adapter_with_client(mock_client)

    try:
        with patch(
            "app.features.documents.infrastructure.storage.s3_storage_adapter.aiofiles.open",
            side_effect=lambda p, m: _WriteFailCtx(p, m),
        ):
            with pytest.raises(OSError, match="No space left on device"):
                await adapter.download_file("obj/diskfull.pdf", dest_path)

        assert stream_closed is True
        assert handle_closed is True
        assert not os.path.exists(dest_path)
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)


@pytest.mark.asyncio
async def test_s3_download_404_raises_object_not_found_and_removes_temp_file():
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    mock_client = AsyncMock()
    mock_client.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject"
    )
    adapter = _make_adapter_with_client(mock_client)

    try:
        with pytest.raises(ObjectNotFoundError):
            await adapter.download_file("obj/missing.pdf", dest_path)
        assert not os.path.exists(dest_path)
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)


@pytest.mark.asyncio
async def test_s3_download_cancellation_closes_resources_and_removes_partial_file():
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    second_read_started = asyncio.Event()
    stream_closed = False

    class _SlowStream:
        def __init__(self):
            self._reads = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            nonlocal stream_closed
            stream_closed = True
            return False

        async def read(self, _n: int = -1) -> bytes:
            self._reads += 1
            if self._reads == 1:
                return b"first-partial-chunk"
            second_read_started.set()
            await asyncio.sleep(10)
            return b""

    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": _SlowStream()}
    adapter = _make_adapter_with_client(mock_client)

    try:
        task = asyncio.create_task(adapter.download_file("obj/slow.pdf", dest_path))
        await second_read_started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert task.cancelled()
        assert stream_closed is True
        assert not os.path.exists(dest_path)
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)
