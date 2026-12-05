"""Builds and runs firmware/tools/cmd_test.cpp: the firmware's cmd and learn-reply parsers (lib/whistle_cmd)."""

import shutil
import subprocess
from pathlib import Path

import pytest

FW = Path(__file__).parents[1] / "firmware"
CXX = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")


@pytest.mark.skipif(CXX is None, reason="no C++ compiler")
def test_cmd_parsers(tmp_path):
    exe = tmp_path / "cmd_test"
    subprocess.run([CXX, "-std=gnu++11", "-Wall", "-Werror", f"-I{FW / 'lib/whistle_cmd'}", str(FW / "tools/cmd_test.cpp"),
                    "-o", str(exe)], check=True)
    out = subprocess.run([str(exe)], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stdout
