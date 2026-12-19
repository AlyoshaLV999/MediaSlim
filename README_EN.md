<div align="center">
  <img src="docs/logo.svg" width="84" alt="MediaSlim Logo" />
  <h1>MediaSlim</h1>
  <p>Unified desktop toolkit for media compression, audio extraction, and intelligent image &amp; video deduplication (PySide6 + FFmpeg)</p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/UI-PySide6-41CD52?logo=qt&logoColor=white" alt="PySide6" />
    <img src="https://img.shields.io/badge/Engine-FFmpeg-007808?logo=ffmpeg&logoColor=white" alt="FFmpeg" />
    <img src="https://img.shields.io/badge/License-MIT-0d7365" alt="MIT License" />
  </p>
  <p><a href="README.md">中文</a> | <strong>English</strong></p>
</div>

---

**MediaSlim** brings batch video/audio transcoding, lossless audio extraction, image compression, intelligent image &amp; video deduplication, and side-by-side comparison into a single modern desktop workbench—helping you reclaim disk space safely without guessing at quality trade-offs.

<div align="center">
  <img src="docs/screenshots/video-transcode-light.png" alt="MediaSlim Video Transcode (Light Mode)" width="100%" />
</div>

## Screenshots

| Audio Transcode (Dark Mode) | Image Compression (Light Mode) |
| :---: | :---: |
| <img src="docs/screenshots/audio-transcode-dark.png" alt="Audio Transcode (Dark Mode)" /> | <img src="docs/screenshots/image-compress-light.png" alt="Image Compression (Light Mode)" /> |
| **Video Deduplication (Light Mode)** | **Visual Comparison (Dark Mode)** |
| <img src="docs/screenshots/video-dedupe-light.png" alt="Video Deduplication (Light Mode)" /> | <img src="docs/screenshots/image-compare-dark.png" alt="Visual Comparison (Dark Mode)" /> |

## Features

### 1. Media Compression & Extraction
- **Video Transcoding**: Batch convert to H.265 / AV1 (CPU `libx265` / `libsvtav1` and NVIDIA NVENC `hevc_nvenc` / `av1_nvenc`), with scene presets, CRF/CQ, speed presets, frame-rate and peak-bitrate caps, resumable checkpoints, smart compression advice, and size-based auto-archiving.
- **Audio Transcoding**: Convert between MP3, AAC, Opus, Ogg Vorbis, FLAC, and WAV with visual sample-rate/bitrate selectors, live output size projections, configurable concurrency, resumable checkpoints, and auto-archiving.
- **Audio Extraction**: Stream-copy audio losslessly from videos (falling back to AAC 192k when the container is incompatible) or encode directly to AAC / MP3 / OGG / FLAC. Save alongside source files or into a shared output directory, with optional Recycle Bin cleanup of source videos after success.
- **Image Compression**: Batch convert to JPEG XL, WebP, PNG, or JPEG with presets and byte-for-byte lossless pixel verification.

### 2. Intelligent Deduplication (Images & Videos)
- **Image Deduplication**: Six-stage conservative pipeline (index → pHash / color-histogram fingerprints → SQLite cache → candidate lookup → strict SSIM / MAE / edge / local-window verification → pairwise safe grouping) to avoid transitive false positives, with side-by-side manual review or automated cleanup.
- **Video Deduplication**: Samples 8 relative timestamps per video for multi-frame pHash, color histogram, and thumbnail verification to detect re-encoded or multi-resolution copies of the same clip. Automatically ranks and recommends keeping the highest-quality version by **resolution → frame rate → bitrate → file size**, with 4-frame contact sheets, external player preview, and review dialogs.

### 3. Comparison, Output Management & Desktop UX
- **Side-by-Side Comparison**: Synchronized dual video playback, audio waveform / spectrogram / spectral-difference heatmaps, and synchronized zoomable image comparison with a 4× pixel-difference loupe.
- **Output Manager**: Browse the shared output directory, sort accurately by byte count, safely delete files, or launch a comparison against the original source in one click.
- **Dual-Theme Desktop UI**: Clean Apple HIG-inspired interface with Light, Dark, and System appearances verified for WCAG 2.1 AA contrast, collapsible responsive sidebar, drag-and-drop import, and native menu shortcuts (`Ctrl+1`–`9`, `Ctrl+B`, `Ctrl+,`, `F11`).

## Installation & Usage

Requires **Python 3.10+** and **FFmpeg** (`ffmpeg` and `ffprobe` available on `PATH`).

```bash
git clone https://github.com/AlyoshaLV999/MediaSlim.git
cd MediaSlim
python -m pip install -r requirements.txt
python app.py
```

CLI compatibility entry points are also included:

```bash
# Launches desktop UI without arguments; runs CLI with arguments
python video_transcode.py --help

# Video-to-audio extraction CLI
python video2sound.py --help
```

## Packaging a Standalone Executable

Use [build.py](build.py) to bundle MediaSlim into a standalone Windows executable via PyInstaller:

```bash
python -m pip install pyinstaller
python build.py
```

Useful flags:
- `--bundle-ffmpeg`: Bundles `ffmpeg` and `ffprobe` from `PATH` into the output
- `--onedir`: Builds a directory bundle instead of a single-file `.exe`
- `--console`: Keeps a console window attached for diagnostic logs

## User Data & Safety

| Platform | Data Directory |
| --- | --- |
| Windows | `%LOCALAPPDATA%\MediaSlim` |
| macOS | `~/Library/Application Support/MediaSlim` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/mediaslim` |

Stores `data.db` (fingerprints and pending review groups), `settings.json`, `queue.json` (task queue snapshots), `checkpoints/` (resumable segments), and `logs/`.

> [!NOTE]
> Automated deduplication and source-video cleanup **move files to the OS Recycle Bin by default** rather than permanently deleting them. On first launch, legacy `Picmatch` / `VideoTranscode` data is migrated via read-only SQLite online backup with integrity checks while leaving the original directories untouched.

## Project Structure

```text
MediaSlim/
├── app.py                  # Unified desktop entry point
├── build.py                # PyInstaller packager with brand icon generator
├── video_transcode.py      # Video transcode CLI / desktop compatibility shim
├── video2sound.py          # Video-to-audio extraction CLI
├── mediaslim/              # Core application package
│   ├── audio/              # Audio transcoding, extraction, visualization
│   ├── config/             # Presets and persisted settings
│   ├── db/                 # SQLite fingerprint and group storage
│   ├── dedupe/             # Image and video deduplication engines
│   ├── image/              # Image probing and compression
│   ├── media/              # Metadata inspection and compression advice
│   ├── queue/              # Task queues and background workers
│   ├── ui/                 # PySide6 dual-theme UI and comparison views
│   ├── video/              # Video transcoding, resume checkpoints, archiving
│   └── storage.py          # Cross-platform paths and legacy DB migration
└── tests/                  # Unit and GUI smoke test suite
```

## Running Tests

```bash
python -m pip install -e ".[dev]"
pytest -v
```
