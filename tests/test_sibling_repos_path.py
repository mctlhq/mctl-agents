"""SIBLING_REPOS_PATH default must not break module import without a home."""

from pathlib import Path

import pytest

from orchestrator import options


def test_default_is_empty_when_home_is_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", staticmethod(_raise))
    assert options._default_sibling_repos_path() == ""


def test_default_uses_home_when_resolvable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert options._default_sibling_repos_path() == str(tmp_path / "PycharmProjects" / "mctlhq")


def test_empty_path_yields_no_sibling_dirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A sibling-named directory in the cwd must not be picked up via Path("").
    (tmp_path / "mctl-api").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(options, "SIBLING_REPOS_PATH", "")
    assert options._sibling_add_dirs("mctl-docs") == []
