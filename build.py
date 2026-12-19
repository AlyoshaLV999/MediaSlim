"""Build script for packaging MediaSlim into a standalone Windows executable."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

APP_NAME = "MediaSlim"
ROOT_DIR = Path(__file__).resolve().parent
ENTRY_SCRIPT = ROOT_DIR / "app.py"
BUILD_DIR = ROOT_DIR / "build"
DIST_DIR = ROOT_DIR / "dist"
DEFAULT_ICON_PATH = BUILD_DIR / f"{APP_NAME}.ico"
ICON_SIZES = (256, 128, 64, 48, 32, 24, 16)


def generate_app_icon(output_path: Path = DEFAULT_ICON_PATH) -> Path:
    """Render MediaSlim's vector brand logo into a multi-resolution Windows .ico."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PIL import Image
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPen

    app = QGuiApplication.instance() or QGuiApplication([])
    _ = app  # Keep QGuiApplication alive while QPainter renders.

    output_path.parent.mkdir(parents=True, exist_ok=True)
    rendered: list[Image.Image] = []
    bg_color = QColor("#0d7365")
    fg_color = QColor("#ffffff")

    for size in ICON_SIZES:
        image = QImage(size, size, QImage.Format.Format_RGBA8888)
        image.fill(Qt.GlobalColor.transparent)

        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scale = size / 24.0
        painter.scale(scale, scale)

        # Rounded-square app badge matching MediaSlim's teal accent.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_color)
        painter.drawRoundedRect(QRectF(1.0, 1.0, 22.0, 22.0), 5.2, 5.2)

        # Center and scale the 24x24 brand glyph inside the badge.
        painter.translate(12.0, 12.0)
        painter.scale(0.76, 0.76)
        painter.translate(-12.0, -12.5)

        pen = QPen(fg_color, 1.85)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        painter.drawRoundedRect(QRectF(7.0, 4.0, 14.0, 13.0), 2.5, 2.5)
        front = QRectF(3.0, 8.0, 14.0, 13.0)
        painter.setBrush(bg_color)
        painter.drawRoundedRect(front, 2.5, 2.5)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QRectF(6.5, 11.0, 2.2, 2.2))
        painter.drawLine(6, 18, 10, 14)
        painter.drawLine(10, 14, 14, 18)
        painter.end()

        rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
        buf = bytes(rgba.constBits())
        pil_img = Image.frombytes(
            "RGBA", (size, size), buf, "raw", "RGBA", rgba.bytesPerLine(), 1
        )
        rendered.append(pil_img)

    rendered[0].save(
        output_path,
        format="ICO",
        append_images=rendered[1:],
    )
    return output_path


def _find_ffmpeg_binaries() -> list[Path]:
    """Locate ffmpeg and ffprobe executables on PATH for optional bundling."""
    binaries: list[Path] = []
    for tool in ("ffmpeg", "ffprobe"):
        found = shutil.which(tool)
        if not found:
            raise FileNotFoundError(
                f"Cannot bundle {tool}: executable not found on PATH."
            )
        binaries.append(Path(found))
    return binaries


def build_pyinstaller_args(
    *,
    onedir: bool = False,
    console: bool = False,
    bundle_ffmpeg: bool = False,
    clean: bool = True,
    icon_path: Path | None = None,
) -> list[str]:
    """Construct the PyInstaller CLI argument list."""
    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--name",
        APP_NAME,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(BUILD_DIR / "pyinstaller"),
        "--specpath",
        str(BUILD_DIR),
        "--paths",
        str(ROOT_DIR),
        "--collect-submodules",
        "mediaslim",
        "--exclude-module",
        "pytest",
    ]
    if clean:
        args.append("--clean")
    if icon_path is not None:
        args.extend(["--icon", str(icon_path)])
    args.append("--onedir" if onedir else "--onefile")
    args.append("--console" if console else "--windowed")

    if bundle_ffmpeg:
        for binary in _find_ffmpeg_binaries():
            args.extend(["--add-binary", f"{binary};."])

    args.append(str(ENTRY_SCRIPT))
    return args


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line options for the MediaSlim packager."""
    parser = argparse.ArgumentParser(
        description="Package MediaSlim into a standalone executable with PyInstaller."
    )
    parser.add_argument(
        "--onedir",
        action="store_true",
        help="Build a directory bundle instead of a single-file executable.",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        help="Keep a console window attached for diagnostic output.",
    )
    parser.add_argument(
        "--bundle-ffmpeg",
        action="store_true",
        help="Bundle ffmpeg and ffprobe from PATH into the packaged output.",
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="Reuse existing PyInstaller build cache instead of cleaning first.",
    )
    parser.add_argument(
        "--icon",
        type=Path,
        default=None,
        help="Custom .ico file for the executable (defaults to rendered brand logo).",
    )
    parser.add_argument(
        "--no-icon",
        action="store_true",
        help="Do not embed an application icon in the executable.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run PyInstaller to build MediaSlim and report the generated artifact."""
    options = parse_args(argv)
    if not ENTRY_SCRIPT.is_file():
        print(f"Entry script not found: {ENTRY_SCRIPT}", file=sys.stderr)
        return 1

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print(
            "PyInstaller is not installed in the active Python environment.\n"
            "Install it with: python -m pip install pyinstaller",
            file=sys.stderr,
        )
        return 1

    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    icon_path: Path | None = None
    if not options.no_icon:
        if options.icon is not None:
            if not options.icon.is_file():
                print(f"Icon file not found: {options.icon}", file=sys.stderr)
                return 1
            icon_path = options.icon
        else:
            icon_path = generate_app_icon(DEFAULT_ICON_PATH)
            print(f"Generated app icon: {icon_path}")

    cmd = build_pyinstaller_args(
        onedir=options.onedir,
        console=options.console,
        bundle_ffmpeg=options.bundle_ffmpeg,
        clean=not options.no_clean,
        icon_path=icon_path,
    )
    print("Running:", " ".join(cmd))
    result = subprocess.run(cmd, cwd=ROOT_DIR)
    if result.returncode != 0:
        return result.returncode

    artifact = (
        DIST_DIR / APP_NAME / f"{APP_NAME}.exe"
        if options.onedir
        else DIST_DIR / f"{APP_NAME}.exe"
    )
    if artifact.is_file():
        size_mb = artifact.stat().st_size / (1024 * 1024)
        print(f"Built executable: {artifact} ({size_mb:.1f} MB)")
    else:
        print(f"Build finished. Check output in: {DIST_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
