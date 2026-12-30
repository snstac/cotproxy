"""Exercise real PyTAK queues and workers without opening network sockets."""

import asyncio
import xml.etree.ElementTree as ET
from configparser import ConfigParser, SectionProxy
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp
import pytest
from pytak.classes import CLITool

from cotproxy import (
    COTProxyWorker,
    NetListener,
    NetWorker,
    create_tasks,
    get_callsign,
    parse_cot,
)
from cotproxy.functions import MAX_XML_BYTES


@pytest.fixture
def config() -> SectionProxy:
    parser = ConfigParser()
    parser["cotproxy"] = {"MAX_IN_QUEUE": "2", "PASS_ALL": "true"}
    return parser["cotproxy"]


@pytest.fixture
def tx() -> asyncio.Queue[bytes]:
    return asyncio.Queue()


@pytest.fixture
def worker(config: SectionProxy, tx: asyncio.Queue[bytes]) -> COTProxyWorker:
    return COTProxyWorker(tx, config, asyncio.Queue())


def response(status: int, data: object = None) -> MagicMock:
    result = MagicMock()
    result.__aenter__.return_value = result
    result.status = status
    result.json = AsyncMock(return_value=data)
    return result


async def test_worker_wiring_and_pass_through(
    config: SectionProxy, tx: asyncio.Queue[bytes]
) -> None:
    cli = CLITool(config, tx_queue=tx)
    workers = create_tasks(config, cli)
    assert len(workers) == 2
    net = next(w for w in workers if isinstance(w, NetWorker))
    proxy = next(w for w in workers if isinstance(w, COTProxyWorker))
    assert net.queue is proxy.tf_queue
    assert proxy.tf_queue.maxsize == 2
    assert proxy.queue is tx
    await net.handle_data(b'<event uid="a"/>')
    await proxy.read_queue(use_proxy=False)
    await asyncio.wait_for(proxy.tf_queue.join(), 1)
    assert parse_cot(tx.get_nowait()).attrib == {"uid": "a"}
    assert tx.empty()


def test_datagram_lifecycle_and_batch() -> None:
    queue: asyncio.Queue[ET.Element] = asyncio.Queue(2)
    ready = asyncio.Event()
    listener = NetListener(queue, ready)
    listener.connection_made(MagicMock())
    assert ready.is_set()
    listener.datagram_received(
        b'<?xml version="1.0"?>\n<event uid="x">\n<detail/>\n</event><event uid="y"/>',
        ("127.0.0.1", 8087),
    )
    listener.handle_data('<event uid="dropped"/>')
    assert [queue.get_nowait().get("uid") for _ in range(2)] == ["x", "y"]
    listener.connection_lost(None)
    assert not ready.is_set()
    assert listener.closed.is_set()


@pytest.mark.parametrize(
    "data",
    [
        b"\xff",
        b"<event/><event>",
        b"<event/><other/>",
        b"<!DOCTYPE event><event/>",
        b" " * MAX_XML_BYTES + b"<event/>",
    ],
)
def test_reject_whole_invalid_datagram_then_recover(data: bytes) -> None:
    queue: asyncio.Queue[ET.Element] = asyncio.Queue()
    listener = NetListener(queue, asyncio.Event())
    listener.datagram_received(data, ("127.0.0.1", 8087))
    assert queue.empty()
    listener.handle_data('<event uid="ok"/>')
    assert queue.get_nowait().get("uid") == "ok"


async def test_tcp_fragmentation_bad_frame_and_partial_eof(
    config: SectionProxy,
) -> None:
    net = NetWorker(asyncio.Queue(), config)
    reader = asyncio.StreamReader()
    writer = MagicMock(spec=asyncio.StreamWriter)
    reader.feed_data(b'<event uid="x">\n<det')
    task = asyncio.create_task(net.handle_rx(reader, writer))
    await asyncio.sleep(0)
    assert net.ingress.empty()
    reader.feed_data(
        b'ail/></event><event><bad></event>\r\n<?xml version="1.0"?><event uid="y"></event><event'
    )
    reader.feed_eof()
    await asyncio.wait_for(task, 1)
    assert [net.ingress.get_nowait().get("uid") for _ in range(2)] == ["x", "y"]
    assert net.ingress.empty()
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


