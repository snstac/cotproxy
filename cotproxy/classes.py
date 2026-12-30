#
# Copyright 2022 Greg Albrecht <oss@undef.net>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Author:: Greg Albrecht W2GMD <oss@undef.net>
#

"""COTProxy Class Definitions."""

from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from configparser import SectionProxy
from multiprocessing.queues import Queue as ProcessQueue
from urllib.parse import quote, urlsplit

import aiohttp
from pytak.classes import QueueWorker, Worker
from pytak.functions import parse_url

from . import constants
from .functions import (
    MAX_XML_BYTES,
    field,
    get_callsign,
    parse_cot,
    parse_cot_multi,
    transform_cot,
)

__author__ = "Greg Albrecht W2GMD <oss@undef.net>"
__copyright__ = "Copyright 2022 Greg Albrecht"
__license__ = "Apache License, Version 2.0"


logger = logging.getLogger(__name__)


class NetListener(asyncio.DatagramProtocol):
    """Validate each complete datagram before enqueueing its events."""

    def __init__(self, queue: asyncio.Queue[ET.Element], ready: asyncio.Event) -> None:
        self.queue = queue
        self.ready = ready
        self.closed = asyncio.Event()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.ready.set()

    def connection_lost(self, exc: Exception | None) -> None:
        self.ready.clear()
        self.closed.set()
        if exc is not None:
            logger.warning("UDP listener disconnected: %s", exc)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.handle_data(data)

    def handle_data(self, data: str | bytes) -> None:
        try:
            for event in parse_cot_multi(data):
                self.queue.put_nowait(event)
        except ET.ParseError:
            logger.debug("Discarding invalid CoT datagram")
        except asyncio.QueueFull:
            logger.debug("Ingress queue full; dropping remaining UDP events")


class NetWorker(Worker):
    """Receive bounded XML frames and queue parsed events on both transports."""

    def __init__(self, queue: asyncio.Queue[ET.Element], config: SectionProxy) -> None:
        super().__init__(queue, config)
        self.ingress = queue

    async def run(self, number_of_iterations: int = -1) -> None:
        listen_url = self.config.get("LISTEN_URL", constants.DEFAULT_LISTEN_URL).strip()
        host, port = parse_url(listen_url)
        match urlsplit(listen_url).scheme:
            case "tcp":
                await self.start_tcp_listener(host, port)
            case "udp":
                await self.start_udp_listener(host, port)
            case _:
                raise ValueError("LISTEN_URL must use tcp or udp")

    async def handle_data(self, data: bytes) -> None:
        try:
            event = parse_cot(data)
        except ET.ParseError:
            logger.debug("Discarding invalid TCP event")
            return
        await self.ingress.put(event)

    async def handle_rx(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Read through each closing tag; close on EOF or a lost frame boundary."""
        try:
            while True:
                await self.handle_data(await reader.readuntil(b"</event>"))
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            ConnectionError,
        ):
            logger.debug("TCP stream ended or exceeded frame limit")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def start_udp_listener(self, host: str, port: int) -> None:
        transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: NetListener(self.ingress, asyncio.Event()), local_addr=(host, port)
        )
        try:
            await protocol.closed.wait()
        finally:
            transport.close()

    async def start_tcp_listener(self, host: str, port: int) -> None:
        def connected(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            clients.create_task(self.handle_rx(reader, writer))

        server = await asyncio.start_server(
            connected, host, port, limit=MAX_XML_BYTES, start_serving=False
        )
        # Cancel blocked clients before Server.__aexit__ waits for them on 3.12+.
        async with server, asyncio.TaskGroup() as clients:
            await server.start_serving()
            try:
                await asyncio.Future[None]()
            finally:
                server.close()


class COTProxyWorker(QueueWorker):
    """Resolve each UID and emit at most one serialized event to PyTAK."""

    config: SectionProxy

    def __init__(
        self,
        queue: asyncio.Queue[bytes] | ProcessQueue[bytes],
        config: SectionProxy,
        tf_queue: asyncio.Queue[ET.Element],
    ) -> None:
        super().__init__(queue, config)
        self.config = config
        self.tf_queue = tf_queue
        self.session: aiohttp.ClientSession | None = None

    @property
    def client(self) -> aiohttp.ClientSession:
        if self.session is None:
            raise RuntimeError("COTProxyWorker is not running")
        return self.session

    async def run(self, number_of_iterations: int = -1) -> None:
        url = self.config.get("CPAPI_URL", constants.DEFAULT_CPAPI_URL)
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(url, timeout=timeout) as session:
            self.session = session
            try:
                while number_of_iterations != 0:
                    await self.read_queue()
                    number_of_iterations -= 1
                    await asyncio.sleep(0)
            finally:
                self.session = None

    async def read_queue(self, use_proxy: bool = True) -> None:
        event = await self.tf_queue.get()
        try:
            await self.handle_data(event, use_proxy)
        finally:
            self.tf_queue.task_done()

    async def create_co_and_tf(self, event: ET.Element) -> None:
        """Auto-add a missing object, and a rule only when a callsign exists."""
        uid = field(event.get("uid"))
        if not uid or not self.config.getboolean(
            "AUTO_ADD", constants.DEFAULT_AUTO_ADD
        ):
            return

        async with self.client.post("/co/", json={"uid": uid}) as response:
            response.raise_for_status()

        if callsign := get_callsign(event):
            payload = {
                "cot_uid": uid,
                "cot_type": event.get("type"),
                "callsign": callsign,
                "remarks": event.findtext("detail/remarks"),
            }
            async with self.client.post("/tf/", json=payload) as response:
                response.raise_for_status()

    async def transform_event(
        self, event: ET.Element, transform: Mapping[str, object]
    ) -> None:
        if transform.get("active") is not True:
            await self.pass_all(event)
            return
        rule = dict(transform)
        if icon := field(rule.get("icon")):
            rule["icon"] = await self.get_icon(icon)
        transform_cot(event, rule)
        await self.put_queue(ET.tostring(event))

    async def _lookup(self, endpoint: str, key: str) -> tuple[int, dict[str, object]]:
        async with self.client.get(f"/{endpoint}/{quote(key, safe='')}") as response:
            data = await response.json() if response.status == 200 else None
            return response.status, data if isinstance(data, dict) else {}

    async def get_icon(self, icon: str) -> str | None:
        _, data = await self._lookup("icon", icon)
        if iconset := field(data.get("iconset")):
            _, metadata = await self._lookup("iconset", iconset)
            if name := field(metadata.get("name")):
                return f"{iconset}/{name}/{icon}"
        return None

    async def handle_data(
        self, data: ET.Element | bytes, use_proxy: bool = True
    ) -> None:
        if isinstance(data, bytes):
            try:
                data = parse_cot(data)
            except ET.ParseError:
                return
        if not isinstance(data, ET.Element) or data.tag != "event":
            return
        uid = field(data.get("uid"))
        if not uid:
            return

        if use_proxy:
            try:
                status, rule = await self._lookup("tf", uid)
                if status == 200:
                    await self.transform_event(data, rule)
                    return
                if status == 404:
                    await self.create_co_and_tf(data)
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                logger.warning("Proxy lookup failed: %s", exc)
        await self.pass_all(data)

    async def pass_all(self, event: ET.Element) -> None:
        if self.config.getboolean("PASS_ALL", constants.DEFAULT_PASS_ALL):
            await self.put_queue(ET.tostring(event))
