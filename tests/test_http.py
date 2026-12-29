"""The HTTP client against a real local server, with its real connection pool."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from data_collection.http import HttpClient, HttpError

LATE = 0.1      # seconds the server keeps a slow answer back


@asynccontextmanager
async def exchange():
    """Answers every path with that path, keeping connections open. /late says
    nothing until LATE; /stalls sends the start of its body first; /down and /busy
    answer 503 and 429."""
    statuses = {"/down": b"503 Service Unavailable", "/busy": b"429 Too Many Requests"}
    seen = SimpleNamespace(url="", connections=0)

    async def serve(reader, writer):
        seen.connections += 1
        while line := await reader.readline():
            path = line.split()[1].decode()
            while await reader.readline() != b"\r\n":
                pass
            body = json.dumps(path).encode()
            if path == "/stalls":
                writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1\r\n" + body[:1] + b"\r\n")
                await asyncio.sleep(LATE)
                writer.write(b"%x\r\n" % len(body[1:]) + body[1:] + b"\r\n0\r\n\r\n")
                continue
            if path == "/late":
                await asyncio.sleep(LATE)
            writer.write(b"HTTP/1.1 %s\r\nContent-Length: %d\r\n\r\n"
                         % (statuses.get(path, b"200 OK"), len(body)) + body)
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    seen.url = "http://127.0.0.1:%d" % server.sockets[0].getsockname()[1]
    try:
        yield seen
    finally:
        server.close()


@pytest.mark.parametrize("path,deadline,read_timeout,error", [
    ("/late", None, LATE / 2, HttpError),        # the client gives up waiting
    ("/late", LATE / 2, 5, TimeoutError),        # its caller does
    ("/stalls", LATE / 2, 5, TimeoutError),      # partway through the body
])
async def test_an_abandoned_answer_never_reaches_another_request(path, deadline, read_timeout, error):
    async with exchange() as server:
        client = HttpClient(max_retries=0, read_timeout=read_timeout)
        try:
            with pytest.raises(error):
                async with asyncio.timeout(deadline):
                    await client.get_json(server.url + path)
            await asyncio.sleep(LATE)            # the late answer is in by now
            # Enough at once to need every pooled connection, that one included.
            markets = [f"/{n}" for n in range(60)]
            assert await asyncio.gather(*(client.get_json(server.url + m) for m in markets)) == markets
        finally:
            await client.aclose()


async def test_finished_requests_share_a_connection():
    async with exchange() as server:
        client = HttpClient()
        try:
            for n in range(5):
                assert await client.get_json(f"{server.url}/{n}") == f"/{n}"
            assert server.connections == 1
        finally:
            await client.aclose()


async def test_every_try_is_reported_with_what_it_came_to():
    tries = []
    async with exchange() as server:
        client = HttpClient(max_retries=1, read_timeout=LATE / 2)
        client.watch = lambda outcome, ms: tries.append((outcome, ms))
        try:
            await client.get_json(server.url + "/BTC")
            for path in ("/down", "/busy", "/late"):
                with pytest.raises(HttpError):
                    await client.get_json(server.url + path)
        finally:
            await client.aclose()
    # Each retry is a try of its own: an exchange that is down fails them all.
    assert [outcome for outcome, _ in tries] == ["answered", "failed", "failed", "refused", "refused", "failed", "failed"]
    assert all(ms >= LATE / 2 * 1000 for _, ms in tries[-2:])
