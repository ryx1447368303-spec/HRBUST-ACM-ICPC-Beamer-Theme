"""Regression coverage for the local Overleaf packager (GitHub issue #1)."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


REPO = Path(__file__).resolve().parents[1]


class PackOverleafTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        # Use a disposable project fixture; never write to the actual checkout.
        required = (
            "fonts-setup.tex", "LICENSE", "README.md", "README_EN.md",
            "template.tex", "build.ps1", "pack-overleaf.ps1", "pack_overleaf.py",
            "pack_overleaf.sh", "slide.tex", "ref.bib", "slide.pdf", "template.pdf",
            "HRBUST.sty", "img/Example/SimpleDistributedStorageArchitecture.png",
            "img/README/main_page.png", "img/branding/hrbust-emblem-standard.png",
        )
        for name in required:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, target)
        fonts = self.root / "fonts"
        fonts.mkdir()
        # Small fixtures exercise the manifest without copying hundreds of MB.
        for name in ("LXGWWenKai-Regular.ttf", "LXGWWenKai-Medium.ttf",
                     "SarasaMonoSC-Regular.ttf", "OFL.txt"):
            (fonts / name).write_bytes(name.encode())

    def run_pack(self, *args):
        return subprocess.run(
            [sys.executable, str(self.root / "pack_overleaf.py"), *args],
            cwd=self.root, capture_output=True, text=True, check=False
        )

    def assert_valid_zip(self, path):
        with ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            return {name: archive.read(name) for name in archive.namelist()}

    def assert_rejected(self, path, message):
        result = self.run_pack("--output", str(path))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stderr)

    def test_reject_source_and_optional_non_zip_paths(self):
        for name in ("template.tex", "slide.tex", "ref.bib", "README.md",
                     "pack_overleaf.py", "fonts/OFL.txt"):
            with self.subTest(name=name):
                target = self.root / name
                before = target.read_bytes()
                self.assert_rejected(name, "must end with .zip")
                self.assertEqual(target.read_bytes(), before)

    def test_reject_normalized_absolute_source(self):
        target = self.root / "template.tex"
        before = target.read_bytes()
        self.assert_rejected(self.root / "img" / ".." / "template.tex",
                             "must end with .zip")
        self.assertEqual(target.read_bytes(), before)

    def test_reject_invalid_suffix_without_creating_parent(self):
        self.assert_rejected("new-directory/report.txt", "must end with .zip")
        self.assertFalse((self.root / "new-directory").exists())

    def test_reject_symbolic_link_to_source(self):
        target = self.root / "template.tex"
        before = target.read_bytes()
        link = self.root / "alias.zip"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symbolic links unavailable: {exc}")
        self.assert_rejected(link, "symbolic link")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), before)

    def test_reject_hard_link_to_unselected_source(self):
        target = self.root / "ref.bib"
        before = target.read_bytes()
        link = self.root / "alias.zip"
        try:
            os.link(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        self.assert_rejected(link, "hard-linked")
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(link.samefile(target))

    def test_reject_resolved_package_input_with_zip_suffix(self):
        target = self.root / "input.zip"
        target.write_bytes(b"source content")
        link = self.root / "linked.sty"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symbolic links unavailable: {exc}")
        self.assert_rejected(target, "conflicts with package input")
        self.assertEqual(target.read_bytes(), b"source content")
        self.assertTrue(link.is_symlink())

    def test_reject_directory_named_zip(self):
        target = self.root / "folder.zip"
        target.mkdir()
        self.assert_rejected(target, "regular file")
        self.assertTrue(target.is_dir())

    def test_default_compact_archive(self):
        result = self.run_pack()
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.root / "dist/HRBUST-ACM-ICPC-Theme-overleaf.zip"
        entries = self.assert_valid_zip(target)
        self.assertEqual(entries["slide.tex"], (self.root / "template.tex").read_bytes())
        self.assertEqual(entries["template.tex"], entries["slide.tex"])
        self.assertNotIn("ref.bib", entries)
        self.assertNotIn("slide.pdf", entries)
        self.assertNotIn("fonts/OFL.txt", entries)
        self.assertIn(".latexmkrc", entries)

    def test_custom_full_archive(self):
        target = self.root / "custom output" / "full.ZIP"
        result = self.run_pack("--full", "--with-fonts", "--include-pdfs",
                               "--output", str(target))
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = self.assert_valid_zip(target)
        for name in ("slide.tex", "ref.bib", "slide.pdf", "template.pdf",
                     "fonts/OFL.txt", "fonts/LXGWWenKai-Regular.ttf"):
            self.assertEqual(entries[name], (self.root / name).read_bytes())
        self.assertIn("img/Example/SimpleDistributedStorageArchitecture.png", entries)

    def test_successful_rebuild_replaces_existing_zip(self):
        target = self.root / "dist/rebuild.zip"
        self.assertEqual(self.run_pack("-o", str(target)).returncode, 0)
        source = self.root / "template.tex"
        source.write_bytes(b"updated template")
        result = self.run_pack("-o", str(target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.assert_valid_zip(target)["slide.tex"], b"updated template")
        self.assertEqual(list(target.parent.glob(".pack-overleaf-*")), [])

    def test_failed_archive_write_preserves_previous_zip(self):
        target = self.root / "dist/rebuild.zip"
        self.assertEqual(self.run_pack("-o", str(target)).returncode, 0)
        before = target.read_bytes()
        spec = importlib.util.spec_from_file_location("test_packer", self.root / "pack_overleaf.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        # Inject failure after a genuine archive entry has been written.
        real_write = ZipFile.write
        calls = 0

        def failing_write(archive, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated archive write failure")
            return real_write(archive, *args, **kwargs)

        with patch.object(sys, "argv", ["pack_overleaf.py", "-o", str(target)]), \
                patch.object(module.ZipFile, "write", failing_write), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(OSError, "simulated archive write failure"):
                module.main()
        self.assertEqual(calls, 2)
        self.assertEqual(target.read_bytes(), before)
        self.assert_valid_zip(target)
        self.assertEqual(list(target.parent.glob(".pack-overleaf-*")), [])

    @unittest.skipUnless(shutil.which("bash"), "Bash not installed")
    def test_bash_wrapper_uses_guard_and_builds_zip(self):
        command = [shutil.which("bash"), str(self.root / "pack_overleaf.sh")]
        template = self.root / "template.tex"
        before = template.read_bytes()
        rejected = subprocess.run(command + ["-o", "template.tex"], cwd=self.root,
                                  capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(template.read_bytes(), before)
        built = subprocess.run(command + ["-o", "dist/bash.zip"], cwd=self.root,
                               capture_output=True, text=True)
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assert_valid_zip(self.root / "dist/bash.zip")

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 not installed")
    def test_powershell_wrapper_uses_guard_and_builds_zip(self):
        command = [shutil.which("pwsh"), "-NoProfile", "-File",
                   str(self.root / "pack-overleaf.ps1")]
        template = self.root / "template.tex"
        before = template.read_bytes()
        rejected = subprocess.run(command + ["-Output", "template.tex"], cwd=self.root,
                                  capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(template.read_bytes(), before)
        built = subprocess.run(command + ["-Output", "dist/pwsh.zip"], cwd=self.root,
                               capture_output=True, text=True)
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assert_valid_zip(self.root / "dist/pwsh.zip")


if __name__ == "__main__":
    unittest.main()
