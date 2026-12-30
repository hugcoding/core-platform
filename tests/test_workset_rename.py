import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.execution.workset_rename import rename_verified
from core.organization.workset_filename import destination


class RenameTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name).resolve() / "scan.PDF"
        self.source.write_bytes(b"fixture")
        self.target = self.source.with_name("Nieuw.PDF")
        self.job = dict(filesystem_device=self.source.stat().st_dev, inode=self.source.stat().st_ino,
                        content_sha256=hashlib.sha256(b"fixture").hexdigest())

    def test_strict_scope_and_extension(self):
        base = "/volume1/data/Persoonlijk/Actief/scan.PDF"
        self.assertEqual("Nieuw.PDF", destination(base, "Nieuw.docx").name)
        for name in ("../escape", "a\\b", "SCAN.PDF", " ", "ü"*150, "~$lock"):
            with self.assertRaises(ValueError):
                destination(base, name)
        for path in ("/tmp/test.pdf", base.replace("Actief", "Quarantaine"), base.replace("scan", "../scan")):
            with self.assertRaises(ValueError):
                destination(path, "nieuw")

    def test_rename_and_recover_after_crash(self):
        self.assertEqual("renamed", rename_verified(self.source, self.target, self.job))
        self.assertEqual("recovered", rename_verified(self.source, self.target, self.job))
        self.assertEqual(b"fixture", self.target.read_bytes())
        self.assertEqual(self.job["inode"], self.target.stat().st_ino)
        self.assertFalse(self.source.exists())

    def test_conflict_even_after_precheck(self):
        self.target.write_bytes(b"other")
        with patch("os.listdir", return_value=[]), self.assertRaises(FileExistsError):
            rename_verified(self.source, self.target, self.job)
        self.assertEqual(b"other", self.target.read_bytes())
        self.assertTrue(self.source.exists())

    def test_changed_source(self):
        self.source.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            rename_verified(self.source, self.target, self.job)
        self.assertFalse(self.target.exists())

    def test_wrong_device_or_different_folder(self):
        with self.assertRaises(ValueError):
            rename_verified(self.source, self.target, dict(self.job, filesystem_device=-1))
        with self.assertRaises(ValueError):
            rename_verified(self.source, self.target.parent.parent / 'other.pdf', self.job)
