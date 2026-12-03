"""Focused regressions for recoverable installation and release payload validation."""

import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kali_splash import __version__, install
from kali_splash.paths import Paths, atomic_write
from tools.build_release import create_archive, stage_portable

ROOT = Path(__file__).resolve().parents[1]


class InstallerRecoveryTests(unittest.TestCase):
    def test_repair_recovers_interrupted_state_and_retains_real_release_rollback(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch("kali_splash.install.distribution_packages", return_value=([], [])),
        ):
            root = Path(temporary)
            paths = Paths(
                root / "config", root / "data", root / "cache", root / "state", root / "home", None
            )
            original = b'{"profile":"balanced"}\n'
            atomic_write(paths.config, original)
            first = install.install(paths, ROOT, enable=True)
            self.assertIn("StartupWMClass=Kalisplashpro", paths.desktop.read_text())
            rollback_marker = paths.state / "last-install-backup"
            expected = Path(first["backup"]).name
            self.assertEqual(rollback_marker.read_text().strip(), expected)
            again = install.install(paths, ROOT)
            self.assertTrue(again["unchanged"])
            self.assertEqual(rollback_marker.read_text().strip(), expected)

            install._begin_transaction(paths, install._tracked(paths))
            paths.desktop.unlink()
            paths.config.write_bytes(b"incomplete transaction")
            install.repair_shortcuts(paths)
            self.assertEqual(paths.config.read_bytes(), original)
            self.assertTrue(paths.desktop.is_file())
            self.assertFalse((paths.state / "install-transaction").exists())

            paths.desktop.unlink()
            install.repair_shortcuts(paths)
            self.assertTrue(paths.desktop.is_file())
            self.assertEqual(rollback_marker.read_text().strip(), expected)

    def test_portable_archive_matches_the_updater_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = f"kali-splash-pro-{__version__}-linux"
            source = root / folder
            stage_portable(source)
            archive = root / "portable.tar.gz"
            create_archive(source, archive, 0)
            extracted = install._extract_release(archive, root / "extracted", folder)
            version = subprocess.check_output(
                ["/usr/bin/python3", "-I", extracted / "tools/kali-splash-pro", "--version"],
                text=True,
                timeout=10,
            )
            self.assertEqual(version.strip(), __version__)
            self.assertTrue((extracted / "kali_splash/cli.py").is_file())
            self.assertTrue((extracted / "kali_splash/branding.py").is_file())
            self.assertFalse((extracted / "kali_splash/app_icon.png").exists())
            self.assertTrue((source / "kali_splash/branding.py").is_file())

    def test_icon_cache_refreshes_only_a_stale_user_hicolor_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = Paths(
                root / "config", root / "data", root / "cache", root / "state", root / "home", None
            )
            theme_dir = paths.data_home / "icons/hicolor"
            icon = theme_dir / "scalable/apps/kali-splash-pro.svg"
            icon.parent.mkdir(parents=True)
            icon.write_text("<svg/>")
            cache = theme_dir / "icon-theme.cache"
            cache.write_bytes(b"stale")
            os.utime(cache, (1, 1))
            with (
                patch(
                    "kali_splash.install.shutil.which",
                    return_value="/usr/bin/gtk-update-icon-cache",
                ),
                patch("kali_splash.install.subprocess.run") as run,
            ):
                install._refresh_icon_cache(paths)
            run.assert_called_once_with(
                [
                    "/usr/bin/gtk-update-icon-cache",
                    "--force",
                    "--ignore-theme-index",
                    str(theme_dir),
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )

    def test_icon_cache_refresh_skips_symlinked_hicolor_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = Paths(
                root / "config", root / "data", root / "cache", root / "state", root / "home", None
            )
            icons = paths.data_home / "icons"
            icons.mkdir(parents=True)
            external = root / "external"
            external.mkdir()
            (icons / "hicolor").symlink_to(external)
            with (
                patch(
                    "kali_splash.install.shutil.which",
                    return_value="/usr/bin/gtk-update-icon-cache",
                ),
                patch("kali_splash.install.subprocess.run") as run,
            ):
                install._refresh_icon_cache(paths, force=True)
            run.assert_not_called()

    def test_archive_with_an_out_of_scope_regular_member_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = f"kali-splash-pro-{__version__}-linux"
            archive = root / "portable.tar.gz"
            with tarfile.open(archive, "w:gz") as bundle:
                member = tarfile.TarInfo(f"{folder}/unrelated.txt")
                member.size = 1
                bundle.addfile(member, io.BytesIO(b"x"))
            with self.assertRaisesRegex(ValueError, "Unexpected file"):
                install._extract_release(archive, root / "extracted", folder)
            self.assertFalse((root / "extracted").exists())


if __name__ == "__main__":
    unittest.main()
