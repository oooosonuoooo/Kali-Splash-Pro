"""Build release assets from an explicit project payload."""

import argparse
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "kali-splash-pro"
DESKTOP = ROOT / "packaging" / f"{APP_NAME}.desktop"
SCREENSAVER = ROOT / "packaging" / "screensaver"
SCREENSAVER_DESKTOP = f"xfce-{APP_NAME}.desktop"
DOCS = ("README.md", "LICENSE", "CHANGELOG.md")
PACKAGE_SUFFIXES = {".py", ".glsl", ".conf", ".lua", ".png"}


def release_version() -> str:
    source = (ROOT / "kali_splash" / "__init__.py").read_text(encoding="utf-8")
    version = re.search(r'^__version__\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"\s*$', source, re.MULTILINE)
    if version is None:
        raise ValueError("Missing numeric release version in kali_splash/__init__.py")
    return version[1]


def source_epoch() -> int:
    if epoch := os.environ.get("SOURCE_DATE_EPOCH"):
        return int(epoch)
    if shutil.which("git"):
        command = ["git", "-C", str(ROOT), "log", "-1", "--format=%ct"]
        result = subprocess.run(command, capture_output=True, check=False, text=True)
        if result.returncode == 0 and result.stdout.strip().isdigit():
            return int(result.stdout.strip())
    return 0


