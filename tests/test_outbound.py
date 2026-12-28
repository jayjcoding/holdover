import asyncio

import httpx
import pytest

from holdover import outbound

OURS = "http://127.0.0.1:8000"


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.8", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
     "0.0.0.0", "224.0.0.1", "::1", "::", "fe80::1%en0", "fd00::1", "::ffff:10.0.0.1",
     "64:ff9b::a00:1", "2002:a00:1::"],
)  # fmt: skip
def test_private_addresses(address):
    assert not outbound.is_public(address)


@pytest.mark.parametrize("address", ["1.1.1.1", "93.184.215.14", "2606:4700::1111"])
def test_public_addresses(address):
    assert outbound.is_public(address)


async def _get(url):
    async with outbound.client(OURS, 4) as client:
        return await client.get(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/", "http://localhost:9/", "http://[::1]:9/"])
def test_the_real_client_will_not_connect_to_them(url):
    with pytest.raises(outbound.NotAllowed):
        asyncio.run(_get(url))


def test_a_name_that_turns_private_after_being_saved_is_still_refused(monkeypatch):
    answers = iter([["93.184.215.14"], ["10.0.0.8"]])

    async def look_up(host, port):
        return next(answers)

    monkeypatch.setattr(outbound, "look_up", look_up)
    assert asyncio.run(outbound.problem_with("https://shop.example.com/hooks", OURS)) is None
    with pytest.raises(outbound.NotAllowed):
        asyncio.run(_get("https://shop.example.com/hooks"))


def test_one_private_answer_among_public_ones_is_enough_to_refuse(monkeypatch):
    async def look_up(host, port):
        return ["93.184.215.14", "192.168.0.4"]

    monkeypatch.setattr(outbound, "look_up", look_up)
    with pytest.raises(outbound.NotAllowed):
        asyncio.run(_get("https://shop.example.com/hooks"))


def test_our_own_sample_apps_are_reachable():
    async def body():
        async def hello(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nhi")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(hello, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        async with server, outbound.client(base, 4) as client:
            assert (await client.get(base)).text == "hi"

    asyncio.run(body())


@pytest.mark.parametrize(
    ("url", "words"),
    [
        ("ftp://example.com", "https://"),
        ("example.com/hooks", "https://"),
        ("https://", "https://"),
        ("https://user:pass@example.com", "password"),
        ("http://[bad", "cannot"),
        ("https://example.com:99999", "not a web address"),
        ("http://127.0.0.1:8000/in/abc", "round in circles"),
        ("http://127.0.0.1:5432", "round in circles"),
        ("http://10.1.2.3/hooks", "private network"),
        ("http://169.254.169.254/latest/meta-data", "private network"),
    ],
)
def test_problems_are_explained(url, words):
    found = asyncio.run(outbound.problem_with(url, OURS))
    assert found is not None
    assert words in found or "not a web address" in found


def test_the_worker_uses_the_guarded_client():
    from pathlib import Path

    source = Path(outbound.__file__).with_name("worker.py").read_text()
    assert "outbound.client(" in source
    assert "httpx.AsyncClient(" not in source
    assert httpx.AsyncHTTPTransport()._pool._network_backend is not None  # the name still exists
