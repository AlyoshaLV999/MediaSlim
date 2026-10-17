# 视频转码初版

## 安装与启动

使用 Python 3.10 或更高版本，安装系统 FFmpeg（`ffmpeg` 和 `ffprobe` 均需在 `PATH` 中）。

```bash
python -m pip install -r transcode/requirements.txt
python video_transcode.py
```

在项目根目录执行。带原有命令行参数时沿用 CLI，例如：

```bash
python video_transcode.py --path /path/to/video.mp4 --codec h265 --no-delete
```

`python video_transcode.py --help` 查看完整 CLI 参数；CLI 进度条可选装 `tqdm`。图形界面输出 H.265 或 AV1 编码的 MP4，支持场景预设、可编辑的 CRF、速度、帧率上限和峰值码率、队列、进度、暂停/恢复、停止、自动或手动归档，以及视频首帧附近的缩略图。AV1 的速度名称会转换为 libsvtav1 接受的数值 preset；CLI 也允许直接传入 0–13。

## 队列与归档

- 任务加入时固定编码、CRF、速度、帧率上限、峰值码率、输出目录和归档选项；更改控件只影响以后加入的任务。选场景会填入推荐值，之后可以逐项覆盖。帧率填 0 表示保持原帧率，峰值码率留空表示不限（设置的上限若高于源码率，会按原有规则跳过）。每次只转码一个任务。
- 开始/暂停/停止操作针对所选任务；全部开始/全部暂停处理整条队列。暂停会暂停当前 FFmpeg 进程；停止清理未完成的输出文件。失败或停止的任务可以再次开始。
- 默认勾选“保留原文件”。归档时只在输出更小且通过校验后移至源文件目录，保留原视频。若输出未变小，两个文件都会保留，转码结果留在临时输出目录并标记为未归档。若取消勾选，归档可能替换或删除原视频；输出未变小时会丢弃转码结果并保留原视频。
- 未开启“自动归档”时，可选中已完成的任务执行“归档所选”。任务队列仅保留在本次运行内，设置和日志保存在用户数据目录，Windows 为 `%LOCALAPPDATA%/VideoTranscode`。
- 无法读取封面、FFmpeg 未安装或缺少相应编码器时会显示任务或状态错误；封面失败不影响视频导入。关闭运行中的窗口会询问是否停止当前任务。

项目根目录仅含 `video_transcode.py` 一个 Python 入口。核心代码位于 `transcode/`：`core.py` 负责媒体规则，`process.py` 负责转码和进程控制，`archive.py` 负责归档，`cli.py` 保留命令行流程，`gui.py` 负责界面和队列。