async def test_tcp_overrun_closes_stream(config: SectionProxy) -> None:
    net = NetWorker(asyncio.Queue(), config)
    reader = asyncio.StreamReader(limit=MAX_XML_BYTES)
    writer = MagicMock(spec=asyncio.StreamWriter)
    reader.feed_data(b"x" * (MAX_XML_BYTES + 16))
    await asyncio.wait_for(net.handle_rx(reader, writer), 1)
    assert net.ingress.empty()
    writer.wait_closed.assert_awaited_once()


async def test_tcp_cancel_during_backpressure(config: SectionProxy) -> None:
    net = NetWorker(asyncio.Queue(1), config)
    reader = asyncio.StreamReader()
    writer = MagicMock(spec=asyncio.StreamWriter)
    reader.feed_data(b'<event uid="1"></event><event uid="2"></event>')
    task = asyncio.create_task(net.handle_rx(reader, writer))
    await asyncio.sleep(0)
    assert net.ingress.full()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    writer.wait_closed.assert_awaited_once()


async def test_tcp_shutdown_cancels_idle_client_before_waiting(
    config: SectionProxy,
) -> None:
    config["LISTEN_URL"] = "tcp://127.0.0.1:8087"
    net = NetWorker(asyncio.Queue(), config)
    server = MagicMock(spec=asyncio.Server)
    writer = MagicMock(spec=asyncio.StreamWriter)

    async def check_closed(*args: object) -> None:
        writer.wait_closed.assert_awaited_once()

    server.__aexit__.side_effect = check_closed
    with patch("asyncio.start_server", return_value=server) as start:
        task = asyncio.create_task(net.run())
        await asyncio.sleep(0)
        assert start.call_args.kwargs["limit"] == MAX_XML_BYTES
        server.start_serving.assert_awaited_once()
        connected = start.call_args.args[0]
        connected(asyncio.StreamReader(), writer)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    server.close.assert_called_once()
    server.__aexit__.assert_awaited_once()


async def test_udp_cancellation_closes_transport(config: SectionProxy) -> None:
    net = NetWorker(asyncio.Queue(), config)
    transport = MagicMock()
    protocol = NetListener(net.ingress, asyncio.Event())
    loop = asyncio.get_running_loop()
    with patch.object(
        loop, "create_datagram_endpoint", return_value=(transport, protocol)
    ) as endpoint:
        task = asyncio.create_task(net.run())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert endpoint.call_args.kwargs["local_addr"] == ("0.0.0.0", 8087)
    transport.close.assert_called_once()


@pytest.mark.parametrize(
    "data", [b"<event/>", b'<event uid=" "/>', b"<event", b"<other/>"]
)
async def test_invalid_events_never_reach_api_or_tx(
    worker: COTProxyWorker, tx: asyncio.Queue[bytes], data: bytes
) -> None:
    await worker.handle_data(data)
    assert tx.empty()


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("status", "data"),
    [
        (404, None),
        (500, None),
        (200, None),
        (200, []),
        (200, {"active": False}),
        (200, {"active": "false"}),
    ],
)
async def test_pass_all_controls_untransformed_events(
    worker: COTProxyWorker,
    tx: asyncio.Queue[bytes],
    enabled: bool,
    status: int,
    data: object,
) -> None:
    worker.config["PASS_ALL"] = str(enabled)
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get.return_value = response(status, data)
    worker.session = session
    await worker.handle_data(b'<event uid="a/b?c"/>')
    session.get.assert_called_once_with("/tf/a%2Fb%3Fc")
    session.post.assert_not_called()
    if enabled:
        assert parse_cot(tx.get_nowait()).attrib == {"uid": "a/b?c"}
    assert tx.empty()


