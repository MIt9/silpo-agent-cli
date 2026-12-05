from types import SimpleNamespace

import pytest

from silpo_agent import update
from silpo_agent.cli import main


class FakeDistribution:
    def __init__(self, installer="pip", direct_url=None):
        self.installer = installer
        self.direct_url = direct_url

    def read_text(self, name):
        return {"INSTALLER": self.installer, "direct_url.json": self.direct_url}.get(name)


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        ("pipx_metadata.json", ["pipx", "upgrade", "silpo-agent-cli"]),
        ("uv-receipt.toml", ["uv", "tool", "upgrade", "silpo-agent-cli"]),
        (None, ["python", "-m", "pip", "install", "--upgrade", "silpo-agent-cli"]),
    ],
)
def test_update_uses_installation_manager(monkeypatch, tmp_path, marker, expected):
    if marker:
        (tmp_path / marker).touch()
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(update.sys, "executable", "python")
    monkeypatch.setattr(update, "distribution", lambda _: FakeDistribution())
    calls = []
    monkeypatch.setattr(update.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0))
    assert main(["update"]) == 0
    assert calls == [expected]


def test_editable_install_is_not_updated(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(update, "distribution", lambda _: FakeDistribution(direct_url='{"dir_info": {"editable": true}}'))
    monkeypatch.setattr(update.subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected update"))
    assert main(["update"]) == 1
    assert "editable" in capsys.readouterr().out


def test_uvx_environment_explains_refresh(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path / "uv" / "archive-v0" / "env"))
    monkeypatch.setattr(update, "distribution", lambda _: FakeDistribution(installer="uv"))
    assert main(["update"]) == 1
    assert "uvx --refresh" in capsys.readouterr().out


def test_update_propagates_failure(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(update, "distribution", lambda _: FakeDistribution())
    monkeypatch.setattr(update.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=2))
    assert main(["update"]) == 2
    assert "failed" in capsys.readouterr().out
