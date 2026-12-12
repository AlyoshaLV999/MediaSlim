# MediaSlim — 媒体瘦身与图像去重工作台

**MediaSlim** 整合了原 `DISK_SPACE_CLEANER`（视频转码、音频转码、图像压缩、`video2sound.py` 视频音频提取）与 `PicMatch`（图像重复扫描、严格验证、人工审核与安全删重），提供统一的 PySide6 深青色极简桌面工作台与统一的用户数据存储。

## 核心功能

### 1. 媒体处理
- **视频转码**：批量转换为 H.265 / AV1（支持 CPU `libx265`/`libsvtav1` 与 NVIDIA NVENC `hevc_nvenc`/`av1_nvenc`），支持场景预设、CRF/CQ、速度档、帧率上限、峰值码率上限、断点续传、智能压缩建议与自动归档。
- **音频转码**：支持 MP3、AAC、Opus、Ogg Vorbis、FLAC、WAV，带可视化采样率/码率档位、断点续传与自动归档。
- **音频提取**（整合自 `video2sound.py`）：从视频文件中无损分离音频流（容器不兼容时自动回退 AAC 192k），也支持输出 AAC / MP3 / OGG / FLAC；可选择保存在源文件同目录或共用输出目录，并在确认提取完成后按设置清理源视频（默认移入回收站）。
- **图像压缩**：支持 JPEG XL、WebP、PNG、JPEG，提供预设与“像素无损”逐字节校验。

### 2. 智能去重（图像 & 视频）
- **图像去重（PicMatch 引擎）**：六阶段流水线（索引图像 → pHash / 颜色直方图指纹 → SQLite 缓存 → 候选检索 → SSIM/MAE/边缘/局部变化严格验证 → 保守两两安全分组），支持并排大图人工审核或自动删重。
- **视频去重**：按 8 个相对时间点抽帧并计算多帧 pHash、颜色直方图与缩略图校验，精准识别同一视频的不同清晰度 / 重编码版本，并按 **分辨率 → 帧率 → 码率 → 文件体积** 自动推荐并保留最高清晰度版本，支持 4 帧缩略拼图预览、调用播放器核对、人工审核或一键清理低清晰度副本（默认移入系统回收站）。

### 3. 结果与工具
- **输出管理**：统一管理共用输出目录文件，支持安全删除与快速发起对比。
- **效果对比**：视频同步双画面播放、音频波形/频谱/频段差异热图、图像同步缩放与 4× 像素差分窗。
- **参数指南 / 设置与日志**：内置参数说明、日志查看与一键导出、去重高级参数配置。

## 安装与启动

需要 Python 3.10+ 及系统 FFmpeg（`ffmpeg` 与 `ffprobe` 需加入 `PATH`）。

```bash
python -m pip install -r requirements.txt
python app.py
```

兼容入口（无参数启动统一桌面端，带参数沿用原 CLI）：

```bash
python video_transcode.py
python video_transcode.py --help
python video2sound.py --help
```

## 用户数据与自动迁移

| 平台 | 统一数据目录 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\MediaSlim` |
| macOS | `~/Library/Application Support/MediaSlim` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/mediaslim` |

目录下包含：
- `data.db`：图像指纹索引与去重待审核数据库
- `settings.json`：转码、提取与图像去重配置
- `queue.json`：各模块任务队列快照
- `checkpoints/`：音视频分段断点缓存
- `logs/`：按次记录的运行日志及导出包

**零丢失自动迁移**：首次启动 `MediaSlim` 时，如目标数据目录尚无对应文件，程序会自动从旧版 `%LOCALAPPDATA%\Picmatch`（通过只读 SQLite 在线备份并做 `PRAGMA quick_check` 校验）及 `%LOCALAPPDATA%\VideoTranscode` 导入已有数据库、配置、队列与断点缓存，并**原封不动保留旧目录文件**。

## 目录结构

- [app.py](app.py)：MediaSlim 统一桌面入口
- [video_transcode.py](video_transcode.py)：原视频转码 CLI / 桌面兼容入口
- [video2sound.py](video2sound.py)：视频音频提取 CLI 入口（复用 `mediaslim.audio.extract`）
- `mediaslim/`：核心包（`storage.py`、`db/`、`config/`、`video/`、`audio/`、`image/`、`media/`、`queue/`、`dedupe/`、`ui/`）
- `tests/`：单元测试与集成测试

## 运行测试

```bash
pytest -v
```
