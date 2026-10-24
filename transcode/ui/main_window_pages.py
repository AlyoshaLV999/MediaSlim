"""Build the application pages and their controls."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal, QUrl, QSize
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QToolButton, QScrollArea, QSpinBox,
    QStackedWidget, QTableWidget, QTextBrowser, QVBoxLayout,
    QWidget, QHeaderView, QAbstractItemView,
)

from transcode.ui.audio_panel import AudioPanel
from transcode.ui.image_panel import ImagePanel
from transcode.ui.compare.image import ImageCompareWidget

try:
    from transcode.ui.compare.panel import ComparePanel
    COMPARE_AVAILABLE = True
except ImportError as error:
    if error.name not in {"PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets"}:
        raise
    COMPARE_AVAILABLE = False

    class ComparePanel(QWidget):
        """Keep the existing queue usable when optional Qt Multimedia is absent."""

        fullscreen_requested = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.source_path: Path | None = None
            self.output_path: Path | None = None
            self.is_audio = False
            self.is_image = False
            self.source_path = self.output_path = None
            self.image_compare = ImageCompareWidget()
            self.status = QLabel("音视频对比需要完整的 PySide6 QtMultimedia 组件。")
            self.status.setWordWrap(True)
            self.fullscreen_button = QPushButton("全屏不可用")
            self.fullscreen_button.setEnabled(False)
            layout = QVBoxLayout(self)
            layout.addWidget(self.status)
            layout.addWidget(self.image_compare)
            self.image_compare.hide()
            layout.addStretch()

        def load_pair(self, source: Path, output: Path, fps: float | None = None) -> None:
            if source.suffix.lower() in IMAGE_EXTENSIONS and output.suffix.lower() in IMAGE_EXTENSIONS:
                self.source_path, self.output_path = source, output
                self.is_image = True
                self.status.hide()
                self.image_compare.show()
                self.image_compare.load_pair(source, output)
            else:
                self.status.setText("音视频对比需要完整的 PySide6 QtMultimedia 组件。")

        def pause(self) -> None:
            pass

        def clear(self) -> None:
            self.image_compare.clear()
            self.image_compare.hide()
            self.status.show()
            self.source_path = self.output_path = None
            self.is_image = False

        def shutdown(self) -> bool:
            return self.image_compare.shutdown()

from transcode.video.core import DEFAULT_CRF, DEFAULT_PRESET, VIDEO_PROFILES
from transcode.config.presets import METHOD_PRESETS
from transcode.ui.guide import REFERENCE_FFMPEG_VERSION, guide_markdown
from transcode.ui.output_view import OutputPanel
from transcode.ui.parallel_controls import parallelism_controls
from transcode.ui.video_cell import VideoCellDelegate
from transcode.image.core import IMAGE_EXTENSIONS


class MainWindowPages:
    """Page construction shared by the main window."""

    def _build_ui(self) -> None:
        host = QWidget()
        outer = QHBoxLayout(host)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        nav = QVBoxLayout()
        brand = QLabel("视频转码")
        brand.setStyleSheet("font-size: 17px; font-weight: 650; padding: 8px 4px;")
        nav.addWidget(brand)
        tasks_button = QPushButton("视频队列")
        audio_button = QPushButton("音频任务")
        image_button = QPushButton("图像转换")
        output_button = QPushButton("输出")
        compare_button = QPushButton("转换对比")
        settings_button = QPushButton("设置与日志")
        guide_button = QPushButton("参数指南")
        tasks_button.setCheckable(True)
        audio_button.setCheckable(True)
        image_button.setCheckable(True)
        output_button.setCheckable(True)
        compare_button.setCheckable(True)
        settings_button.setCheckable(True)
        guide_button.setCheckable(True)
        tasks_button.setChecked(True)
        tasks_button.clicked.connect(lambda: self.pages.setCurrentIndex(0))
        audio_button.clicked.connect(lambda: self.pages.setCurrentIndex(5))
        image_button.clicked.connect(lambda: self.pages.setCurrentIndex(6))
        output_button.clicked.connect(lambda: self.pages.setCurrentIndex(1))
        compare_button.clicked.connect(lambda: self.pages.setCurrentIndex(2))
        settings_button.clicked.connect(lambda: self.pages.setCurrentIndex(3))
        guide_button.clicked.connect(lambda: self.pages.setCurrentIndex(4))
        nav.addWidget(tasks_button)
        nav.addWidget(audio_button)
        nav.addWidget(image_button)
        nav.addWidget(output_button)
        nav.addWidget(compare_button)
        nav.addWidget(guide_button)
        nav.addStretch()
        nav.addWidget(settings_button)
        nav_host = QWidget()
        nav_host.setFixedWidth(128)
        nav_host.setLayout(nav)
        self.nav_host = nav_host
        outer.addWidget(nav_host)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._task_page())
        self.output_panel = OutputPanel()
        self.output_path = self.output_panel.output_path
        self.output_panel.directory_changed.connect(self._apply_output_directory)
        self.output_panel.file_deleting.connect(self._release_comparison_file)
        self.output_panel.file_deleted.connect(self._output_deleted)
        self.output_panel.compare_requested.connect(self._open_comparison)
        self.output_panel.status_message.connect(self.statusBar().showMessage)
        self.pages.addWidget(self.output_panel)
        self.compare_panel = ComparePanel()
        self.compare_panel.fullscreen_requested.connect(self._toggle_compare_fullscreen)
        self.pages.addWidget(self.compare_panel)
        self.pages.addWidget(self._settings_page())
        self.pages.addWidget(self._guide_page())
        self.audio_panel = AudioPanel(self.output_panel.directory)
        self.audio_panel.status_message.connect(self.statusBar().showMessage)
        self.audio_panel.sources_changed.connect(self._sync_output_sources)
        self.audio_panel.activity_changed.connect(self._sync_output_busy)
        self.audio_panel.output_changed.connect(self._refresh_comparison_pairs)
        self.audio_panel.queue_changed.connect(self._refresh_comparison_pairs)
        self.pages.addWidget(self.audio_panel)
        self.image_panel = ImagePanel(self.output_panel.directory)
        self.image_panel.status_message.connect(self.statusBar().showMessage)
        self.image_panel.sources_changed.connect(self._sync_output_sources)
        self.image_panel.activity_changed.connect(self._sync_output_busy)
        self.image_panel.output_changed.connect(self._refresh_comparison_pairs)
        self.image_panel.queue_changed.connect(self._refresh_comparison_pairs)
        self.pages.addWidget(self.image_panel)
        escape = QShortcut(QKeySequence("Escape"), self)
        escape.activated.connect(self._leave_compare_fullscreen)
        def navigate(index: int) -> None:
            tasks_button.setChecked(index == 0)
            audio_button.setChecked(index == 5)
            image_button.setChecked(index == 6)
            output_button.setChecked(index == 1)
            compare_button.setChecked(index == 2)
            settings_button.setChecked(index == 3)
            guide_button.setChecked(index == 4)
            if index == 1:
                self.output_panel.schedule_refresh()
            if index != 2:
                self.compare_panel.pause()
        self.pages.currentChanged.connect(navigate)
        outer.addWidget(self.pages, 1)
        self.setCentralWidget(host)
        self.statusBar().showMessage("添加视频或目录，选择任务后开始")
        self.setStyleSheet("""
            QMainWindow, QWidget { background: #f6f8fb; color: #17212d; }
            QGroupBox { background: #fff; border: 1px solid #8996a6;
                        border-radius: 6px; margin-top: 11px; padding-top: 7px;
                        font-weight: 600; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
            QPushButton, QToolButton { min-height: 28px; padding: 2px 9px; background: #fff;
                          border: 1px solid #8291a3; border-radius: 5px; }
            QToolButton { min-height: 0px; padding: 0; }
            QPushButton:hover, QToolButton:hover { background: #e4edf8; }
            QPushButton:pressed, QToolButton:pressed { background: #c8dcf3; }
            QPushButton:checked { color: #fff; background: #20549a; border-color: #20549a; }
            QPushButton:disabled, QToolButton:disabled { color: #526070; background: #e6e9ed; border-color: #a2aab3; }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTableWidget, QTextBrowser {
                background: #fff; color: #17212d; border: 1px solid #8291a3; border-radius: 4px;
            }
            QPushButton:focus, QToolButton:focus, QLineEdit:focus, QComboBox:focus, QSpinBox:focus,
            QDoubleSpinBox:focus, QTableWidget:focus { border: 2px solid #20549a; }
            QTableWidget { gridline-color: #a8abb0; }
        """)

    def _task_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(8)
        heading = QLabel("视频队列")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        source_row = QHBoxLayout()
        self.add_file = QPushButton("＋ 添加视频")
        self.add_folder = QPushButton("＋ 添加目录")
        self.recursive = QCheckBox("包括子目录")
        self.skip_matching = QPushButton("跳过同编码")
        self.skip_matching.setCheckable(True)
        self.skip_matching.setToolTip(
            "启用后自动跳过源视频与目标编码相同的任务；关闭后正常转码。"
        )
        self.auto_archive = QPushButton("自动归档")
        self.auto_archive.setCheckable(True)
        self.auto_archive.setToolTip(
            "加入队列时保存此选项；转码后若文件更小则替换源视频，"
            "否则删除转码结果并保留源视频。"
        )
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(1)
        self.max_parallel_tasks.setToolTip("最多同时运行的视频转码或归档任务；默认 1 个")
        self.max_parallel_tasks.setAccessibleName("视频队列最大并发数")
        self.add_file.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.skip_matching.toggled.connect(self._set_skip_matching_codec)
        for widget in (self.add_file, self.add_folder, self.recursive,
                       self.skip_matching, self.auto_archive, QLabel("最大并发数"),
                       parallelism_controls(self.max_parallel_tasks)):
            source_row.addWidget(widget)
        source_row.addStretch()
        layout.addLayout(source_row)
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 2, 0)
        controls_layout.setSpacing(6)
        encoding = QGroupBox("输出封装与编码")
        encoding_layout = QVBoxLayout(encoding)
        encoding_layout.setSpacing(6)
        container_row = QHBoxLayout()
        container_row.setSpacing(6)
        container_row.addWidget(QLabel("封装格式"))
        self.container = QButtonGroup(self)
        for identifier, label, tooltip in (
            (0, "MP4", "输出 MP4；文本字幕会转为 mov_text，图像字幕不支持"),
            (1, "MKV", "输出 Matroska；保留源字幕轨道及其编码"),
            (2, "匹配源", "保持每个源文件自己的容器格式和扩展名，例如 MOV、MP4、MKV、FLV"),
        ):
            button = QPushButton(label)
            button.setCheckable(True)
            button.setToolTip(tooltip)
            self.container.addButton(button, identifier)
            container_row.addWidget(button)
        self.container.button(0).setChecked(True)
        self.container.idClicked.connect(lambda _identifier: self._save_settings())
        container_row.addStretch()
        encoding_layout.addLayout(container_row)

        format_row = QHBoxLayout()
        format_row.setSpacing(6)
        format_row.addWidget(QLabel("视频编码"))
        self.codec = QButtonGroup(self)
        for identifier, label in ((0, "H.265"), (1, "AV1")):
            button = QPushButton(label)
            button.setCheckable(True)
            self.codec.addButton(button, identifier)
            format_row.addWidget(button)
        self.codec.button(0).setChecked(True)
        self.codec.idClicked.connect(self._apply_method)
        format_row.addSpacing(10)
        format_row.addWidget(QLabel("内容场景"))
        self.profile = QComboBox()
        self.profile.addItem("默认（原帧率）", None)
        for key in sorted(VIDEO_PROFILES):
            self.profile.addItem(key, key)
        self.profile.setFixedWidth(155)
        format_row.addWidget(self.profile)
        format_row.addStretch()
        encoding_layout.addLayout(format_row)
        method_row = QHBoxLayout()
        method_row.setSpacing(6)
        method_row.addWidget(QLabel("编码方案"))
        self.method = QButtonGroup(self)
        self.method_buttons: dict[str, QPushButton] = {}
        for identifier, (key, preset) in enumerate(METHOD_PRESETS.items()):
            button = QPushButton(preset.label)
            button.setCheckable(True)
            button.setProperty("method", key)
            button.setToolTip(preset.description)
            self.method.addButton(button, identifier)
            self.method_buttons[key] = button
            method_row.addWidget(button)
        self.method_buttons["cpu-balanced"].setChecked(True)
        self.method.idClicked.connect(self._apply_method)
        method_row.addStretch()
        encoding_layout.addLayout(method_row)
        controls_layout.addWidget(encoding)

        tuning = QGroupBox("画质与压缩限制")
        tuning_layout = QVBoxLayout(tuning)
        tuning_layout.setSpacing(6)
        quality_row = QHBoxLayout()
        quality_row.setSpacing(6)
        self.quality_label = QLabel("质量 CRF")
        quality_row.addWidget(self.quality_label)
        self.crf = QSpinBox()
        self.crf.setRange(0, 63)
        self.crf.setValue(DEFAULT_CRF)
        self.crf.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.crf.setFixedSize(48, 40)
        self.crf.setAlignment(Qt.AlignmentFlag.AlignCenter)
        quality_row.addWidget(self.crf)
        quality_steps = QVBoxLayout()
        quality_steps.setSpacing(0)
        for attribute, arrow, hint, action in (
            ("quality_up", Qt.ArrowType.UpArrow, "增加 CRF/CQ 数值", self.crf.stepUp),
            ("quality_down", Qt.ArrowType.DownArrow, "降低 CRF/CQ 数值", self.crf.stepDown),
        ):
            button = QToolButton()
            button.setArrowType(arrow)
            button.setFixedSize(26, 20)
            button.setToolTip(hint)
            button.setAccessibleName(hint)
            button.clicked.connect(action)
            setattr(self, attribute, button)
            quality_steps.addWidget(button)
        quality_row.addLayout(quality_steps)
        self.crf.valueChanged.connect(self._update_quality_buttons)
        self._update_quality_buttons()
        quality_row.addSpacing(10)
        quality_row.addWidget(QLabel("编码速度"))
        self.speed_preset = QComboBox()
        self.speed_preset.addItems([
            "ultrafast", "superfast", "veryfast", "faster", "fast",
            "medium", "slow", "slower", "veryslow",
        ])
        self.speed_preset.setCurrentText(DEFAULT_PRESET)
        self.speed_preset.setFixedWidth(112)
        quality_row.addWidget(self.speed_preset)
        quality_row.addStretch()
        tuning_layout.addLayout(quality_row)

        fps_row = QHBoxLayout()
        fps_row.setSpacing(6)
        fps_row.addWidget(QLabel("帧率上限"))
        self.fps_choices = QButtonGroup(self)
        for identifier, label in ((0, "原帧率"), (24, "24"), (30, "30"), (60, "60"), (-2, "自定义")):
            button = QPushButton(label)
            button.setCheckable(True)
            self.fps_choices.addButton(button, identifier)
            fps_row.addWidget(button)
        self.fps = QDoubleSpinBox()
        self.fps.setRange(1, 240)
        self.fps.setDecimals(2)
        self.fps.setFixedWidth(82)
        self.fps.setValue(48)
        self.fps.setToolTip("仅当源帧率更高时降低帧率")
        self.fps.setVisible(False)
        fps_row.addWidget(self.fps)
        fps_row.addStretch()
        self.fps_choices.button(0).setChecked(True)
        self.fps_choices.idClicked.connect(self._select_fps)
        tuning_layout.addLayout(fps_row)

        bitrate_row = QHBoxLayout()
        bitrate_row.setSpacing(6)
        bitrate_row.addWidget(QLabel("峰值码率"))
        self.bitrate_choices = QButtonGroup(self)
        for identifier, label in ((0, "不限"), (2, "2M"), (4, "4M"), (6, "6M"), (-2, "自定义")):
            button = QPushButton(label)
            button.setCheckable(True)
            self.bitrate_choices.addButton(button, identifier)
            bitrate_row.addWidget(button)
        self.max_bitrate = QLineEdit()
        self.max_bitrate.setFixedWidth(90)
        self.max_bitrate.setPlaceholderText("如 4.5M")
        self.max_bitrate.setToolTip("正数及可选 k/M/G 单位；留空即不限")
        self.max_bitrate.textChanged.connect(lambda: self.max_bitrate.setStyleSheet(""))
        self.max_bitrate.setVisible(False)
        bitrate_row.addWidget(self.max_bitrate)
        bitrate_row.addStretch()
        self.bitrate_choices.button(0).setChecked(True)
        self.bitrate_choices.idClicked.connect(self._select_bitrate)
        tuning_layout.addLayout(bitrate_row)
        self.tuning_advice_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.tuning_advice_layout.setSpacing(8)
        self.tuning_advice_layout.addWidget(tuning, 3)
        advice = QGroupBox("建议 · 选中视频")
        advice.setMinimumWidth(220)
        advice_layout = QVBoxLayout(advice)
        advice_layout.setContentsMargins(10, 16, 10, 8)
        advice_layout.setSpacing(6)
        self.advice_source = QLabel()
        self.advice_source.setWordWrap(True)
        self.advice_source.setTextFormat(Qt.TextFormat.PlainText)
        self.advice_source.setStyleSheet("font-weight: 600; color: #17212d;")
        self.advice_recommendation = QLabel()
        self.advice_recommendation.setWordWrap(True)
        self.advice_recommendation.setTextFormat(Qt.TextFormat.PlainText)
        self.advice_expectation = QLabel()
        self.advice_expectation.setWordWrap(True)
        self.advice_expectation.setTextFormat(Qt.TextFormat.PlainText)
        self.advice_expectation.setStyleSheet("color: #34465a;")
        advice_heading = QLabel("建议设置")
        advice_heading.setStyleSheet("font-weight: 600; color: #17212d;")
        expectation_heading = QLabel("体积与画质预期")
        expectation_heading.setStyleSheet("font-weight: 600; color: #17212d;")
        for widget in (self.advice_source, advice_heading, self.advice_recommendation,
                       expectation_heading, self.advice_expectation):
            advice_layout.addWidget(widget)
        advice_layout.addStretch()
        self.tuning_advice_layout.addWidget(advice, 2)
        controls_layout.addLayout(self.tuning_advice_layout)

        controls_scroll = QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setMaximumHeight(300)
        controls_scroll.setMinimumHeight(150)
        controls_scroll.setWidget(controls)
        layout.addWidget(controls_scroll)
        self.profile.currentIndexChanged.connect(self._apply_profile)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "视频", "状态", "进度 / 结果位置", ""])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 52)
        self.table.setColumnWidth(2, 94)
        self.table.setColumnWidth(4, 48)
        self.table.setIconSize(QSize(96, 54))
        self.table.setItemDelegateForColumn(1, VideoCellDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.table.itemSelectionChanged.connect(self._refresh_advice)
        for signal in (
            self.codec.idClicked, self.method.idClicked, self.profile.currentIndexChanged,
            self.crf.valueChanged, self.speed_preset.currentIndexChanged,
            self.fps_choices.idClicked, self.fps.valueChanged,
            self.bitrate_choices.idClicked, self.max_bitrate.textChanged,
        ):
            signal.connect(self._refresh_advice)
        layout.addWidget(self.table, 1)
        actions = QHBoxLayout()
        self.start_one = QPushButton("▶ 开始")
        self.pause_one = QPushButton("Ⅱ 暂停")
        self.stop_one = QPushButton("■ 停止")
        self.start_all = QPushButton("▶ 全部开始")
        self.pause_all = QPushButton("Ⅱ 全部暂停")
        self.archive_one = QPushButton("归档所选")
        self.remove_all = QPushButton("移除全部")
        buttons = (self.start_one, self.pause_one, self.stop_one,
                   self.start_all, self.pause_all, self.archive_one, self.remove_all)
        for button in buttons:
            actions.addWidget(button)
        actions.addStretch()
        self.start_one.clicked.connect(self._start_selected)
        self.pause_one.clicked.connect(self._pause_selected)
        self.stop_one.clicked.connect(self._stop_selected)
        self.start_all.clicked.connect(self._start_everything)
        self.pause_all.clicked.connect(self._pause_everything)
        self.archive_one.clicked.connect(self._archive_selected)
        self.remove_all.clicked.connect(self._remove_all_tasks)
        layout.addLayout(actions)
        return page

    def _settings_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        heading = QLabel("设置与日志")
        heading.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(heading)
        hint = QLabel("输出目录可在“输出”页修改。新加入的任务使用当前目录与转码参数；已有任务保留加入时的设置。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        version = QLabel(f"参考 FFmpeg 版本（用户提供）：{REFERENCE_FFMPEG_VERSION}\n实际可用编码器仍取决于运行时 FFmpeg 与显卡驱动。")
        version.setWordWrap(True)
        layout.addWidget(version)
        log_row = QHBoxLayout()
        open_log = QPushButton("打开运行日志")
        export = QPushButton("导出本次日志")
        open_log.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.log_path))))
        export.clicked.connect(self._export_log)
        log_row.addWidget(open_log)
        log_row.addWidget(export)
        log_row.addStretch()
        layout.addLayout(log_row)
        return page

    def _guide_page(self) -> QWidget:
        """Show the local encoding guide inside the existing navigation stack."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)
        title = QLabel("参数与压缩指南")
        title.setStyleSheet("font-size: 18px; font-weight: 650;")
        layout.addWidget(title)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.document().setDefaultStyleSheet(
            "h1 { color: #17212d; margin-bottom: 10px; } "
            "h2 { color: #20549a; margin-top: 18px; margin-bottom: 7px; } "
            "table { border: 1px solid #8996a6; margin: 8px 0; } "
            "th, td { border: 1px solid #a8abb0; padding: 6px; } "
            "p, li { margin-bottom: 6px; }"
        )
        browser.setMarkdown(guide_markdown())
        layout.addWidget(browser)
        return page