def copy_file(source: Path, destination: Path, mode: int = 0o644) -> None:
    if not source.is_file() or source.is_symlink():
        raise ValueError(f"Expected a regular release file at {source.relative_to(ROOT)}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(mode)


def stage_portable(destination: Path) -> None:
    package = ROOT / "kali_splash"
    for source in sorted(package.rglob("*")):
        relative = source.relative_to(ROOT)
        if source.suffix not in PACKAGE_SUFFIXES or any(
            part.startswith((".", "__pycache__")) for part in relative.parts
        ):
            continue
        copy_file(source, destination / relative)
    for file in DOCS:
        copy_file(ROOT / file, destination / file)
    for file in ("install.sh", f"tools/{APP_NAME}"):
        copy_file(ROOT / file, destination / file, 0o755)
    copy_file(ROOT / "tools" / f"{APP_NAME}.svg", destination / "tools" / f"{APP_NAME}.svg")


def create_archive(payload: Path, destination: Path, epoch: int) -> None:
    with (
        destination.open("wb") as compressed,
        gzip.GzipFile(filename="", mode="wb", fileobj=compressed, mtime=epoch) as gzip_file,
        tarfile.open(mode="w", fileobj=gzip_file, format=tarfile.PAX_FORMAT) as archive,
    ):
        for source in [payload, *sorted(payload.rglob("*"))]:
            member = archive.gettarinfo(str(source), str(source.relative_to(payload.parent)))
            member.mtime = epoch
            member.uid = member.gid = 0
            member.uname = member.gname = "root"
            if member.isfile():
                with source.open("rb") as content:
                    archive.addfile(member, content)
            else:
                member.mode = 0o755
                archive.addfile(member)


def create_debian(payload: Path, stage: Path, version: str, epoch: int) -> Path:
    deb = stage / "deb"
    control = deb / "DEBIAN" / "control"
    control.parent.mkdir(parents=True)
    control.write_text(
        f"Package: {APP_NAME}\n"
        f"Version: {version}\n"
        "Section: x11\n"
        "Priority: optional\n"
        "Architecture: all\n"
        "Maintainer: Kali Splash Pro <253628568+oooosonuoooo@users.noreply.github.com>\n"
        "Depends: python3 (>= 3.11), ffmpeg, mpv\n"
        "Recommends: python3-tk, x11-xserver-utils\n"
        "Homepage: https://github.com/oooosonuoooo/Kali-Splash-Pro\n"
        "Description: Hardware-accelerated desktop video splash manager\n"
        " Manage video playback at graphical login with decoder verification,\n"
        " monitor assignments and an offline optimization cache.\n",
        encoding="utf-8",
    )
    shutil.copytree(payload / "kali_splash", deb / "usr/lib" / APP_NAME / "kali_splash")
    copy_file(ROOT / "tools" / APP_NAME, deb / "usr/bin" / APP_NAME, 0o755)
    copy_file(DESKTOP, deb / "usr/share/applications" / DESKTOP.name)
    copy_file(SCREENSAVER / APP_NAME, deb / "usr/libexec/xfce4-screensaver" / APP_NAME, 0o755)
    copy_file(
        SCREENSAVER / SCREENSAVER_DESKTOP,
        deb / "usr/share/applications/screensavers" / SCREENSAVER_DESKTOP,
    )
    icon = f"{APP_NAME}.svg"
    copy_file(ROOT / "tools" / icon, deb / "usr/share/icons/hicolor/scalable/apps" / icon)
    docs = deb / "usr/share/doc" / APP_NAME
    copy_file(ROOT / "LICENSE", docs / "copyright")
    copy_file(ROOT / "README.md", docs / "README.md")
    with (
        (docs / "changelog.gz").open("wb") as compressed,
        gzip.GzipFile(filename="", mode="wb", fileobj=compressed, mtime=epoch) as target,
    ):
        target.write((ROOT / "CHANGELOG.md").read_bytes())
    for path in deb.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
    destination = stage / f"{APP_NAME}_{version}_all.deb"
    subprocess.run(
        ["dpkg-deb", "--root-owner-group", "--build", str(deb), str(destination)],
        check=True,
        env={**os.environ, "SOURCE_DATE_EPOCH": str(epoch)},
    )
    return destination


def create_rpm(archive: Path, stage: Path, version: str, epoch: int) -> Path:
    # RPM's generated shell macros assume that the build root has no spaces.
    with tempfile.TemporaryDirectory(prefix="ksrpm-", dir="/tmp") as temporary:
        rpm = Path(temporary)
        sources = rpm / "SOURCES"
        sources.mkdir()
        shutil.copyfile(archive, sources / archive.name)
        shutil.copyfile(DESKTOP, sources / DESKTOP.name)
        shutil.copyfile(SCREENSAVER / APP_NAME, sources / APP_NAME)
        shutil.copyfile(SCREENSAVER / SCREENSAVER_DESKTOP, sources / SCREENSAVER_DESKTOP)
        subprocess.run(
            [
                "rpmbuild",
                "-bb",
                "--nodeps",
                "--dbpath",
                str(rpm / "db"),
                "--define",
                f"_topdir {rpm}",
                "--define",
                f"app_version {version}",
                str(ROOT / "packaging" / f"{APP_NAME}.spec"),
            ],
            check=True,
            env={**os.environ, "SOURCE_DATE_EPOCH": str(epoch)},
        )
        packages = list((rpm / "RPMS").glob("*/*.rpm"))
        if len(packages) != 1:
            raise ValueError(f"Expected one RPM, got {len(packages)}")
        destination = stage / packages[0].name
        shutil.copyfile(packages[0], destination)
        return destination


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def build(output: Path, rpm: bool, expected_tag: str | None) -> None:
    version = release_version()
    if expected_tag is not None and expected_tag != f"v{version}":
        raise ValueError(f"Tag {expected_tag!r} does not match package version {version}")
    epoch = source_epoch()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".package-", dir=output) as directory:
        stage = Path(directory)
        portable = stage / f"{APP_NAME}-{version}-linux"
        stage_portable(portable)
        tarball = stage / f"{portable.name}.tar.gz"
        create_archive(portable, tarball, epoch)
        assets = [tarball, create_debian(portable, stage, version, epoch)]
        if rpm:
            assets.append(create_rpm(tarball, stage, version, epoch))
        checksums = stage / "SHA256SUMS"
        checksums.write_text(
            "".join(f"{sha256(asset)}  {asset.name}\n" for asset in sorted(assets)),
            encoding="utf-8",
        )
        for asset in [*assets, checksums]:
            asset.replace(output / asset.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--rpm", action="store_true", help="also build an RPM with rpmbuild")
    parser.add_argument("--tag", help="require a release tag matching the package version")
    args = parser.parse_args()
    build(args.output.resolve(), args.rpm, args.tag)


if __name__ == "__main__":
    main()
