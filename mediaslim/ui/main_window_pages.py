"""Build the unified MediaSlim navigation rail and application pages."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from mediaslim.config.presets import METHOD_PRESETS
from mediaslim.image.core import IMAGE_EXTENSIONS
from mediaslim.ui.audio_extract_panel import AudioExtractPanel
from mediaslim.ui.audio_panel import AudioPanel
from mediaslim.ui.dedupe_panel import DedupeWorkspace
from mediaslim.ui.guide import REFERENCE_FFMPEG_VERSION, guide_markdown
from mediaslim.ui.image_panel import ImagePanel
from mediaslim.ui.output_view import OutputPanel
from mediaslim.ui.parallel_controls import parallelism_controls
from mediaslim.ui.theme import glyph, page_scroll, text_button, text_label
from mediaslim.ui.video_cell import VideoCellDelegate
from mediaslim.video.core import DEFAULT_CRF, DEFAULT_PRESET, VIDEO_PROFILES

try:
    from mediaslim.ui.compare.panel import ComparePanel

    COMPARE_AVAILABLE = True
except ImportError as error:
    if error.name not in {"PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets"}:
        raise
    COMPARE_AVAILABLE = False
    from mediaslim.ui.compare.image import ImageCompareWidget

    class ComparePanel(QWidget):
        """Keep the workspace usable when optional Qt Multimedia is absent."""

        fullscreen_requested = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.source_path: Path | None = None
            self.output_path: Path | None = None
            self.is_audio = False
            self.is_image = False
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
            if (
                source.suffix.lower() in IMAGE_EXTENSIONS
                and output.suffix.lower() in IMAGE_EXTENSIONS
            ):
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


PAGE_VIDEO = 0
PAGE_AUDIO = 1
PAGE_EXTRACT = 2
PAGE_IMAGE = 3
PAGE_DEDUPE_SCAN = 4
PAGE_DEDUPE_REVIEW = 5
PAGE_OUTPUT = 6
PAGE_COMPARE = 7
PAGE_GUIDE = 8
PAGE_SETTINGS = 9


def _divider(role: str) -> QFrame:
    line = QFrame()
    line.setObjectName(role)
    line.setFixedHeight(1)
    return line


def _settings_card(title: str) -> tuple[QFrame, QVBoxLayout]:
    panel = QFrame()
    panel.setObjectName("panel")
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(8)
    layout.addWidget(text_label(title, "sectionTitle"))
    return panel, layout


class MainWindowPages:
    """Page construction and navigation wiring shared by the main window."""

    def _build_ui(self) -> None:
        host = QWidget()
        host.setObjectName("appRoot")
        outer = QHBoxLayout(host)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        rail = QWidget()
        rail.setObjectName("rail")
        rail.setFixedWidth(184)
        nav = QVBoxLayout(rail)
        nav.setContentsMargins(12, 20, 12, 14)
        nav.setSpacing(4)

        brand = QHBoxLayout()
        brand.setContentsMargins(4, 0, 0, 0)
        brand.setSpacing(8)
        logo = QLabel()
        logo.setPixmap(glyph("brand", "#a6e1d2").pixmap(QSize(24, 24)))
        brand.addWidget(logo)
        brand.addWidget(text_label("MediaSlim", "brandName"))
        brand.addStretch(1)
        nav.addLayout(brand)
        nav.addSpacing(12)

        self._nav_group = QButtonGroup(self)
        self._nav_buttons: dict[int, QPushButton] = {}

        def add_nav(index: int, title: str, icon: str) -> QPushButton:
            btn = text_button(title, "nav", icon)
            btn.setCheckable(True)
            self._nav_group.addButton(btn, index)
            self._nav_buttons[index] = btn
            nav.addWidget(btn)
            return btn

        nav.addWidget(text_label("媒体处理", "railSection"))
        add_nav(PAGE_VIDEO, "视频转码", "video")
        add_nav(PAGE_AUDIO, "音频转码", "audio")
        add_nav(PAGE_EXTRACT, "音频提取", "extract")
        add_nav(PAGE_IMAGE, "图像压缩", "image")

        nav.addSpacing(6)
        nav.addWidget(text_label("图像去重", "railSection"))
        add_nav(PAGE_DEDUPE_SCAN, "重复扫描", "scan")
        self._review_nav_btn = add_nav(PAGE_DEDUPE_REVIEW, "去重审核", "review")

        nav.addSpacing(6)
        nav.addWidget(text_label("结果与工具", "railSection"))
        add_nav(PAGE_OUTPUT, "输出管理", "output")
        add_nav(PAGE_COMPARE, "效果对比", "compare")

        nav.addStretch(1)
        nav.addWidget(_divider("railDivider"))
        nav.addSpacing(4)
        add_nav(PAGE_GUIDE, "参数指南", "guide")
        add_nav(PAGE_SETTINGS, "设置与日志", "settings")
        nav.addWidget(text_label("本地安全处理 · 数据不丢失", "railHint"))

        self.nav_host = rail
        outer.addWidget(rail)

        self.pages = QStackedWidget()
        self.output_panel = OutputPanel()
        self.output_path = self.output_panel.output_path
        self.output_panel.directory_changed.connect(self._apply_output_directory)
        self.output_panel.file_deleting.connect(self._release_comparison_file)
        self.output_panel.file_deleted.connect(self._output_deleted)
        self.output_panel.compare_requested.connect(self._open_comparison)
        self.output_panel.status_message.connect(self.statusBar().showMessage)

        self.audio_panel = AudioPanel(self.output_panel.directory)
        self.audio_panel.status_message.connect(self.statusBar().showMessage)
        self.audio_panel.sources_changed.connect(self._sync_output_sources)
        self.audio_panel.activity_changed.connect(self._sync_output_busy)
        self.audio_panel.output_changed.connect(self._refresh_comparison_pairs)
        self.audio_panel.queue_changed.connect(self._refresh_comparison_pairs)

        self.extract_panel = AudioExtractPanel(
            self.output_panel.directory,
            lambda: self.dedupe.settings.move_to_recycle_bin,
        )
        self.extract_panel.status_message.connect(self.statusBar().showMessage)
        self.extract_panel.sources_changed.connect(self._sync_output_sources)
        self.extract_panel.activity_changed.connect(self._sync_output_busy)
        self.extract_panel.output_changed.connect(self._refresh_comparison_pairs)
        self.extract_panel.queue_changed.connect(self._refresh_comparison_pairs)

        self.image_panel = ImagePanel(self.output_panel.directory)
        self.image_panel.status_message.connect(self.statusBar().showMessage)
        self.image_panel.sources_changed.connect(self._sync_output_sources)
        self.image_panel.activity_changed.connect(self._sync_output_busy)
        self.image_panel.output_changed.connect(self._refresh_comparison_pairs)
        self.image_panel.queue_changed.connect(self._refresh_comparison_pairs)

        self.dedupe = DedupeWorkspace(
            self._runtime.db, self._dedupe_settings, self._runtime.log.logger, self
        )
        self.dedupe.status_message.connect(self.statusBar().showMessage)
        self.dedupe.settings_changed.connect(self._dedupe_settings_changed)
        self.dedupe.groups_changed.connect(self._update_review_nav_badge)
        self.dedupe.jump_to_review.connect(lambda: self.switch_page(PAGE_DEDUPE_REVIEW))
        self.dedupe.jump_to_scan.connect(lambda: self.switch_page(PAGE_DEDUPE_SCAN))

        self.compare_panel = ComparePanel()
        self.compare_panel.fullscreen_requested.connect(self._toggle_compare_fullscreen)

        self.pages.addWidget(self._task_page())              # 0: PAGE_VIDEO
        self.pages.addWidget(self.audio_panel)               # 1: PAGE_AUDIO
        self.pages.addWidget(self.extract_panel)             # 2: PAGE_EXTRACT
        self.pages.addWidget(self.image_panel)               # 3: PAGE_IMAGE
        self.pages.addWidget(self.dedupe.scan_page)          # 4: PAGE_DEDUPE_SCAN
        self.pages.addWidget(self.dedupe.review_page)        # 5: PAGE_DEDUPE_REVIEW
        self.pages.addWidget(self.output_panel)              # 6: PAGE_OUTPUT
        self.pages.addWidget(self.compare_panel)             # 7: PAGE_COMPARE
        self.pages.addWidget(self._guide_page())             # 8: PAGE_GUIDE
        self.pages.addWidget(page_scroll(self._settings_page()))  # 9: PAGE_SETTINGS

        escape = QShortcut(QKeySequence("Escape"), self)
        escape.activated.connect(self._leave_compare_fullscreen)

        self._nav_group.idClicked.connect(self.switch_page)
        self.pages.currentChanged.connect(self._on_page_changed)
        self.switch_page(PAGE_VIDEO)
        self._update_review_nav_badge(self.dedupe._group_count)

        outer.addWidget(self.pages, 1)
        self.setCentralWidget(host)
        self.statusBar().showMessage("就绪 · 添加媒体文件或扫描重复图像开始")

    def switch_page(self, index: int) -> None:
        """Switch the main workspace view and keep the rail selection in sync."""
        self.pages.setCurrentIndex(index)
        button = self._nav_buttons.get(index)
        if button is not None:
            button.setChecked(True)

    def _on_page_changed(self, index: int) -> None:
        button = self._nav_buttons.get(index)
        if button is not None:
            button.setChecked(True)
        if index == PAGE_OUTPUT:
            self.output_panel.schedule_refresh()
        if index == PAGE_SETTINGS:
            self._refresh_db_summary()
        if index != PAGE_COMPARE:
            self.compare_panel.pause()

    def _update_review_nav_badge(self, count: int) -> None:
        if hasattr(self, "_review_nav_btn"):
            self._review_nav_btn.setText(f"去重审核 · {count}" if count > 0 else "去重审核")
        if hasattr(self, "_db_summary_label"):
            self._refresh_db_summary()

    def _task_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)

        header = QVBoxLayout()
        header.setSpacing(2)
        header.addWidget(text_label("视频转码", "pageTitle"))
        header.addWidget(
            text_label("批量压缩为 H.265 或 AV1，支持场景预设、峰值码率限制与断点续传。", "muted")
        )
        layout.addLayout(header)

        source_row = QHBoxLayout()
        source_row.setSpacing(8)
        self.add_file = text_button("添加视频", icon_name="add")
        self.add_folder = text_button("添加目录", icon_name="folder")
        self.recursive = QCheckBox("包括子目录")
        self.skip_matching = QPushButton("跳过同编码")
        self.skip_matching.setCheckable(True)
        self.skip_matching.setToolTip(
            "启用后自动跳过源视频与目标编码相同的任务；关闭后正常转码。"
        )
        self.auto_archive = QPushButton("自动归档")
        self.auto_archive.setCheckable(True)
        self.auto_archive.setToolTip(
            "任务启动时读取此选项；转码后若文件更小则替换源视频，"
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
        for widget in (
            self.add_file,
            self.add_folder,
            self.recursive,
            self.skip_matching,
            self.auto_archive,
            QLabel("最大并发数"),
            parallelism_controls(self.max_parallel_tasks),
        ):
            source_row.addWidget(widget)
        source_row.addStretch()
        layout.addLayout(source_row)

        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 4, 0)
        controls_layout.setSpacing(8)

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
        self.crf.setFixedSize(48, 38)
        self.crf.setAlignment(Qt.AlignmentFlag.AlignCenter)
        quality_row.addWidget(self.crf)
        quality_steps = QVBoxLayout()
        quality_steps.setSpacing(2)
        for attribute, arrow, hint, action in (
            ("quality_up", Qt.ArrowType.UpArrow, "增加 CRF/CQ 数值", self.crf.stepUp),
            ("quality_down", Qt.ArrowType.DownArrow, "降低 CRF/CQ 数值", self.crf.stepDown),
        ):
            button = QToolButton()
            button.setArrowType(arrow)
            button.setFixedSize(26, 18)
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
        self.tuning_advice_layout.setSpacing(10)
        self.tuning_advice_layout.addWidget(tuning, 3)

        advice = QGroupBox("建议 · 选中视频")
        advice.setMinimumWidth(220)
        advice_layout = QVBoxLayout(advice)
        advice_layout.setContentsMargins(10, 12, 10, 8)
        advice_layout.setSpacing(4)
        self.advice_source = text_label("", "fileName", wrap=True)
        self.advice_recommendation = text_label("", "", wrap=True)
        self.advice_expectation = text_label("", "muted", wrap=True)
        advice_heading = text_label("建议设置", "sectionTitle")
        expectation_heading = text_label("体积与画质预期", "sectionTitle")
        for widget in (
            self.advice_source,
            advice_heading,
            self.advice_recommendation,
            expectation_heading,
            self.advice_expectation,
        ):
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
            self.codec.idClicked,
            self.method.idClicked,
            self.profile.currentIndexChanged,
            self.crf.valueChanged,
            self.speed_preset.currentIndexChanged,
            self.fps_choices.idClicked,
            self.fps.valueChanged,
            self.bitrate_choices.idClicked,
            self.max_bitrate.textChanged,
        ):
            signal.connect(self._refresh_advice)
        layout.addWidget(self.table, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.start_one = text_button("开始", "primaryButton")
        self.pause_one = text_button("暂停")
        self.stop_one = text_button("停止")
        self.start_all = text_button("全部开始")
        self.pause_all = text_button("全部暂停")
        self.archive_one = text_button("归档所选")
        self.remove_all = text_button("移除全部")
        for button in (
            self.start_one,
            self.pause_one,
            self.stop_one,
            self.start_all,
            self.pause_all,
            self.archive_one,
            self.remove_all,
        ):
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
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(14)

        header = QVBoxLayout()
        header.setSpacing(2)
        header.addWidget(text_label("设置与日志", "pageTitle"))
        header.addWidget(
            text_label("管理统一数据目录、图像去重删除策略与本机运行日志。", "muted", wrap=True)
        )
        layout.addLayout(header)

        storage_card, storage_layout = _settings_card("数据目录与数据库")
        dir_field = QLineEdit(str(self._runtime.paths.root))
        dir_field.setReadOnly(True)
        dir_field.setCursorPosition(0)
        dir_field.setAccessibleName("用户数据目录")
        dir_field.setToolTip(str(self._runtime.paths.root))
        storage_layout.addWidget(dir_field)

        self._db_summary_label = text_label("", "muted", wrap=True)
        storage_layout.addWidget(self._db_summary_label)

        log_row = QHBoxLayout()
        log_row.setSpacing(8)
        open_dir = text_button("打开数据目录", icon_name="folder")
        open_log = text_button("打开运行日志", icon_name="log")
        self._export_btn = text_button("导出本次日志")
        self._open_export_btn = text_button("打开导出目录")
        self._open_export_btn.hide()
        open_dir.clicked.connect(lambda: self._open_location(self._runtime.paths.root))
        open_log.clicked.connect(lambda: self._open_location(self._runtime.log.path))
        self._export_btn.clicked.connect(self._export_log)
        self._open_export_btn.clicked.connect(self._open_export)
        for btn in (open_dir, open_log, self._export_btn, self._open_export_btn):
            log_row.addWidget(btn)
        log_row.addStretch(1)
        storage_layout.addLayout(log_row)

        self._settings_status = text_label("", "notice", wrap=True)
        self._settings_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if self._runtime.migrated:
            self._settings_status.setText("已自动迁移旧版数据：" + " · ".join(self._runtime.migrated))
        else:
            self._settings_status.hide()
        storage_layout.addWidget(self._settings_status)
        layout.addWidget(storage_card)

        dedupe_card, dedupe_layout = _settings_card("删除策略与去重参数")
        self.recycle = QCheckBox("删除时移入系统回收站（同时适用于图像去重与音频提取源视频清理）")
        self.recycle.setChecked(self._dedupe_settings.move_to_recycle_bin)
        self.recycle.toggled.connect(self._recycle_toggled)
        dedupe_layout.addWidget(self.recycle)
        self._recycle_hint = text_label("", "muted", wrap=True)
        dedupe_layout.addWidget(self._recycle_hint)
        self._dedupe_params_btn = text_button("图像去重高级对比参数…")
        self._dedupe_params_btn.clicked.connect(self._open_dedupe_settings)
        dedupe_layout.addWidget(self._dedupe_params_btn, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(dedupe_card)

        env_card, env_layout = _settings_card("运行环境与说明")
        env_layout.addWidget(
            text_label(
                "共用输出目录可在“输出管理”页修改；待启动任务在开始执行时读取当前参数，已运行任务保留启动时的参数。",
                "muted",
                wrap=True,
            )
        )
        env_layout.addWidget(
            text_label(
                f"参考 FFmpeg 版本（用户提供）：{REFERENCE_FFMPEG_VERSION} · 实际可用编码器以本机 FFmpeg 与显卡驱动为准。",
                "muted",
                wrap=True,
            )
        )
        layout.addWidget(env_card)
        layout.addStretch(1)
        self._update_recycle_hint()
        self._refresh_db_summary()
        return page

    def _guide_page(self) -> QWidget:
        """Show the local encoding, audio-extraction, and dedupe guide."""
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(text_label("参数与使用指南", "pageTitle"))
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.document().setDefaultStyleSheet(
            "h1 { color: #172f32; margin-bottom: 10px; } "
            "h2 { color: #116052; margin-top: 18px; margin-bottom: 7px; } "
            "table { border: 1px solid #d0dfdb; margin: 8px 0; border-collapse: collapse; } "
            "th { background: #f4f7f5; border: 1px solid #d0dfdb; padding: 6px 8px; } "
            "td { border: 1px solid #d0dfdb; padding: 6px 8px; } "
            "p, li { margin-bottom: 6px; }"
        )
        browser.setMarkdown(guide_markdown())
        layout.addWidget(browser, 1)
        return page
