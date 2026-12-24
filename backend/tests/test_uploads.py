"""Upload handling: size caps, zip-bomb resistance, safe extraction.

Before these limits a 497 KB zip that expands to 500 MB could take the 512 MB live
instance down with one request, and the upload size itself was unbounded.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from uploads import (
    ArchiveRejected,
    UploadLimits,
    UploadTooLarge,
    extract_zip,
    format_size,
    save_upload,
)

SMALL = UploadLimits(max_zip_bytes=64 * 1024, max_entries=10, max_total_bytes=256 * 1024, max_entry_bytes=128 * 1024)


def _zip(tmp_path, members, name="repo.zip"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for member, data in members.items():
            archive.writestr(member, data)
    return path


class TestFormatSize:
    """Limits are binary multiples; the messages used to say "MB" for MiB values."""

    @pytest.mark.parametrize(
        ("size", "text"),
        [(1024, "1 KiB"), (570 * 1024, "570 KiB"), (30 * 1024 * 1024, "30 MiB"), (168_000_000, "160.2 MiB")],
    )
    def test_formats_in_binary_units(self, size, text):
        assert format_size(size) == text


class TestSaveUpload:
    def test_copies_within_the_cap(self, tmp_path):
        target = tmp_path / "out.zip"
        written = save_upload(io.BytesIO(b"x" * 1000), target, max_bytes=1000)
        assert written == 1000
        assert target.read_bytes() == b"x" * 1000

    def test_stops_at_the_cap_and_removes_the_partial_file(self, tmp_path):
        target = tmp_path / "out.zip"
        with pytest.raises(UploadTooLarge, match="^Upload is over the 1000 B limit$"):
            save_upload(io.BytesIO(b"x" * 1001), target, max_bytes=1000)
        assert not target.exists()


class TestExtractZip:
    def test_extracts_a_normal_repo(self, tmp_path):
        archive = _zip(tmp_path, {"repo/app.py": "def main():\n    pass\n", "repo/lib/util.js": "export {}\n"})
        dest = tmp_path / "out"
        extract_zip(archive, dest, SMALL)
        assert (dest / "repo/app.py").read_text().startswith("def main")
        assert (dest / "repo/lib/util.js").exists()

    def test_rejects_too_many_entries(self, tmp_path):
        archive = _zip(tmp_path, {f"f{i}.py": "x = 1\n" for i in range(11)})
        with pytest.raises(ArchiveRejected, match="entries"):
            extract_zip(archive, tmp_path / "out", SMALL)

    def test_rejects_a_zip_bomb_before_writing_anything(self, tmp_path):
        """Highly compressible content: tiny on the wire, huge on disk."""
        archive = _zip(tmp_path, {f"bomb{i}.json": b"\0" * (100 * 1024) for i in range(3)})
        assert archive.stat().st_size < 4 * 1024
        dest = tmp_path / "out"
        with pytest.raises(ArchiveRejected, match="uncompressed"):
            extract_zip(archive, dest, SMALL)
        assert not dest.exists() or not any(dest.rglob("*"))

    def test_skips_entries_too_large_to_index(self, tmp_path):
        archive = _zip(tmp_path, {"small.py": "x = 1\n", "huge.min.js": b"a" * (200 * 1024)})
        dest = tmp_path / "out"
        limits = UploadLimits(
            max_zip_bytes=64 * 1024, max_entries=10, max_total_bytes=1024 * 1024, max_entry_bytes=128 * 1024
        )
        extract_zip(archive, dest, limits)
        assert (dest / "small.py").exists()
        assert not (dest / "huge.min.js").exists()

    def test_skips_files_that_are_never_indexed(self, tmp_path):
        """Images and binaries would only use disk and page cache."""
        archive = _zip(tmp_path, {"a.py": "x = 1\n", "logo.png": b"\x89PNG", "package-lock.json": "{}"})
        dest = tmp_path / "out"
        extract_zip(archive, dest, SMALL)
        assert [path.name for path in dest.rglob("*") if path.is_file()] == ["a.py"]

    @pytest.mark.parametrize("member", ["../escape.py", "/abs/escape.py", "a/../../escape.py"])
    def test_never_writes_outside_the_destination(self, tmp_path, member):
        archive = _zip(tmp_path, {member: "x = 1\n", "ok.py": "y = 2\n"})
        dest = tmp_path / "out"
        extract_zip(archive, dest, SMALL)
        assert not (tmp_path / "escape.py").exists()
        assert not any(path.name == "escape.py" and dest not in path.parents for path in tmp_path.rglob("escape.py"))
        assert (dest / "ok.py").exists()

    def test_not_a_zip_is_rejected(self, tmp_path):
        path = tmp_path / "repo.zip"
        path.write_bytes(b"this is not a zip")
        with pytest.raises(ArchiveRejected, match="zip"):
            extract_zip(path, tmp_path / "out", SMALL)


class TestIndexingLimits:
    """A memory budget makes the worst case a configured number instead of an
    extrapolation; a deadline bounds the indexing time on a 0.15 CPU host."""

    @staticmethod
    def _repo(tmp_path, files):
        root = tmp_path / "repo"
        for index in range(files):
            path = root / f"mod{index}.py"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
        return root

    def test_a_callback_can_stop_indexing_part_way(self, tmp_path):
        from indexer import IndexTooLarge, build_chunks

        seen = []

        def stop_after_two_files(chunks):
            seen.append(len(chunks))
            if len(seen) == 2:
                raise IndexTooLarge("full")

        with pytest.raises(IndexTooLarge):
            build_chunks(self._repo(tmp_path, files=6), on_chunks=stop_after_two_files)
        assert seen == [2, 2]

    def test_deadline_stops_indexing(self, tmp_path):
        import time

        from indexer import IndexingTimedOut, build_chunks

        root = self._repo(tmp_path, files=3)
        with pytest.raises(IndexingTimedOut):
            build_chunks(root, deadline=time.monotonic() - 1)

    def test_no_limits_by_default(self, tmp_path):
        from indexer import build_chunks

        assert len(build_chunks(self._repo(tmp_path, files=3))) == 6
