"""Bounded CoT parsing and transform semantics."""

import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

import pytest

from cotproxy import get_callsign, parse_cot, parse_cot_multi, transform_cot
from cotproxy.functions import MAX_XML_BYTES, MAX_XML_DEPTH

Parser = Callable[[str | bytes], ET.Element]


def test_real_event() -> None:
    sample = Path(__file__).with_name("sample.xml").read_bytes()
    for event in (parse_cot(sample), parse_cot_multi(sample)[0]):
        assert event.get("uid") == "MMSI-993692001"
        assert get_callsign(event) == "AtoN SF"


@pytest.mark.parametrize("parse", [parse_cot, parse_cot_multi])
@pytest.mark.parametrize(
    "data",
    [
        "",
        "   ",
        "<event>",
        "<event><point></event>",
        "<event/>junk",
        "<other/>",
        b"<event>\xff</event>",
        b"\x00<event/>",
        "<?xml version='1.0'?><event",
        "<!DOCTYPE event><event/>",
        '<!DOCTYPE event [<!ENTITY label "test">]><event>&label;</event>',
        '<!DOCTYPE event SYSTEM "https://example.invalid/cot.dtd"><event/>',
    ],
)
def test_reject_bad_input(parse: Parser, data: str | bytes) -> None:
    with pytest.raises(ET.ParseError):
        parse(data)


@pytest.mark.parametrize("parse", [parse_cot, parse_cot_multi])
def test_size_is_a_byte_limit(parse: Parser) -> None:
    full = "<event/>" + " " * (MAX_XML_BYTES - len("<event/>"))
    parse(full)
    with pytest.raises(ET.ParseError):
        parse(full.encode() + b" ")
    with pytest.raises(ET.ParseError):
        parse("<event>" + "é" * (MAX_XML_BYTES // 2) + "</event>")


@pytest.mark.parametrize("parse", [parse_cot, parse_cot_multi])
def test_event_depth_limit_excludes_batch_wrapper(parse: Parser) -> None:
    def nested(levels: int) -> str:
        return "<event>" + "<x>" * levels + "</x>" * levels + "</event>"

    parse(nested(MAX_XML_DEPTH - 1))
    with pytest.raises(ET.ParseError, match="nesting"):
        parse(nested(MAX_XML_DEPTH))


def test_only_multi_accepts_adjacent_events() -> None:
    data = '<?xml version="1.0"?>\n<event uid="x"/>\n<event uid="y"/>'
    assert [e.get("uid") for e in parse_cot_multi(data)] == ["x", "y"]
    with pytest.raises(ET.ParseError):
        parse_cot(data)


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("", None),
        ("<detail/>", None),
        ("<detail><contact/></detail>", None),
        ('<detail callsign="a"/>', "a"),
        ('<detail callsign="a"><contact callsign="b"/></detail>', "a"),
        ('<detail callsign=""><contact callsign="b"/></detail>', "b"),
    ],
)
def test_get_callsign(detail: str, expected: str | None) -> None:
    assert get_callsign(parse_cot(f"<event>{detail}</event>")) == expected


def test_invalid_api_text_cannot_corrupt_output() -> None:
    event = parse_cot('<event uid="a"/>')
    transform_cot(event, {"callsign": "A\x00", "remarks": "\ud800", "cot_type": "a-f"})
    forwarded = parse_cot(ET.tostring(event))
    assert forwarded.get("type") == "a-f"
    assert forwarded.find("detail") is None


def test_apply_twice_keeps_identity_and_updates_single_nodes() -> None:
    event = parse_cot('<event uid="a"><point/></event>')
    rule = {
        "cot_uid": "lookup",
        "cot_type": "a-f",
        "callsign": "Rescue & Air",
        "video": {"url": "rtsp://example.invalid/feed"},
        "icon": "u/group/one",
        "remark": "legacy",
        "remarks": "Hello",
    }
    assert transform_cot(event, rule) is event
    transform_cot(event, {**rule, "icon": "u/group/two"})
    assert event.attrib == {"uid": "a", "type": "a-f", "remark": "legacy"}
    assert event.find("point") is not None
    assert get_callsign(parse_cot(ET.tostring(event))) == "Rescue & Air"
    assert event.findall("detail/contact")[0].get("callsign") == "Rescue & Air"
    assert event.findtext("detail/remarks") == "Hello"
    assert [i.get("iconsetpath") for i in event.findall("detail/usericon")] == [
        "u/group/two"
    ]
    assert [v.get("url") for v in event.findall("__video")] == [
        "rtsp://example.invalid/feed"
    ]
    assert [m.get("tfd") for m in event.findall("_cotproxy_")] == ["True"]


@pytest.mark.parametrize(
    "video", [None, {}, {"url": None}, {"url": 3}, "not a mapping"]
)
def test_no_null_attributes(video: object) -> None:
    event = parse_cot('<event type="a" uid="x"/>')
    transform_cot(
        event, {"callsign": None, "cot_type": None, "icon": None, "video": video}
    )
    assert event.get("type") == "a"
    assert event.find("detail") is None
    assert event.find("__video") is None
    assert parse_cot(ET.tostring(event)).findall("_cotproxy_")[0].get("tfd") == "False"
