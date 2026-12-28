import asyncio
import os
import tempfile
from unittest.mock import AsyncMock, patch

import aioboto3  # noqa: F401
from aiobotocore.response import StreamingBody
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


class _FakeStreamReader:
    def __init__(self, read_fn, chunk_sizes: list[int] | None = None):
        self._read_fn = read_fn
        self.chunk_sizes = chunk_sizes if chunk_sizes is not None else []

    async def iter_chunked(self, n: int):
        self.chunk_sizes.append(n)
        while True:
            chunk = await self._read_fn(n)
            if not chunk:
                break
            yield chunk


class _FakeClientResponse:
    """Mimics aiohttp.ClientResponse returned by aiobotocore StreamingBody.__aenter__."""

    def __init__(self, read_fn, chunk_sizes: list[int] | None = None):
        self.content = _FakeStreamReader(read_fn, chunk_sizes=chunk_sizes)
        self.closed = False
        self.exit_args: tuple | None = None

    async def read(self) -> bytes:
        raise AssertionError("ClientResponse.read() does not accept a chunk size")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.closed = True
        self.exit_args = (exc_type, exc_val, exc_tb)
        return False


@pytest.mark.asyncio
async def test_s3_download_streams_in_256kib_chunks_via_client_response_content():
    assert DOWNLOAD_CHUNK_SIZE == 256 * 1024

    chunk_1 = b"A" * DOWNLOAD_CHUNK_SIZE
    chunk_2 = b"B" * DOWNLOAD_CHUNK_SIZE
    chunk_3 = b"C" * (64 * 1024)
    chunks = [chunk_1, chunk_2, chunk_3, b""]

    read_sizes: list[int] = []
    iter_chunked_sizes: list[int] = []
    disk_sizes_before_next_chunk: list[int] = []
    idx = 0

    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    async def next_chunk(n: int) -> bytes:
        nonlocal idx
        read_sizes.append(n)
        if idx > 0 and os.path.exists(dest_path):
            disk_sizes_before_next_chunk.append(os.path.getsize(dest_path))
        data = chunks[idx]
        idx += 1
        return data

    fake_resp = _FakeClientResponse(next_chunk, chunk_sizes=iter_chunked_sizes)
    wrapped_body = StreamingBody(fake_resp, str(len(chunk_1) + len(chunk_2) + len(chunk_3)))
    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": wrapped_body}
    adapter = _make_adapter_with_client(mock_client)

    try:
        returned = await adapter.download_file("obj/large.pdf", dest_path)
        assert returned == dest_path
        assert fake_resp.closed is True
        assert iter_chunked_sizes == [DOWNLOAD_CHUNK_SIZE]
        assert read_sizes == [DOWNLOAD_CHUNK_SIZE] * 4
        # Each yielded chunk was flushed to disk before pulling the next chunk
        assert disk_sizes_before_next_chunk == [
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
async def test_s3_download_cleans_up_partial_file_and_releases_response_on_failure():
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    reads = 0

    async def failing_read(_n: int) -> bytes:
        nonlocal reads
        reads += 1
        if reads == 1:
            return b"partial-bytes"
        raise ConnectionError("S3 stream reset")

    fake_resp = _FakeClientResponse(failing_read)
    wrapped_body = StreamingBody(fake_resp, "1024")
    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": wrapped_body}
    adapter = _make_adapter_with_client(mock_client)

    try:
        with pytest.raises(ConnectionError, match="S3 stream reset"):
            await adapter.download_file("obj/fail.pdf", dest_path)

        assert fake_resp.closed is True
        assert fake_resp.exit_args is not None
        assert fake_resp.exit_args[0] is ConnectionError
        assert not os.path.exists(dest_path)
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)


@pytest.mark.asyncio
async def test_s3_download_cleans_up_partial_file_and_closes_handle_on_write_failure():
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        dest_path = tmp.name

    reads = 0
    handle_closed = False

    async def read_two_chunks(_n: int) -> bytes:
        nonlocal reads
        reads += 1
        return b"chunk-1" if reads <= 2 else b""

    fake_resp = _FakeClientResponse(read_two_chunks)
    wrapped_body = StreamingBody(fake_resp, "14")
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
    mock_client.get_object.return_value = {"Body": wrapped_body}
    adapter = _make_adapter_with_client(mock_client)

    try:
        with patch(
            "app.features.documents.infrastructure.storage.s3_storage_adapter.aiofiles.open",
            side_effect=lambda p, m: _WriteFailCtx(p, m),
        ):
            with pytest.raises(OSError, match="No space left on device"):
                await adapter.download_file("obj/diskfull.pdf", dest_path)

        assert fake_resp.closed is True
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

    second_chunk_started = asyncio.Event()
    reads = 0

    async def slow_read(_n: int) -> bytes:
        nonlocal reads
        reads += 1
        if reads == 1:
            return b"first-partial-chunk"
        second_chunk_started.set()
        await asyncio.sleep(10)
        return b""

    fake_resp = _FakeClientResponse(slow_read)
    wrapped_body = StreamingBody(fake_resp, "1024")
    mock_client = AsyncMock()
    mock_client.get_object.return_value = {"Body": wrapped_body}
    adapter = _make_adapter_with_client(mock_client)

    try:
        task = asyncio.create_task(adapter.download_file("obj/slow.pdf", dest_path))
        await second_chunk_started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert task.cancelled()
        assert fake_resp.closed is True
        assert fake_resp.exit_args is not None
        assert issubclass(fake_resp.exit_args[0], asyncio.CancelledError)
        assert not os.path.exists(dest_path)
    finally:
        if os.path.exists(dest_path):
            os.remove(dest_path)
