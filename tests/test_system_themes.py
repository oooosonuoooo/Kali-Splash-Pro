"""Native staged themes and isolated rollback integration tests."""

import configparser
import hashlib
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from kali_splash.paths import atomic_write
from kali_splash.system_themes import (
    _MARKER,
    SYSTEM_MODULES,
    _backup,
    _render,
    restore_system_theme,
    stage_system_theme,
)


@unittest.skipIf(os.geteuid() == 0, "theme preparation is a non-root operation")
class SystemThemeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sandbox = Path(directory.name)
        self.root = self.sandbox / "staging"

    def test_dry_run_creates_nothing(self):
        result = stage_system_theme(self.root, "grub", dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["activated"])
        self.assertNotIn("backup_id", result)
        self.assertFalse(self.root.exists())

    def test_native_layouts_installed_only_below_staging_root(self):
        for module in SYSTEM_MODULES:
            with self.subTest(module=module):
                result = stage_system_theme(self.root, module)
                self.assertFalse(result["activated"])
                for artifact in result["files"]:
                    destination = self.root / artifact["path"].lstrip("/")
                    data = destination.read_bytes()
                    self.assertEqual(artifact["bytes"], len(data))
                    self.assertEqual(artifact["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(destination.stat().st_mode & 0o777, 0o644)
        self.assertFalse((self.root / "boot/grub/grub.cfg").exists())
        self.assertFalse((self.root / "etc/pam.d").exists())
        self.assertFalse((self.root / "etc/lightdm/lightdm.conf").exists())
        self.assertFalse((self.root / "etc/plymouth/plymouthd.conf").exists())

        theme = self.root / "boot/grub/themes/kali-splash-pro"
        self.assertIn('desktop-image: "background.png"', (theme / "theme.txt").read_text())
        self.assertIn("+ boot_menu", (theme / "theme.txt").read_text())

        parser = configparser.ConfigParser(interpolation=None)
        parser.read(
            self.root / "usr/share/plymouth/themes/kali-splash-pro/kali-splash-pro.plymouth"
        )
        self.assertEqual(parser["Plymouth Theme"]["ModuleName"], "script")
        script = self.root / parser["script"]["ScriptFile"].lstrip("/")
        self.assertIn("SetDisplayPasswordFunction", script.read_text())
        self.assertIn("SetDisplayQuestionFunction", script.read_text())

        parser = configparser.ConfigParser(interpolation=None)
        parser.read(
            self.root / "etc/lightdm/lightdm-gtk-greeter.conf.d/90-kali-splash-pro.conf",
        )
        self.assertEqual(set(parser["greeter"]), {"background"})

    def test_png_contains_the_requested_gradient(self):
        stage_system_theme(self.root, "grub", top="#010203", bottom="#fafbfc")
        image = (self.root / "boot/grub/themes/kali-splash-pro/background.png").read_bytes()
        self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", image[16:24]), (1024, 768))
        pos = 8
        pixels = bytearray()
        while pos < len(image):
            length = struct.unpack(">I", image[pos : pos + 4])[0]
            chunk = image[pos + 4 : pos + 8]
            data = image[pos + 8 : pos + 8 + length]
            crc = struct.unpack(">I", image[pos + 8 + length : pos + 12 + length])[0]
            self.assertEqual(crc, zlib.crc32(chunk + data))
            if chunk == b"IDAT":
                pixels.extend(data)
            pos += 12 + length
        raw = zlib.decompress(pixels)
        self.assertEqual(raw[1:4], bytes((1, 2, 3)))
        self.assertEqual(raw[-3:], bytes((250, 251, 252)))

    def test_prior_contents_and_modes_restored(self):
        first = stage_system_theme(self.root, "lightdm-gtk")
        config = self.root / first["files"][-1]["path"].lstrip("/")
        original = b"[greeter]\nbackground=#102030\n"
        config.write_bytes(original)
        config.chmod(0o640)
        second = stage_system_theme(self.root, "lightdm-gtk", top="#ff0000")
        unrelated = self.root / "etc" / "unrelated.conf"
        unrelated.write_bytes(b"preserve")
        self.assertNotEqual(config.read_bytes(), original)
        result = restore_system_theme(self.root, second["backup_id"])
        self.assertEqual(result["module"], "lightdm-gtk")
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(unrelated.read_bytes(), b"preserve")

    def test_initial_stage_can_be_removed(self):
        result = stage_system_theme(self.root, "plymouth")
        restore_system_theme(self.root, result["backup_id"])
        for item in result["files"]:
            self.assertFalse((self.root / item["path"].lstrip("/")).exists())

    def test_xfce_lock_stage_contains_wallpaper_and_instructions_only(self):
        result = stage_system_theme(self.root, "xfce-lock")
        files = {entry["path"] for entry in result["files"]}
        self.assertEqual(
            files,
            {
                "/usr/share/backgrounds/kali-splash-pro-xfce-lock.png",
                "/usr/share/doc/kali-splash-pro/xfce-lock-wallpaper.md",
            },
        )
        instructions = (
            self.root / "usr/share/doc/kali-splash-pro/xfce-lock-wallpaper.md"
        ).read_text()
        self.assertIn("This changes both surfaces", instructions)
        self.assertIn("reselect your previous wallpaper", instructions)
        self.assertFalse((self.root / "etc").exists())

    def test_restore_preserves_manually_changed_files(self):
        result = stage_system_theme(self.root, "grub")
        target = self.root / result["files"][0]["path"].lstrip("/")
        manual = b"local change"
        target.write_bytes(manual)
        with self.assertRaisesRegex(ValueError, "changed after the backup"):
            restore_system_theme(self.root, result["backup_id"])
        self.assertEqual(target.read_bytes(), manual)
        self.assertTrue((self.root / result["files"][1]["path"].lstrip("/")).exists())

    def test_next_stage_repairs_a_partial_transaction(self):
        first = stage_system_theme(self.root, "grub")
        new, _checks = _render("grub", "#110022", "#115599", "#eeffaa")
        backup = _backup(self.root, "grub", new)
        journal = self.root / _MARKER / "transaction"
        atomic_write(journal, backup.name.encode())
        relative = next(iter(new))
        first_item = self.root / relative
        first_item.write_bytes(new[relative])
        self.assertNotEqual(
            hashlib.sha256(first_item.read_bytes()).hexdigest(), first["files"][0]["sha256"]
        )
        stage_system_theme(self.root, "plymouth")
        self.assertEqual(
            hashlib.sha256(first_item.read_bytes()).hexdigest(), first["files"][0]["sha256"]
        )
        self.assertFalse(journal.exists())

    def test_does_not_stage_into_a_normal_directory_or_alias(self):
        occupied = self.sandbox / "occupied"
        occupied.mkdir(mode=0o700)
        (occupied / "notes.txt").write_bytes(b"untouched")
        with self.assertRaisesRegex(ValueError, "empty directory"):
            stage_system_theme(occupied, "grub")
        with self.assertRaises(PermissionError):
            stage_system_theme(Path("/"), "lightdm-gtk", dry_run=True)
        alias = self.sandbox / "alias"
        alias.symlink_to(occupied, target_is_directory=True)
        with self.assertRaises(PermissionError):
            stage_system_theme(alias, "plymouth")
        self.assertEqual(list(occupied.iterdir()), [occupied / "notes.txt"])

    def test_destination_alias_is_rejected(self):
        stage_system_theme(self.root, "plymouth")
        external = self.sandbox / "external"
        external.mkdir()
        (self.root / "boot").symlink_to(external, target_is_directory=True)
        with self.assertRaises(PermissionError):
            stage_system_theme(self.root, "grub")
        self.assertEqual(list(external.iterdir()), [])

    def test_rejects_invalid_palette_and_backup_name(self):
        with self.assertRaisesRegex(ValueError, "hexadecimal"):
            stage_system_theme(self.root, "grub", top="blue")
        with self.assertRaisesRegex(ValueError, "backup identifier"):
            restore_system_theme(self.root, "unknown")
        self.assertFalse(self.root.exists())


if __name__ == "__main__":
    unittest.main()