@pytest.mark.parametrize("enabled", [True, False])
async def test_transform_exactly_once(
    worker: COTProxyWorker, tx: asyncio.Queue[bytes], enabled: bool
) -> None:
    worker.config["PASS_ALL"] = str(enabled)
    rule = {"active": True, "callsign": "ABC", "icon": "a.png"}
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get.side_effect = [
        response(200, rule),
        response(200, {"iconset": "g"}),
        response(200, {"name": "Group"}),
    ]
    worker.session = session
    await worker.handle_data(b'<event uid="x"/>')
    event = parse_cot(tx.get_nowait())
    assert get_callsign(event) == "ABC"
    assert event.findall("detail/usericon")[0].get("iconsetpath") == "g/Group/a.png"
    assert session.get.call_args_list == [
        call("/tf/x"),
        call("/icon/a.png"),
        call("/iconset/g"),
    ]
    assert rule["icon"] == "a.png"
    assert tx.empty()


@pytest.mark.parametrize("missing", [None, {}, {"iconset": None}, {"iconset": "g"}])
async def test_missing_icon_does_not_lose_callsign(
    worker: COTProxyWorker, tx: asyncio.Queue[bytes], missing: object
) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get.side_effect = [response(200, missing), response(404)]
    worker.session = session
    await worker.transform_event(
        parse_cot('<event uid="x"/>'),
        {"active": True, "icon": "file", "callsign": "ABC"},
    )
    event = parse_cot(tx.get_nowait())
    assert get_callsign(event) == "ABC"
    assert event.find("detail/usericon") is None


async def test_auto_add_with_optional_detail(worker: COTProxyWorker) -> None:
    worker.config["AUTO_ADD"] = "true"
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get.return_value = response(404)
    session.post.return_value = response(201)
    worker.session = session
    await worker.handle_data(b'<event uid="a"/>')
    await worker.handle_data(
        b'<event uid="b"><detail callsign="B"><remarks>note</remarks></detail></event>'
    )
    assert session.post.call_args_list == [
        call("/co/", json={"uid": "a"}),
        call("/co/", json={"uid": "b"}),
        call(
            "/tf/",
            json={"cot_uid": "b", "cot_type": None, "callsign": "B", "remarks": "note"},
        ),
    ]


async def test_run_recovers_and_releases_session(
    worker: COTProxyWorker, tx: asyncio.Queue[bytes]
) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get.side_effect = [
        TimeoutError(),
        aiohttp.ClientConnectionError(),
        response(404),
    ]
    for uid in "abc":
        worker.tf_queue.put_nowait(parse_cot(f'<event uid="{uid}"/>'))
    with patch("cotproxy.classes.aiohttp.ClientSession") as client:
        client.return_value.__aenter__.return_value = session
        await asyncio.wait_for(worker.run(3), 1)
    await asyncio.wait_for(worker.tf_queue.join(), 1)
    assert [parse_cot(tx.get_nowait()).get("uid") for _ in range(3)] == list("abc")
    client.return_value.__aexit__.assert_awaited_once()
    assert worker.session is None


async def test_cancelling_queued_work_balances_join_and_closes_session(
    worker: COTProxyWorker,
) -> None:
    started = asyncio.Event()

    async def blocked(*args: object) -> None:
        started.set()
        await asyncio.Event().wait()

    worker.tf_queue.put_nowait(parse_cot('<event uid="a"/>'))
    with patch.object(worker, "handle_data", side_effect=blocked):
        task = asyncio.create_task(worker.run())
        await asyncio.wait_for(started.wait(), 1)
        session = worker.client
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.wait_for(worker.tf_queue.join(), 1)
    assert session.closed
    assert worker.session is None
