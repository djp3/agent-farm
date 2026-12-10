import apppaths


def test_frozen_linux_paths_follow_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", True)
    monkeypatch.setattr(apppaths.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    assert apppaths.data_dir() == tmp_path / "cfg" / "agent-farm"
    assert apppaths.log_dir() == tmp_path / "state" / "agent-farm"


def test_frozen_linux_paths_use_defaults_for_relative_xdg_values(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", True)
    monkeypatch.setattr(apppaths.sys, "platform", "linux")
    monkeypatch.setattr(apppaths.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-config")
    monkeypatch.setenv("XDG_STATE_HOME", "relative-state")

    assert apppaths.data_dir() == tmp_path / ".config" / "agent-farm"
    assert apppaths.log_dir() == tmp_path / ".local" / "state" / "agent-farm"


def test_checkout_paths_stay_next_to_code(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", False)
    monkeypatch.setattr(apppaths, "CODE_DIR", tmp_path)
    assert apppaths.data_dir() == tmp_path
    assert apppaths.log_dir() == tmp_path / "logs"


def test_frozen_macos_paths_are_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(apppaths, "FROZEN", True)
    monkeypatch.setattr(apppaths.sys, "platform", "darwin")
    monkeypatch.setattr(apppaths.Path, "home", lambda: tmp_path)
    assert apppaths.data_dir() == tmp_path / "Library" / "Application Support" / "agent-farm"
    assert apppaths.log_dir() == tmp_path / "Library" / "Logs" / "agent-farm"
