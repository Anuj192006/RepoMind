"""Containment rules shared by /api/file-content and the SPA fallback route."""

from __future__ import annotations

import os

import pytest

from safe_paths import PathEscapesRoot, is_regular_file, resolve_inside


@pytest.fixture
def root(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("x = 1\n")
    (tmp_path / "secret.env").write_text("KEY=1\n")
    return repo


def test_plain_relative_path_resolves_inside(root):
    assert resolve_inside(root, "src/app.py") == (root / "src" / "app.py").resolve()


@pytest.mark.parametrize(
    "path",
    ["../secret.env", "src/../../secret.env", "/etc/passwd", "/dev/zero", "//etc/hosts"],
)
def test_dotdot_and_absolute_paths_escape(root, path):
    with pytest.raises(PathEscapesRoot):
        resolve_inside(root, path)


def test_nul_byte_is_rejected_not_raised_as_valueerror(root):
    with pytest.raises(PathEscapesRoot):
        resolve_inside(root, "src/a\x00b.py")


def test_symlink_pointing_outside_escapes(root):
    (root / "link").symlink_to(root.parent / "secret.env")
    with pytest.raises(PathEscapesRoot):
        resolve_inside(root, "link")


def test_symlink_to_a_character_device_escapes(root):
    (root / "zero").symlink_to("/dev/zero")
    with pytest.raises(PathEscapesRoot):
        resolve_inside(root, "zero")


def test_only_regular_files_are_servable(root):
    fifo = root / "pipe"
    os.mkfifo(fifo)
    assert is_regular_file(root / "src" / "app.py")
    assert not is_regular_file(root / "src")  # directory
    assert not is_regular_file(fifo)  # read_text would block forever
    assert not is_regular_file(root / "missing.py")
