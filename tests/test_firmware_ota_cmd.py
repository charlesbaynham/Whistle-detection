"""The firmware's `ota` cmd parser (firmware/lib/whistle_ota) built with the host compiler."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

FW = Path(__file__).resolve().parents[1] / "firmware"
CXX = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
pytestmark = pytest.mark.skipif(CXX is None, reason="no C++ compiler")

SHA = "0123456789abcdefABCDEF0123456789abcdef0123456789abcdef0123456789"
URL = "http://10.0.1.2:8000/api/device/firmware/a1b2c3d.bin"


@pytest.fixture(scope="module")
def parse(tmp_path_factory):
    exe = tmp_path_factory.mktemp("ota") / "ota_cmd_cli"
    subprocess.run([CXX, "-O1", "-std=c++17", "-Wall", "-Werror", f"-I{FW / 'lib/whistle_ota'}", f"-I{FW / 'lib/whistle_cmd'}",
                    str(FW / "tools/ota_cmd_cli.cpp"), "-o", str(exe)], check=True)

    def run(*payloads, server="10.0.1.2:8000"):
        out = subprocess.run([str(exe), server], input="\n".join(payloads) + "\n", capture_output=True, text=True,
                             check=True).stdout
        return [json.loads(line) for line in out.splitlines()]
    return run


def cmd(**over):
    d = {"cmd": "ota", "url": URL, "sha256": SHA, "size": 1048576, "rev": "a1b2c3d"}
    d.update(over)
    return json.dumps({k: v for k, v in d.items() if v is not None}, separators=(",", ":"))


def test_valid_command_roundtrips(parse):
    (r,) = parse(cmd())
    assert r == {"ota": True, "url": URL, "sha256": SHA.lower(), "size": 1048576, "rev": "a1b2c3d"}


def test_spaced_json_and_key_order(parse):
    (r,) = parse('{ "rev" : "x1", "size" : 99, "sha256" : "%s" , "url":"%s", "cmd" : "ota" }' % (SHA, URL))
    assert r["size"] == 99 and r["rev"] == "x1"


def test_other_commands_are_not_ota(parse):
    assert parse('{"cmd":"identify"}', "reboot", '{"cmd":"debug_on","url":"ota"}') == [{"ota": False}] * 3


@pytest.mark.parametrize("over,error", [
    ({"url": None}, "bad_url"),
    ({"url": "https://10.0.1.2/x.bin"}, "bad_url"),
    ({"url": "http://"}, "bad_url"),
    ({"url": "http://h/" + "a" * 200}, "bad_url"),
    ({"url": "http://10.0.1.2:8000/" + "a" * 200}, "bad_url"),
    ({"url": "http://evil.example/api/device/firmware/x.bin"}, "bad_url"),
    ({"url": "http://10.0.1.2:80000/x.bin"}, "bad_url"),
    ({"url": "http://10.0.1.2:8000@evil.example/x.bin"}, "bad_url"),
    ({"url": "http://10.0.1.2:8000"}, "bad_url"),
    ({"url": "//evil.example/x.bin"}, "bad_url"),
    ({"url": "api/device/firmware/x.bin"}, "bad_url"),
    ({"sha256": None}, "bad_sha256"),
    ({"sha256": SHA[:-1]}, "bad_sha256"),
    ({"sha256": SHA + "00"}, "bad_sha256"),
    ({"sha256": "g" + SHA[1:]}, "bad_sha256"),
    ({"size": None}, "bad_size"),
    ({"size": 0}, "bad_size"),
    ({"size": "12"}, "bad_size"),
    ({"size": -5}, "bad_size"),
    ({"size": 2 ** 32}, "bad_size"),
    ({"size": 0x1F0001}, "bad_size"),
    ({"rev": None}, "bad_rev"),
    ({"rev": ""}, "bad_rev"),
    ({"rev": "a b"}, "bad_rev"),
    ({"rev": "x" * 33}, "bad_rev"),
])
def test_rejected(parse, over, error):
    (r,) = parse(cmd(**over))
    assert r == {"ota": True, "error": error}


PATH = "/api/device/firmware/a1b2c3d.bin"


@pytest.mark.parametrize("server", ["10.0.1.2:8000", "http://10.0.1.2:8000", "http://10.0.1.2:8000/", "http://10.0.1.2:8000/ui"])
def test_path_resolves_against_the_server(parse, server):
    (r,) = parse(cmd(url=PATH), server=server)
    assert r["url"] == "http://10.0.1.2:8000" + PATH


def test_absolute_url_must_name_the_server(parse):
    assert parse(cmd(url=URL), server="http://10.0.1.2:8000")[0]["url"] == URL
    assert parse(cmd(url=URL), server="10.0.1.3:8000") == [{"ota": True, "error": "bad_url"}]
    assert parse(cmd(url=URL), server="10.0.1.2") == [{"ota": True, "error": "bad_url"}]


def test_host_compares_case_insensitively(parse):
    (r,) = parse(cmd(url="http://Whistle.local:8000" + PATH), server="whistle.local:8000")
    assert r["url"] == "http://whistle.local:8000" + PATH


def test_no_server_or_https_server(parse):
    assert parse(cmd(url=PATH), server="") == [{"ota": True, "error": "no_server"}]
    assert parse(cmd(url=PATH), server="https://10.0.1.2") == [{"ota": True, "error": "bad_url"}]
