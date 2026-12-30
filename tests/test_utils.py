"""Offline known-craft import tests."""

import json
from email.message import Message
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError

import pytest

from cotproxy.utils import CPAPI, create_cp_payload, read_known_craft, seed

SAMPLE = str(Path(__file__).with_name("data") / "known_craft.csv")


def test_sample_csv() -> None:
    rows = read_known_craft(SAMPLE)
    assert len(rows) == 4
    assert rows[0]["CALLSIGN"] == "WHITE KNITE 02"
    assert create_cp_payload(rows[0])["uid"] == "ICAO-A3DC2A"


def test_mixed_encodings_per_physical_line(tmp_path: Path) -> None:
    path = tmp_path / "mixed.csv"
    path.write_bytes(
        b"\xef\xbb\xbfhex, callsign ,icon\r\n"
        + 'AA,"Montréal, QC",\r\n'.encode()
        + b'BB,"Caf\xe9\r\n'
        + '東京",\r\nCC,Åsa\r\nDD,Test,,extra\r\n'.encode()
    )
    rows = read_known_craft(str(path))
    assert [r["CALLSIGN"] for r in rows] == [
        "Montréal, QC",
        "Café\r\n東京",
        "Åsa",
        "Test",
    ]
    assert rows[2] == {"HEX": "CC", "CALLSIGN": "Åsa", "ICON": ""}
    assert rows[3] == {"HEX": "DD", "CALLSIGN": "Test", "ICON": ""}


def test_optional_fields_and_uid_normalization() -> None:
    row = {"HEX": " AA ", "ICON": None, "COT": None}
    payload = create_cp_payload(row)
    assert payload["uid"] == payload["cot_uid"] == "ICAO-AA"
    assert payload["active"] is True
    assert payload["icon"] == payload["cot_type"] == ""
    assert row["HEX"] == " AA "
    assert create_cp_payload({"HEX": "B", "ICON": "a/b/c.png"})["icon"] == "c.png"


@pytest.mark.parametrize("row", [{}, {"HEX": " "}, {"HEX": None}])
def test_reject_missing_hex(row: dict[str, str | None]) -> None:
    with pytest.raises(ValueError, match="HEX"):
        create_cp_payload(row)


def test_seed_icons_deduplicates_and_ignores_partial_paths() -> None:
    api = CPAPI("http://example.invalid", SAMPLE)
    api.known_craft = [
        {},
        *(
            {"ICON": item}
            for item in [
                "",
                "a/b",
                "a//c",
                "a/b/c/d",
                "a/b/c",
                "a/b/c",
            ]
        ),
    ]
    with (
        patch.object(api, "create_icon") as icon,
        patch.object(api, "create_iconset") as group,
    ):
        api.seed_icons()
    group.assert_called_once_with("a", "b")
    icon.assert_called_once_with("a", "c")


def test_bad_row_does_not_stop_seeding() -> None:
    api = CPAPI("http://example.invalid", SAMPLE)
    api.known_craft = [{}, {"HEX": "A"}, {"HEX": "B"}]
    with (
        patch.object(api, "exists", return_value=False),
        patch.object(api, "create_cotobject", side_effect=[False, True]),
        patch.object(api, "create_transform") as transform,
    ):
        api.seed_known_craft()
    assert transform.call_args_list == [call(create_cp_payload({"HEX": "B"}))]


def test_seed_posts_only_missing_objects_and_transforms() -> None:
    api = CPAPI("http://example.invalid/", SAMPLE)
    api.known_craft = [{"HEX": "A", "ICON": "u/group/file.png"}]
    with (
        patch.object(api, "exists", return_value=False),
        patch("urllib.request.urlopen") as request,
    ):
        api.seed_known_craft()
    requests = [entry.args[0] for entry in request.call_args_list]
    assert [r.full_url.removeprefix(api.url) for r in requests] == [
        "/iconset/",
        "/icon/",
        "/co/",
        "/tf/",
    ]
    assert json.loads(requests[-1].data)["icon"] == "file.png"
    assert json.loads(requests[-1].data)["cot_uid"] == "ICAO-A"
    with (
        patch.object(api, "exists", return_value=True),
        patch.object(api, "request") as post,
    ):
        api.seed_known_craft()
    post.assert_not_called()


def test_exists_distinguishes_missing_from_service_error() -> None:
    api = CPAPI("http://example.invalid", SAMPLE)
    with patch("urllib.request.urlopen") as request:
        assert api.exists("tf", "A/B")
        request.assert_called_once_with("http://example.invalid/tf/A%2FB", timeout=10)
        request.side_effect = HTTPError(api.url, 404, "missing", Message(), None)
        assert not api.exists("tf", "A")
        request.side_effect = HTTPError(api.url, 503, "unavailable", Message(), None)
        with pytest.raises(HTTPError):
            api.exists("tf", "A")


def test_seed_cli_uses_selected_csv(tmp_path: Path) -> None:
    config = tmp_path / "config.ini"
    config.write_text(
        "[cotproxy]\nSEED_FAA_REG=false\nCPAPI_URL=http://example.invalid/"
    )
    with (
        patch("sys.argv", ["cotproxy-seed", "-c", str(config), "-s", SAMPLE]),
        patch("cotproxy.utils.CPAPI") as api,
    ):
        seed()
    api.assert_called_once_with("http://example.invalid/", SAMPLE)
    api.return_value.seed_known_craft.assert_called_once()
    api.return_value.seed_faa_reg.assert_not_called()
