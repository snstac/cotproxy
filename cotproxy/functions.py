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

"""COTProxy Functions."""

import asyncio
import platform
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from configparser import SectionProxy

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import DefusedXMLParser
from pytak.classes import CLITool, Worker

import cotproxy

__author__ = "Greg Albrecht W2GMD <oss@undef.net>"
__copyright__ = "Copyright 2022 Greg Albrecht"
__license__ = "Apache License, Version 2.0"


MAX_XML_BYTES = 64 * 1024
MAX_XML_DEPTH = 32
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def create_tasks(config: SectionProxy, clitool: CLITool) -> set[Worker]:
    """Connect the listener and transform worker to PyTAK's TX queue."""
    tf_queue: asyncio.Queue[ET.Element] = asyncio.Queue(clitool.max_in_queue)
    return {
        cotproxy.NetWorker(tf_queue, config),
        cotproxy.COTProxyWorker(clitool.tx_queue, config, tf_queue),
    }


class _BoundedTree(ET.TreeBuilder):
    """Stop on the start tag, before allocating an over-depth subtree."""

    def __init__(self, multi: bool) -> None:
        super().__init__()
        self.depth = -1 if multi else 0  # Exclude the synthetic batch root.

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        self.depth += 1
        if self.depth > MAX_XML_DEPTH:
            raise ET.ParseError("CoT nesting limit exceeded")
        return super().start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        self.depth -= 1
        return super().end(tag)


def _parse(msg: str | bytes, *, multi: bool) -> ET.Element:
    if not isinstance(msg, (str, bytes)) or not msg or len(msg) > MAX_XML_BYTES:
        raise ET.ParseError("Invalid CoT input or size")
    try:
        raw = msg.encode() if isinstance(msg, str) else msg
        if len(raw) > MAX_XML_BYTES:
            raise ET.ParseError("CoT size limit exceeded")
        # A TCP frame can include line separators after the previous closing tag.
        text = raw.decode("utf-8-sig").lstrip(" \t\r\n")
        parser = DefusedXMLParser(
            target=_BoundedTree(multi),
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
        if multi:
            # Keep the declaration at the document start for Expat to validate.
            if text.startswith("<?xml"):
                declaration, end, text = text.partition("?>")
                parser.feed(declaration + end)
            parser.feed("<root>")
        parser.feed(text)
        if multi:
            parser.feed("</root>")
        return parser.close()
    except (DefusedXmlException, UnicodeError, LookupError) as exc:
        raise ET.ParseError("Unsafe or invalid CoT XML") from exc


def parse_cot(msg: str | bytes) -> ET.Element:
    """Parse one bounded UTF-8 event; reject other document types."""
    event = _parse(msg, multi=False)
    if event.tag != "event":
        raise ET.ParseError("Expected a CoT event")
    return event


def parse_cot_multi(msg: str | bytes) -> ET.Element:
    """Validate a complete batch before returning its iterable root."""
    root = _parse(msg, multi=True)
    if not len(root) or (root.text or "").strip():
        raise ET.ParseError("Expected CoT events")
    for event in root:
        if event.tag != "event" or (event.tail or "").strip():
            raise ET.ParseError("Invalid CoT batch")
    return root


def get_callsign(msg: ET.Element) -> str | None:
    """Prefer the detail callsign, then the contact callsign."""
    for path in ("detail", "detail/contact"):
        node = msg.find(path)
        if node is not None and (value := field(node.get("callsign"))):
            return value
    return None


def _child(parent: ET.Element, tag: str) -> ET.Element:
    child = parent.find(tag)
    return child if child is not None else ET.SubElement(parent, tag)


def field(value: object) -> str | None:
    """Keep API strings that are non-blank and serializable as XML 1.0."""
    if isinstance(value, str) and value.strip() and not _INVALID_XML.search(value):
        return value
    return None


def transform_cot(original: ET.Element, transform: Mapping[str, object]) -> ET.Element:
    """Apply a matching rule in place. cot_uid identifies, not renames, the event."""
    changed = False
    if callsign := field(transform.get("callsign")):
        detail = _child(original, "detail")
        detail.set("callsign", callsign)
        _child(detail, "contact").set("callsign", callsign)
        changed = True

    if cot_type := field(transform.get("cot_type")):
        original.set("type", cot_type)
        changed = True
    if remark := field(transform.get("remark")):
        original.set("remark", remark)
        changed = True
    if remarks := field(transform.get("remarks")):
        _child(_child(original, "detail"), "remarks").text = remarks
        changed = True
    if icon := field(transform.get("icon")):
        _child(_child(original, "detail"), "usericon").set("iconsetpath", icon)
        changed = True

    video = transform.get("video")
    if isinstance(video, dict) and (url := field(video.get("url"))):
        _child(original, "__video").set("url", url)
        changed = True

    marker = _child(original, "_cotproxy_")
    marker.set("tfd", str(changed))
    marker.set("node", platform.node())
    return original
