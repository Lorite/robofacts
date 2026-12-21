"""A build of the package warns about nothing and still ships every data file (0.1.5).

With include_package_data=True, setuptools read the manifest too and warned once per data
folder that Python could import it although it is not in `packages`: "Package would be
ignored" for robofacts.preflight.checks, robofacts.tools and 9 other folders (setuptools 84,
2026-12-21). package_data lists every file, so the setting is False now. This test builds the
package from a copy of its folder and reads what setuptools printed.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]


def test_the_build_has_no_package_data_warning_and_ships_the_data_files(tmp_path):
    pytest.importorskip("setuptools")
    source = tmp_path / "src"
    shutil.copytree(PACKAGE, source, ignore=shutil.ignore_patterns(
        "__pycache__", "*.egg-info", "build", "dist", "test"))
    out = subprocess.run([sys.executable, "setup.py", "egg_info", "--egg-base", str(tmp_path),
                          "build_py", "--build-lib", str(tmp_path / "lib")],
                         cwd=source, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    printed = out.stdout + out.stderr
    assert "Package would be ignored" not in printed, printed[printed.find("Package would"):][:600]
    built = tmp_path / "lib" / "robofacts"
    for data in ("preflight/checks/disk_space.sh", "preflight/lib/common.sh", "preflight/README.md",
                 "tools/estop.sh", "ui/templates", "ui/static", "lint_pytest.ini",
                 "skeleton/experiment/config/runner.yaml", "skeleton/project/trials.yaml"):
        assert (built / data).exists(), f"{data} is missing from the build"
