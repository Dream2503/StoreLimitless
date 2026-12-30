"""Install and launch optional external programs such as FFmpeg."""

from __future__ import annotations

import os
import platform
import shutil
from os import chmod
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired, run
from urllib import request
from zipfile import ZipFile

from core.config import IS_ANDROID, TRANSFER_PATH
from core.storage import Binaries
from core.utils import write_log
from core.utils.process_env import host_process_env


def get_ffmpeg_path() -> Path:
    """Return FFmpeg's path, installing FFmpeg and FFprobe when either is missing."""

    if IS_ANDROID:
        raise RuntimeError(
            "The Android app does not install desktop FFmpeg/FFprobe packages. "
            "YouTube imports use a muxed format or native AVC/AAC muxing through "
            "Android MediaExtractor and MediaMuxer."
        )

    ffmpeg_executable: str | None = shutil.which("ffmpeg")
    ffprobe_executable: str | None = shutil.which("ffprobe")

    if ffmpeg_executable is not None and ffprobe_executable is not None:
        return Path(ffmpeg_executable)

    system: str = platform.system()

    if system == "Windows":
        ffmpeg_dir: Path = Path.home() / "AppData" / "Local" / "StoreLimitless" / "ffmpeg"
        ffmpeg_path: Path = ffmpeg_dir / "ffmpeg.exe"
        ffprobe_path: Path = ffmpeg_dir / "ffprobe.exe"

        # Prefer a system installation only when both required tools are available.
        if ffmpeg_path.is_file() and ffprobe_path.is_file():
            write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"Using bundled FFmpeg and FFprobe from: {ffmpeg_dir}")
            return ffmpeg_path

        write_log(
            "INFO", Binaries, "GET_FFMPEG_PATH", "server",
            "FFmpeg or FFprobe is missing. Downloading and installing both tools...",
        )
        ffmpeg_dir.mkdir(parents=True, exist_ok=True)
        archive: Path = ffmpeg_dir / "ffmpeg.zip"

        try:
            request.urlretrieve("https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip", archive)

            with ZipFile(archive) as zip_file:
                ffmpeg_files: list[str] = [
                    name for name in zip_file.namelist() if name.endswith("/bin/ffmpeg.exe")
                ]
                ffprobe_files: list[str] = [
                    name for name in zip_file.namelist() if name.endswith("/bin/ffprobe.exe")
                ]

                if not ffmpeg_files or not ffprobe_files:
                    raise RuntimeError("The FFmpeg archive must contain both ffmpeg.exe and ffprobe.exe.")

                with zip_file.open(ffmpeg_files[0]) as source:
                    ffmpeg_path.write_bytes(source.read())

                with zip_file.open(ffprobe_files[0]) as source:
                    ffprobe_path.write_bytes(source.read())
        finally:
            archive.unlink(missing_ok=True)

        if not ffmpeg_path.is_file() or not ffprobe_path.is_file():
            raise RuntimeError(
                "FFmpeg installation did not provide both executables. "
                "Please install FFmpeg and FFprobe manually."
            )

        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFmpeg installed at: {ffmpeg_path}")
        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFprobe installed at: {ffprobe_path}")
        return ffmpeg_path

    if system == "Linux":
        write_log(
            "INFO", Binaries, "GET_FFMPEG_PATH", "server",
            "FFmpeg or FFprobe is missing. Installing the FFmpeg package, which provides both tools...",
        )
        is_root: bool = hasattr(os, "geteuid") and os.geteuid() == 0
        # Avoid hanging a server request on an interactive sudo password prompt.
        apt_prefix: list[str] = [] if is_root else ["sudo", "-n"]

        try:
            run(apt_prefix + ["apt-get", "update"], check=True, timeout=180, env=host_process_env())
            run(apt_prefix + ["apt-get", "install", "-y", "ffmpeg"], check=True, timeout=180, env=host_process_env())

        except (CalledProcessError, FileNotFoundError, TimeoutExpired) as error:
            raise RuntimeError(
                "FFmpeg and FFprobe are required for track-aware streaming, but StoreLimitless "
                "could not install them automatically. Please install them manually by running:\n"
                "sudo apt-get update && sudo apt-get install -y ffmpeg"
            ) from error

        ffmpeg_executable = shutil.which("ffmpeg")
        ffprobe_executable = shutil.which("ffprobe")

        if ffmpeg_executable is None or ffprobe_executable is None:
            raise RuntimeError(
                "The FFmpeg package was installed, but both ffmpeg and ffprobe must be available in PATH."
            )

        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFmpeg available at: {ffmpeg_executable}")
        write_log("INFO", Binaries, "GET_FFMPEG_PATH", "server", f"FFprobe available at: {ffprobe_executable}")
        return Path(ffmpeg_executable)

    raise RuntimeError(
        f"Automatic FFmpeg and FFprobe installation is not supported on {system}. "
        "Please install both tools and make sure they are available in PATH."
    )
