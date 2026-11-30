"""Testes para lazydrive.strata."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lazydrive import strata  # noqa: E402


class StrataBookmarkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = dict(os.environ)
        base = Path(self._tmp.name)
        os.environ["HOME"] = str(base / "home")
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def test_add_idempotent_and_remove_preserving_others(self) -> None:
        bm = strata.bookmarks_file()
        bm.parent.mkdir(parents=True, exist_ok=True)
        bm.write_text("file:///home/user/Documentos Documentos\n", encoding="utf-8")

        drive_dir = Path(self._tmp.name) / "Google Drive"
        drive_dir.mkdir(parents=True)

        changed1 = strata.add_bookmark(drive_dir, "Google Drive")
        changed2 = strata.add_bookmark(drive_dir, "Google Drive")
        self.assertTrue(changed1)
        self.assertFalse(changed2)
        self.assertTrue(strata.has_bookmark(drive_dir))

        content = bm.read_text(encoding="utf-8")
        self.assertIn("file:///home/user/Documentos Documentos", content)
        self.assertIn("Google%20Drive Google Drive", content)

        removed = strata.remove_bookmark(drive_dir)
        self.assertTrue(removed)
        self.assertFalse(strata.has_bookmark(drive_dir))
        self.assertEqual(
            bm.read_text(encoding="utf-8").strip(),
            "file:///home/user/Documentos Documentos",
        )


if __name__ == "__main__":
    unittest.main()
