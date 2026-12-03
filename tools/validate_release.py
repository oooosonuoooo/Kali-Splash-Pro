"""Verify release checksums, inspect package layouts and boot the packaged CLI."""

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from build_release import APP_NAME, ROOT, SCREENSAVER_DESKTOP, release_version, sha256

SYSTEM_PAYLOAD = Path("usr/lib") / APP_NAME / "kali_splash"
SYSTEM_COMMAND = Path("usr/bin") / APP_NAME
DESKTOP = Path("usr/share/applications") / f"{APP_NAME}.desktop"
ICON = Path("usr/share/icons/hicolor/scalable/apps") / f"{APP_NAME}.svg"
SCREENSAVER_COMMAND = Path("usr/libexec/xfce4-screensaver") / APP_NAME
SCREENSAVER_ENTRY = Path("usr/share/applications/screensavers") / SCREENSAVER_DESKTOP


def checked_assets(directory: Path, version: str, require_rpm: bool) -> list[Path]:
    entries = (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    seen = set()
    for line in entries:
        match = re.fullmatch(r"([a-f0-9]{64}) {2}([A-Za-z0-9_.-]+)", line)
        if match is None:
            raise ValueError("Malformed SHA256SUMS entry")
        digest, filename = match.groups()
        candidate = directory / filename
        if filename in seen or candidate.is_symlink() or sha256(candidate) != digest:
            raise ValueError(f"Invalid package checksum entry for {filename}")
        seen.add(filename)
    expected = {f"{APP_NAME}-{version}-linux.tar.gz", f"{APP_NAME}_{version}_all.deb"}
    rpm = {
        name
        for name in seen
        if re.fullmatch(rf"{APP_NAME}-{re.escape(version)}-1[A-Za-z0-9_.]*\.noarch\.rpm", name)
    }
    if len(rpm) > 1 or (require_rpm and not rpm) or seen != expected | rpm:
        raise ValueError("SHA256SUMS does not list the expected package assets")
    return [directory / name for name in sorted(seen)]


def boot_cli(command: Path, root: Path, package_base: Path) -> None:
    environment = {"PATH": os.defpath, "HOME": str(root), "PYTHONPATH": str(package_base)}
    result = subprocess.run(
        [str(command), "--help"],
        env=environment,
        capture_output=True,
        timeout=10,
        check=True,
        text=True,
    )
    if APP_NAME not in result.stdout or "doctor" not in result.stdout:
        raise ValueError("The package did not boot the expected CLI")


def check_portable(asset: Path, temp: Path, version: str) -> None:
    name = f"{APP_NAME}-{version}-linux"
    with tarfile.open(asset, "r:gz") as archive:
        members = archive.getmembers()
        seen = set()
        for member in members:
            path = Path(member.name)
            if (
                not path.parts
                or path.parts[0] != name
                or ".." in path.parts
                or path in seen
                or not (member.isdir() or member.isfile())
                or any(part.startswith(".") or part == "__pycache__" for part in path.parts)
                or (member.isfile() and path.name in {"config.json", "splash_debug.log"})
            ):
                raise ValueError(f"Unexpected release archive member {member.name}")
            seen.add(path)
        archive.extractall(temp, filter="data")
    package = temp / name
    for path in (
        package / "install.sh",
        package / "tools" / f"{APP_NAME}.svg",
        package / "kali_splash/app_icon.png",
    ):
        if not path.is_file():
            raise ValueError(f"Portable package is missing {path.name}")
    boot_cli(package / "tools" / APP_NAME, temp, package)

    # Run the same bounded extractor used after authenticating a GitHub update.
    sys.path.insert(0, str(ROOT))
    try:
        from kali_splash.install import _extract_release
    finally:
        sys.path.pop(0)
    update_home = temp / "update-home"
    update_home.mkdir()
    update_source = _extract_release(asset, update_home, name)
    result = subprocess.run(
        [sys.executable, "-m", "kali_splash", "install", "--dry-run", "--json"],
        cwd=update_source,
        env={"PATH": os.defpath, "HOME": str(update_home)},
        capture_output=True,
        timeout=15,
        check=True,
        text=True,
    )
    plan = json.loads(result.stdout)
    if plan.get("version") != version or not plan.get("dry_run"):
        raise ValueError("Extracted release failed installer dry-run verification")


def check_system_package(asset: Path, root: Path, version: str) -> None:
    root.mkdir()
    if asset.suffix == ".deb":
        fields = subprocess.check_output(
            ["dpkg-deb", "--field", str(asset), "Package", "Version", "Architecture"], text=True
        )
        if fields.splitlines() != [
            f"Package: {APP_NAME}",
            f"Version: {version}",
            "Architecture: all",
        ]:
            raise ValueError("Unexpected Debian package identity")
        subprocess.run(["dpkg-deb", "--extract", str(asset), str(root)], check=True)
    else:
        fields = subprocess.check_output(
            [
                "rpm",
                "--dbpath",
                str(root / "rpmdb"),
                "-qp",
                "--qf",
                "%{NAME} %{VERSION} %{ARCH}",
                str(asset),
            ],
            text=True,
        )
        if fields != f"{APP_NAME} {version} noarch":
            raise ValueError("Unexpected RPM package identity")
        cpio = subprocess.check_output(["rpm2cpio", str(asset)])
        subprocess.run(
            ["cpio", "--extract", "--make-directories", "--no-absolute-filenames", "--quiet"],
            check=True,
            cwd=root,
            input=cpio,
            capture_output=True,
        )
    for path in (
        SYSTEM_PAYLOAD / "__init__.py",
        SYSTEM_PAYLOAD / "app_icon.png",
        SYSTEM_COMMAND,
        DESKTOP,
        ICON,
        SCREENSAVER_COMMAND,
        SCREENSAVER_ENTRY,
    ):
        if not (root / path).is_file():
            raise ValueError(f"Package is missing {path}")
    if not os.access(root / SCREENSAVER_COMMAND, os.X_OK):
        raise ValueError("The packaged Xfce screensaver helper is not executable")
    subprocess.run(["sh", "-n", str(root / SCREENSAVER_COMMAND)], check=True)
    subprocess.run(
        ["desktop-file-validate", str(root / DESKTOP), str(root / SCREENSAVER_ENTRY)],
        check=True,
    )
    boot_cli(root / SYSTEM_COMMAND, root, (root / SYSTEM_PAYLOAD).parent)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--rpm", action="store_true", help="require and validate the RPM too")
    args = parser.parse_args()
    version = release_version()
    assets = checked_assets(args.output.resolve(), version, args.rpm)
    with tempfile.TemporaryDirectory(prefix=f"{APP_NAME}-validation-") as directory:
        temp = Path(directory)
        for asset in assets:
            if asset.name.endswith(".tar.gz"):
                check_portable(asset, temp, version)
            else:
                check_system_package(asset, temp / asset.name, version)
            print(f"Validated {asset.name}")


if __name__ == "__main__":
    main()
