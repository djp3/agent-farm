import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Debian package tests require Linux")

@pytest.fixture(scope="session")
def built_deb(tmp_path_factory):
    output = tmp_path_factory.mktemp("deb")
    subprocess.run(["scripts/build_deb.sh", "--output-dir", str(output)], check=True)
    packages = list(output.glob("agent-farm_*_amd64.deb"))
    assert len(packages) == 1
    return packages[0]


def test_deb_contains_launcher_host_core_and_runtime_dependencies(built_deb):
    fields = subprocess.run(
        ["dpkg-deb", "-f", str(built_deb), "Package", "Version", "Architecture", "Depends", "Recommends"],
        capture_output=True, text=True, check=True,
    ).stdout
    contents = subprocess.run(
        ["dpkg-deb", "-c", str(built_deb)],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "agent-farm" in fields
    assert "amd64" in fields
    assert "python3-gi" in fields
    assert "gir1.2-vte-3.91" in fields
    assert "x11-utils" in fields
    assert "curl" in fields and "Recommends: git, libsecret-tools" in fields
    assert "./usr/lib/agent-farm/core/agent-farm-core" in contents
    assert "./usr/lib/agent-farm/VERSION" in contents
    assert "./usr/lib/agent-farm/linux/agent_farm.py" in contents
    assert "./usr/share/applications/net.djp3.agent-farm.desktop" in contents
    assert "./usr/share/icons/hicolor/512x512/apps/agent-farm.png" in contents
    assert "./usr/share/doc/agent-farm/copyright" in contents
    assert "./usr/share/doc/agent-farm/NOTICE-noto-emoji.txt" in contents


def test_deb_version_and_desktop_entry_use_repository_version(built_deb, tmp_path):
    with open("VERSION", encoding="utf-8") as version_file:
        version = version_file.read().strip()
    package_version = subprocess.run(
        ["dpkg-deb", "-f", str(built_deb), "Version"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert package_version == version
    subprocess.run(["dpkg-deb", "-x", str(built_deb), str(tmp_path)], check=True)
    entry = (tmp_path / "usr/share/applications/net.djp3.agent-farm.desktop").read_text()
    assert "Exec=/usr/bin/python3 /usr/lib/agent-farm/linux/agent_farm.py" in entry


def test_installed_core_starts_from_its_packaged_onedir_tree(built_deb, tmp_path):
    subprocess.run(["dpkg-deb", "-x", str(built_deb), str(tmp_path)], check=True)
    core = tmp_path / "usr/lib/agent-farm/core/agent-farm-core"
    run = subprocess.run([str(core), "--help"], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert "usage: agent-farm-core" in run.stdout
