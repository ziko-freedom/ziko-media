"""Project hygiene: separate from ZIKO, installer syntax, service paths."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_no_dependency_on_ziko() -> None:
    for path in (ROOT / "zikomedia").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "from app" not in text and "import app" not in text, path
        assert "ziko-assistant" not in text and "ZIKO_" not in text, path
    for name in ("install.sh", "deploy/ziko-media.service", "scripts/uninstall.sh"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "ziko-assistant" not in text and "ziko.service" not in text, name


@pytest.mark.parametrize("script", ["install.sh", "scripts/uninstall.sh"])
def test_shell_scripts_parse(script: str) -> None:
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    assert subprocess.run(["bash", "-n", str(ROOT / script)], check=False).returncode == 0


def test_service_matches_installer_paths() -> None:
    unit = (ROOT / "deploy/ziko-media.service").read_text(encoding="utf-8")
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    for value in ("/opt/ziko-media", "/etc/ziko-media/ziko-media.env", "/var/lib/ziko-media"):
        assert value in unit and value in installer
    assert "User=ziko-media" in unit and "ProtectSystem=strict" in unit
    assert "-m zikomedia.main" in unit


def test_service_has_the_additional_hardening() -> None:
    unit = (ROOT / "deploy/ziko-media.service").read_text(encoding="utf-8")
    for directive in ("RestrictNamespaces=true", "ProtectProc=invisible", "MemoryMax=", "TasksMax=",
                      "SystemCallFilter=~@privileged"):
        assert directive in unit, directive
