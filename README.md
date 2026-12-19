<div align="center">
  <img src="docs/logo.svg" width="84" alt="MediaSlim Logo" />
  <h1>MediaSlim</h1>
  <p>统一的桌面端媒体压缩、音频提取与智能图像/视频去重工作台（PySide6 + FFmpeg）</p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/UI-PySide6-41CD52?logo=qt&logoColor=white" alt="PySide6" />
    <img src="https://img.shields.io/badge/Engine-FFmpeg-007808?logo=ffmpeg&logoColor=white" alt="FFmpeg" />
    <img src="https://img.shields.io/badge/License-MIT-0d7365" alt="MIT License" />
  </p>
  <p><strong>中文</strong> | <a href="README_EN.md">English</a></p>
</div>

---

**MediaSlim** 将视频转码、音频转码、视频音频提取、图像压缩、图像/视频智能去重以及多模态效果对比整合到同一个现代化桌面工作台中，帮助你在可控画质与安全删除前提下高效释放磁盘空间。

<div align="center">
  <img src="docs/screenshots/video-transcode-light.png" alt="MediaSlim 视频转码界面（浅色模式）" width="100%" />
</div>

## 界面预览

| 音频转码（深色模式） | 图像压缩（浅色模式） |
| :---: | :---: |
| <img src="docs/screenshots/audio-transcode-dark.png" alt="音频转码界面（深色模式）" /> | <img src="docs/screenshots/image-compress-light.png" alt="图像压缩界面（浅色模式）" /> |
| **视频去重（浅色模式）** | **效果对比（深色模式）** |
| <img src="docs/screenshots/video-dedupe-light.png" alt="视频去重界面（浅色模式）" /> | <img src="docs/screenshots/image-compare-dark.png" alt="图像效果对比界面（深色模式）" /> |

## 核心功能

### 1. 媒体压缩与提取
- **视频转码**：批量转换为 H.265 / AV1（支持 CPU `libx265` / `libsvtav1` 与 NVIDIA NVENC `hevc_nvenc` / `av1_nvenc`），支持场景预设、CRF/CQ、速度档、帧率上限、峰值码率上限、断点续传、智能压缩建议与体积对比自动归档。
- **音频转码**：支持 MP3、AAC、Opus、Ogg Vorbis、FLAC、WAV，提供可视化采样率/码率档位、实时体积估算、并发控制、断点续传与自动归档。
- **视频音频提取**：支持无损直出音频流（容器不兼容时自动回退 AAC 192k），也可转码为 AAC / MP3 / OGG / FLAC；可选输出到源文件同目录或共用输出目录，提取成功后可按设置清理源视频（默认移入回收站）。
- **图像压缩**：支持 JPEG XL、WebP、PNG、JPEG，提供预设档位与“像素无损”逐字节校验。

### 2. 智能去重（图像 & 视频）
- **图像去重**：六阶段保守流水线（索引图像 → pHash / 颜色直方图指纹 → SQLite 缓存 → 候选检索 → SSIM / MAE / 边缘 / 局部窗口严格验证 → 两两安全分组），避免传递链误删，支持并排大图人工审核或自动删重。
- **视频去重**：按 8 个相对时间点抽帧并计算多帧 pHash、颜色直方图与缩略图验证，精准识别同一视频的不同清晰度或重编码版本；默认按 **分辨率 → 帧率 → 码率 → 文件体积** 自动推荐并保留最高清晰度版本，支持 4 帧缩略拼图预览、调用系统播放器核对与人工审核清理。

### 3. 效果对比、输出管理与桌面体验
- **效果对比**：视频双画面同步播放、音频波形/频谱/频段差异热图、图像同步缩放与 4× 像素差分窗。
- **输出管理**：统一浏览共用输出目录文件，支持安全删除、按字节大小排序与一键发起对比。
- **双主题现代 UI**：遵循 Apple HIG 风格，内置浅色/深色/跟随系统三种外观，通过 WCAG 2.1 AA 对比度校验，支持响应式折叠侧边栏、拖拽导入与原生菜单快捷键（`Ctrl+1`–`9`、`Ctrl+B`、`Ctrl+,`、`F11` 等）。

## 环境要求与安装

- **Python** 3.10+
- **FFmpeg**（`ffmpeg` 与 `ffprobe` 需加入系统 `PATH`）

```bash
git clone https://github.com/AlyoshaLV999/MediaSlim.git
cd MediaSlim
python -m pip install -r requirements.txt
python app.py
```

也支持直接通过命令行运行兼容入口：

```bash
# 无参数启动统一桌面端，带参数沿用视频转码 CLI
python video_transcode.py --help

# 视频音频提取 CLI
python video2sound.py --help
```

## 打包独立可执行文件

项目内置 [build.py](build.py)，可基于 PyInstaller 生成 Windows 独立可执行文件：

```bash
python -m pip install pyinstaller
python build.py
```

常用参数：
- `--bundle-ffmpeg`：将 `PATH` 中的 `ffmpeg` / `ffprobe` 一并打包进产物
- `--onedir`：输出为目录模式而非单文件 `.exe`
- `--console`：保留控制台窗口用于调试日志查看

## 用户数据与安全机制

| 平台 | 数据目录 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\MediaSlim` |
| macOS | `~/Library/Application Support/MediaSlim` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/mediaslim` |

目录内包含 `data.db`（去重指纹与待审核数据库）、`settings.json`（模块配置）、`queue.json`（任务队列快照）、`checkpoints/`（断点缓存）与 `logs/`（运行日志）。

> [!NOTE]
> 所有自动删重与源视频清理操作**默认移入系统回收站**而非永久删除；首次启动时若检测到旧版 `Picmatch` / `VideoTranscode` 数据目录，会自动通过只读 SQLite 在线备份与校验完成迁移，并完整保留旧目录文件。

## 目录结构

```text
MediaSlim/
├── app.py                  # 统一桌面端入口
├── build.py                # PyInstaller 打包脚本（含品牌图标生成）
├── video_transcode.py      # 视频转码 CLI / 桌面兼容入口
├── video2sound.py          # 视频音频提取 CLI 入口
├── mediaslim/              # 核心业务包
│   ├── audio/              # 音频转码、提取与可视化
│   ├── config/             # 预设与配置管理
│   ├── db/                 # SQLite 指纹与分组数据库
│   ├── dedupe/             # 图像与视频去重引擎
│   ├── image/              # 图像探测与压缩
│   ├── media/              # 媒体元数据与压缩建议
│   ├── queue/              # 任务队列与后台线程
│   ├── ui/                 # PySide6 双主题桌面界面与效果对比
│   ├── video/              # 视频转码、断点续传与归档
│   └── storage.py          # 跨平台数据目录与旧数据自动迁移
└── tests/                  # 单元测试与 GUI 冒烟测试
```

## 运行测试

```bash
python -m pip install -e ".[dev]"
pytest -v
```
