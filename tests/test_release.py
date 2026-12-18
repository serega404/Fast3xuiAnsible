"""Проверки установки 3x-ui без доступа к системным каталогам и службам."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.panel = self.root / "usr/local/x-ui"
        self.legacy = self.root / "opt/fast-xui"
        self.backup = self.root / "backup"
        self.source = self.root / "release"
        self.source.mkdir()
        (self.source / "x-ui").write_text("first")
        (self.source / "x-ui.sh").touch()
        script = Path(__file__).resolve().parents[1] / "roles/xui/files/release.py"
        self.code = script.read_text().replace('Path("/usr/local/x-ui")', f'Path("{self.panel}")')
        self.code = self.code.replace('Path("/opt/fast-xui")', f'Path("{self.legacy}")')
        self.assertIn(f'PANEL = Path("{self.panel}")', self.code)
        self.assertIn(f'LEGACY = Path("{self.legacy}")', self.code)

    def invoke(self, *args, success=True):
        result = subprocess.run([sys.executable, "-", *args], input=self.code,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout

    def test_install_update_and_rollback(self):
        self.assertFalse(json.loads(self.invoke("inspect"))["version"])
        self.invoke("install", self.source, "v1.0.0", self.backup)
        self.assertFalse(self.legacy.parent.exists())
        self.assertFalse(self.backup.exists())
        (self.source / "x-ui").write_text("second")
        self.invoke("install", self.source, "v2.0.0", self.backup)
        self.assertEqual((self.panel / "x-ui").read_text(), "second")
        self.assertEqual((self.backup / "x-ui").read_text(), "first")
        self.invoke("rollback", "v1.0.0", self.backup, "directory")
        self.assertEqual((self.panel / "x-ui").read_text(), "first")
        self.assertEqual(json.loads(self.invoke("inspect"))["version"], "v1.0.0")

    def test_migration_and_rollback(self):
        target = self.legacy / "v1.0.0/x-ui"
        target.parent.mkdir(parents=True)
        self.source.rename(target)
        self.panel.parent.mkdir(parents=True)
        self.panel.symlink_to(target)
        self.assertTrue(json.loads(self.invoke("inspect"))["legacy"])
        self.invoke("install", self.panel, "v1.0.0", self.backup)
        self.assertFalse(self.panel.is_symlink())
        self.invoke("rollback", "v1.0.0", self.backup, "legacy")
        self.assertEqual(self.panel.readlink(), target)
        self.invoke("install", self.panel, "v1.0.0", self.backup)
        self.invoke("archive", self.backup)
        self.assertFalse(self.legacy.exists())
        self.assertTrue((self.backup / "v1.0.0/x-ui/x-ui").is_file())
        self.assertEqual((self.panel / "x-ui").read_text(), "first")

    def test_foreign_installation(self):
        self.panel.mkdir(parents=True)
        self.invoke("install", self.source, "v1.0.0", self.backup, success=False)
        self.assertFalse(list(self.panel.iterdir()))
        self.panel.rmdir()
        self.panel.symlink_to(self.source)
        self.invoke("inspect", success=False)
        self.assertEqual(self.panel.readlink(), self.source)

    def test_incomplete_release_preserves_current(self):
        self.invoke("install", self.source, "v1.0.0", self.backup)
        (self.source / "x-ui").unlink()
        self.invoke("install", self.source, "v2.0.0", self.backup, success=False)
        self.assertEqual(json.loads(self.invoke("inspect"))["version"], "v1.0.0")
