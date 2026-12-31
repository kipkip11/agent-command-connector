#!/usr/bin/env python3
"""Cross-OS installer for VieNeu-TTS-Rust (macOS ARM64/x64, Windows x64, Linux x64/ARM64).

Downloads the official release binary into `~/.agent-command/vieneu-rust/` and
fetches the compact `q8` GGUF model (~186 MB) for fast local 48 kHz Vietnamese TTS.
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

DEFAULT_TAG = "v0.2.8"
REPO = "vuisme/VieNeu-TTS-Rust"
DEFAULT_INSTALL_DIR = Path.home() / ".agent-command" / "vieneu-rust"


def detect_asset_name() -> str:
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    is_arm = arch in ("arm64", "aarch64")
    if sys_name == "darwin":
        return "vieneu-macos-arm64.tar.gz" if is_arm else "vieneu-macos-x86_64.tar.gz"
    if sys_name == "windows":
        return "vieneu-windows-x86_64.zip"
    if sys_name == "linux":
        return "vieneu-linux-arm64.tar.gz" if is_arm else "vieneu-linux-x86_64.tar.gz"
    raise RuntimeError(f"Unsupported OS/architecture: {sys_name}/{arch}")


def binary_path(install_dir: Path) -> Path:
    exe = "vieneu.exe" if platform.system().lower() == "windows" else "vieneu"
    return install_dir / exe


def _download_file(url: str, dest: Path) -> None:
    print(f"Downloading {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "HQ-AI-Studio-Gateway/1.0"})
    with urllib.request.urlopen(req, timeout=180) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def _extract_archive(archive_path: Path, install_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="vieneu_extract_") as tmp:
        tmp_dir = Path(tmp)
        if archive_path.suffix == ".zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(tmp_dir)
        else:
            with tarfile.open(archive_path, "r:gz") as tf:
                tf.extractall(tmp_dir)

        # Find the folder containing the `vieneu` / `vieneu.exe` binary
        exe_name = "vieneu.exe" if platform.system().lower() == "windows" else "vieneu"
        found = next(tmp_dir.rglob(exe_name), None)
        if found is None:
            raise RuntimeError(f"Archive did not contain {exe_name}")
        src_root = found.parent

        install_dir.mkdir(parents=True, exist_ok=True)
        for item in src_root.iterdir():
            target = install_dir / item.name
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)

        bin_file = install_dir / exe_name
        if platform.system().lower() != "windows":
            bin_file.chmod(bin_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        if platform.system().lower() == "darwin":
            subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(install_dir)], check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Install VieNeu-TTS-Rust for HQ AI Studio Gateway")
    parser.add_argument("--tag", default=DEFAULT_TAG, help=f"Release tag (default: {DEFAULT_TAG})")
    parser.add_argument("--model", default="q8", help="Model variant to download (default: q8)")
    parser.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    parser.add_argument("--skip-download-model", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    install_dir = Path(args.install_dir).expanduser()
    bin_file = binary_path(install_dir)

    if not bin_file.is_file() or args.force:
        asset = detect_asset_name()
        url = f"https://github.com/{REPO}/releases/download/{args.tag}/{asset}"
        with tempfile.TemporaryDirectory(prefix="vieneu_dl_") as tmp:
            archive = Path(tmp) / asset
            _download_file(url, archive)
            _extract_archive(archive, install_dir)
        print(f"Installed VieNeu-TTS-Rust binary -> {bin_file}")
    else:
        print(f"VieNeu-TTS-Rust binary already present -> {bin_file}")

    if not args.skip_download_model:
        print(f"Downloading VieNeu-TTS-Rust model `{args.model}` ...")
        subprocess.run(
            [str(bin_file), "download", "--model", args.model],
            cwd=str(install_dir),
            check=True,
        )

    subprocess.run([str(bin_file), "info"], cwd=str(install_dir), check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
