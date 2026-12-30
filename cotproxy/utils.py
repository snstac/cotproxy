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

"""COTProxy Utils."""

import argparse
import csv
import json
import logging
import os
import urllib.request
from collections.abc import Iterable, Iterator, Mapping
from configparser import ConfigParser, SectionProxy
from urllib.error import HTTPError
from urllib.parse import quote

import cotproxy

__author__ = "Greg Albrecht W2GMD <oss@undef.net>"
__copyright__ = "Copyright 2022 Greg Albrecht"
__license__ = "Apache License, Version 2.0"


class CPAPI:
    """API Wrapper class for COTProxyWeb."""

    _logger = logging.getLogger(__name__)
    if not _logger.handlers:
        _logger.setLevel(cotproxy.LOG_LEVEL)
        _console_handler = logging.StreamHandler()
        _console_handler.setLevel(cotproxy.LOG_LEVEL)
        _console_handler.setFormatter(cotproxy.LOG_FORMAT)
        _logger.addHandler(_console_handler)
        _logger.propagate = False
    logging.getLogger("asyncio").setLevel(cotproxy.LOG_LEVEL)

    def __init__(
        self, url: str, kc_file: str = cotproxy.DEFAULT_KNOWN_CRAFT_FILE
    ) -> None:
        self.url = url.rstrip("/")
        self.known_craft = read_known_craft(kc_file)
        self._logger.info("Using URL %s with Known Craft %s", self.url, kc_file)

    def request(
        self, endpoint: str, payload: Mapping[str, object], method: str | None = None
    ) -> None:
        """Send a JSON payload and release the response."""
        req = urllib.request.Request(
            f"{self.url}/{endpoint}/",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            self._logger.debug("API response: %s", response.status)

    def create_cotobject(self, payload: Mapping[str, object]) -> bool:
        uid = payload.get("cot_uid")
        if not isinstance(uid, str) or not uid:
            return False
        if self.exists("co", uid):
            return True
        try:
            self.request("co", payload)
        except OSError as exc:
            self._logger.warning("Unable to create object: %s", exc)
            return False
        return True

    def create_transform(self, payload: Mapping[str, object]) -> bool:
        try:
            self.request("tf", payload)
        except OSError as exc:
            self._logger.warning("Unable to create transform: %s", exc)
            return False
        return True

    def create_iconset(self, uuid: str, name: str) -> None:
        if not self.exists("iconset", uuid):
            self.request("iconset", {"uuid": uuid, "name": name})

    def create_icon(self, iconset_uuid: str, name: str) -> None:
        if not self.exists("icon", name):
            self.request("icon", {"iconset": iconset_uuid, "name": name})

    def exists(self, endpoint: str, pkey: str) -> bool:
        if not pkey:
            return False
        try:
            url = f"{self.url}/{endpoint}/{quote(pkey, safe='')}"
            with urllib.request.urlopen(url, timeout=10):
                return True
        except HTTPError as exc:
            if exc.code == 404:
                return False
            raise

    def seed_icons(self) -> None:
        """Seed each complete icon path once, ignoring blank or partial paths."""
        for icon in dict.fromkeys(row.get("ICON") for row in self.known_craft):
            if not icon:
                continue
            parts = [part.strip() for part in icon.split("/")]
            if len(parts) == 3 and all(parts):
                uuid, name, filename = parts
                self.create_iconset(uuid, name)
                self.create_icon(uuid, filename)

    def seed_known_craft(self) -> None:
        self.seed_icons()
        for craft in self.known_craft:
            try:
                payload = create_cp_payload(craft)
            except ValueError:
                self._logger.warning("Skipping known craft without HEX")
                continue
            uid = str(payload["cot_uid"])
            if not self.exists("tf", uid) and self.create_cotobject(payload):
                self.create_transform(payload)

    def seed_faa_reg(self, seed_all: bool = False) -> None:
        try:
            import pandas as pd
        except ImportError:
            self._logger.warning(
                "Install cotproxy[with_pandas] to seed FAA registrations"
            )
            return

        faa_main = pd.read_csv(
            "ReleasableAircraft/MASTER.TXT",
            dtype=str,
            usecols=["MODE S CODE HEX", "N-NUMBER"],
        ).fillna("")
        for _, row in faa_main.iterrows():
            code = str(row["MODE S CODE HEX"]).strip()
            number = str(row["N-NUMBER"]).strip()
            if not code or not number:
                continue
            uid = f"ICAO-{code}"
            if self.exists("co", uid):
                payload = {"uid": uid, "cot_uid": uid, "n_number": f"N{number}"}
                self.request(f"co/{uid}", payload, method="PUT")


def _decode_lines(lines: Iterable[bytes]) -> Iterator[str]:
    """Decode each physical line independently, leaving CSV quoting to csv."""
    for index, line in enumerate(lines):
        if index == 0:
            line = line.removeprefix(b"\xef\xbb\xbf")
        try:
            yield line.decode("utf-8")
        except UnicodeDecodeError:
            yield line.decode("iso-8859-1")


def read_known_craft(kc_file: str | None = None) -> list[dict[str, str]]:
    """Normalize headers and missing columns, ignoring unnamed excess cells."""
    with open(kc_file or cotproxy.DEFAULT_KNOWN_CRAFT_FILE, "rb") as csv_fd:
        return [
            {key.strip().upper(): value or "" for key, value in row.items() if key}
            for row in csv.DictReader(_decode_lines(csv_fd))
        ]


def create_cp_payload(craft: Mapping[str, str | None]) -> dict[str, object]:
    """Build the API payload without manufacturing an ICAO UID from a blank HEX."""
    fields = {
        key.lower().strip(): (value or "").strip()
        for key, value in craft.items()
        if key
    }
    code = fields.get("hex")
    if not code:
        raise ValueError("Missing known-craft HEX")
    uid = f"ICAO-{code}"
    return {
        **fields,
        "icon": fields.get("icon", "").split("/")[-1].strip(),
        "cot_type": fields.get("cot", ""),
        "uid": uid,
        "cot_uid": uid,
        "active": True,
    }


def _seed(config: SectionProxy) -> None:
    """Seed COTProxyWeb from a known-craft file."""
    kc_file = config.get("KNOWN_CRAFT") or config.get(
        "KNOWN_CRAFT_FILE", cotproxy.DEFAULT_KNOWN_CRAFT_FILE
    )
    if not os.path.isfile(kc_file):
        logging.getLogger(__name__).error("File does not exist: %s", kc_file)
        return

    cp_api = CPAPI(config.get("CPAPI_URL", cotproxy.DEFAULT_CPAPI_URL), kc_file)
    cp_api.seed_known_craft()
    if config.getboolean("SEED_FAA_REG", cotproxy.DEFAULT_SEED_FAA_REG):
        cp_api.seed_faa_reg()


def seed() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-c",
        "--CONFIG_FILE",
        dest="CONFIG_FILE",
        default="config.ini",
        type=str,
        help="Optional configuration file. Default: config.ini",
    )
    parser.add_argument(
        "-s",
        "--KNOWN_CRAFT",
        dest="KNOWN_CRAFT",
        default=None,
        type=str,
        help=f"Optional Known Craft CSV file. Default: {cotproxy.DEFAULT_KNOWN_CRAFT_FILE}",
    )
    args = parser.parse_args()
    config = ConfigParser(os.environ, interpolation=None)
    config.add_section("cotproxy")
    config.read(args.CONFIG_FILE)
    section = config["cotproxy"]
    if args.KNOWN_CRAFT:
        section["KNOWN_CRAFT"] = args.KNOWN_CRAFT
    _seed(section)
