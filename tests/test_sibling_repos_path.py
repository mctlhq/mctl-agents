"""SIBLING_REPOS_PATH default must not break module import without a home."""

from pathlib import Path

import pytest

from orchestrator import options


def test_default_is_empty_when_home_is_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", staticmethod(_raise))
    assert options._default_sibling_repos_path() == ""


@pytest.mark.parametrize("home", ["", "relative/home", "/..", "/./", "/tmp/.."])
def test_default_is_empty_for_empty_or_relative_home(
    monkeypatch: pytest.MonkeyPatch, home: str
) -> None:
    # HOME="" makes Path.home() return "/" on POSIX; that is not a real home.
    monkeypatch.setenv("HOME", home)
    assert options._default_sibling_repos_path() == ""


def test_default_uses_home_when_resolvable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert options._default_sibling_repos_path() == str(tmp_path / "PycharmProjects" / "mctlhq")


def test_unknown_path_is_an_error_for_sibling_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Unknown location must not read as "no siblings", and a sibling-named
    # directory in the cwd must not be picked up via Path("").
    (tmp_path / "mctl-api").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(options, "SIBLING_REPOS_PATH", "")
    with pytest.raises(RuntimeError, match="SIBLING_REPOS_PATH"):
        options._sibling_add_dirs("mctl-docs")


def test_unknown_path_is_ignored_for_other_services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(options, "SIBLING_REPOS_PATH", "")
    assert options._sibling_add_dirs("mctl-api") == []
