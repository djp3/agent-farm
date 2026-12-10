from pathlib import Path


def test_readme_documents_linux_deb_and_focus_limitations():
    readme = Path("README.md").read_text()
    assert "Ubuntu 24.04" in readme and "Linux Mint 22.3" in readme
    assert "agent-farm_<VERSION>_amd64.deb" in readme
    assert "best-effort" in readme and "Wayland" in readme


def test_development_docs_name_linux_paths_and_build_command():
    docs = Path("DEVELOPMENT.md").read_text()
    assert "$XDG_CONFIG_HOME/agent-farm" in docs
    assert "$XDG_STATE_HOME/agent-farm" in docs
    assert "scripts/build_deb.sh" in docs
    assert "VTE" in docs and "PyGObject" in docs
