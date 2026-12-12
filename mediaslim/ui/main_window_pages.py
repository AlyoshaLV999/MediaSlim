"""Build the unified MediaSlim navigation rail, menu bar, and application pages."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from mediaslim.config.presets import METHOD_PRESETS
from mediaslim.image.core import IMAGE_EXTENSIONS
from mediaslim.ui.audio_extract_panel import AudioExtractPanel
from mediaslim.ui.audio_panel import AudioPanel
from mediaslim.ui.components import (
    CollapsibleSection,
    EmptyState,
    FlowLayout,
    PageHeader,
    SegmentedControl,
    SurfaceCard,
    attach_table_empty_state,
    enable_file_drop,
    setup_interactive_table,
)
from mediaslim.ui.dedupe_panel import DedupeWorkspace
from mediaslim.ui.guide import REFERENCE_FFMPEG_VERSION, guide_markdown
from mediaslim.ui.image_panel import ImagePanel
from mediaslim.ui.output_view import OutputPanel
from mediaslim.ui.parallel_controls import parallelism_controls
from mediaslim.ui.theme import (
    ThemePalette,
    apply_themed_icon,
    apply_themed_pixmap,
    current_palette,
    page_scroll,
    repolish,
    text_button,
    text_label,
    theme_manager,
)
from mediaslim.ui.video_cell import VideoCellDelegate
from mediaslim.ui.video_dedupe_panel import VideoDedupePanel
from mediaslim.video.core import DEFAULT_CRF, DEFAULT_PRESET, VIDEO_EXTENSIONS, VIDEO_PROFILES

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
        open_output_requested = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.source_path: Path | None = None
            self.output_path: Path | None = None
            self.is_audio = False
            self.is_image = False
            self.image_compare = ImageCompareWidget()
            self.status = QLabel("音视频对比需要完整的 PySide6 QtMultimedia 组件。")
            self.status.setWordWrap(True)
            self.fullscreen_button = text_button("全屏不可用", icon_name="fullscreen")
            self.fullscreen_button.setEnabled(False)
            layout = QVBoxLayout(self)
            layout.setContentsMargins(16, 10, 16, 10)
            layout.addWidget(
                PageHeader(
                    "效果对比",
                    "像素级放大对比源图像与压缩结果（音视频对比需完整 QtMultimedia）。",
                    compact=True,
                )
            )
            layout.addWidget(self.status)
            layout.addWidget(self.image_compare)
            self.image_compare.hide()
            layout.addStretch()

        def set_status(self, message: str) -> None:
            self.status.setText(message)
            self.status.setVisible(bool(message))

        def set_fullscreen_state(self, active: bool) -> None:
            self.fullscreen_button.setText("退出全屏" if active else "全屏不可用")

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
PAGE_VIDEO_DEDUPE = 6
PAGE_OUTPUT = 7
PAGE_COMPARE = 8
PAGE_GUIDE = 9
PAGE_SETTINGS = 10

SIDEBAR_EXPANDED_WIDTH = 184
SIDEBAR_COLLAPSED_WIDTH = 56
SIDEBAR_AUTO_COLLAPSE_WIDTH = 980


def _divider(role: str) -> QFrame:
    line = QFrame()
    line.setObjectName(role)
    line.setFixedHeight(1)
    return line


def _guide_stylesheet(p: ThemePalette) -> str:
    return (
        f"body {{ color: {p.label}; line-height: 1.5; }} "
        f"h1 {{ color: {p.label}; margin-bottom: 10px; }} "
        f"h2 {{ color: {p.accent_text}; margin-top: 18px; margin-bottom: 8px; }} "
        f"table {{ width: 100%; border: 1px solid {p.line}; margin: 8px 0 12px 0; border-collapse: collapse; }} "
        f"th {{ background: {p.surface_subtle}; color: {p.label}; border: 1px solid {p.line}; padding: 7px 10px; text-align: left; }} "
        f"td {{ border: 1px solid {p.line}; padding: 7px 10px; }} "
        f"a {{ color: {p.accent_text}; }} "
        f"code {{ background: {p.surface_subtle}; color: {p.accent_text}; padding: 1px 4px; }} "
        "p, li { margin-bottom: 6px; }"
    )


class MainWindowPages:
    """Page construction, menu bar, and navigation wiring shared by the main window."""

    def _build_ui(self) -> None:
        self._sidebar_collapsed = False
        self._user_sidebar_collapsed = False
        self._force_expanded_narrow = False
        self._review_badge_count = 0
        self._video_dedupe_badge_count = 0
        self._nav_titles: dict[int, str] = {}
        self._rail_sections: list[QLabel] = []

        self._build_menu_bar()

        host = QWidget()
        host.setObjectName("appRoot")
        outer = QHBoxLayout(host)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        rail = QWidget()
        rail.setObjectName("rail")
        rail.setFixedWidth(SIDEBAR_EXPANDED_WIDTH)
        self._rail_layout = QVBoxLayout(rail)
        self._rail_layout.setContentsMargins(10, 14, 10, 12)
        self._rail_layout.setSpacing(4)

        brand = QHBoxLayout()
        brand.setContentsMargins(2, 0, 0, 0)
        brand.setSpacing(6)
        self._brand_row = brand
        self._brand_logo = QLabel()
        apply_themed_pixmap(self._brand_logo, "brand", size=22, accent=True)
        brand.addWidget(self._brand_logo)
        self._brand_label = text_label("MediaSlim", "brandName")
        brand.addWidget(self._brand_label)
        brand.addStretch(1)
        self.sidebar_toggle_btn = text_button("", "railToggle", "sidebar", icon_size=18)
        self.sidebar_toggle_btn.setFixedSize(28, 28)
        self.sidebar_toggle_btn.setToolTip("收起或展开侧边栏 (Ctrl+B)")
        self.sidebar_toggle_btn.setAccessibleName("切换侧边栏")
        self.sidebar_toggle_btn.clicked.connect(self.toggle_sidebar)
        brand.addWidget(self.sidebar_toggle_btn, 0, Qt.AlignmentFlag.AlignCenter)
        self._rail_layout.addLayout(brand)
        self._rail_layout.addSpacing(10)

        self._nav_group = QButtonGroup(self)
        self._nav_buttons: dict[int, QPushButton] = {}

        def add_section(text: str) -> None:
            lbl = text_label(text, "railSection")
            self._rail_sections.append(lbl)
            self._rail_layout.addWidget(lbl)

        def add_nav(index: int, title: str, icon: str) -> QPushButton:
            btn = text_button(title, "nav", icon)
            btn.setCheckable(True)
            btn.setProperty("collapsed", False)
            self._nav_group.addButton(btn, index)
            self._nav_buttons[index] = btn
            self._nav_titles[index] = title
            self._rail_layout.addWidget(btn)
            return btn

        add_section("媒体处理")
        add_nav(PAGE_VIDEO, "视频转码", "video")
        add_nav(PAGE_AUDIO, "音频转码", "audio")
        add_nav(PAGE_EXTRACT, "音频提取", "extract")
        add_nav(PAGE_IMAGE, "图像压缩", "image")

        self._rail_layout.addSpacing(6)
        add_section("智能去重")
        add_nav(PAGE_DEDUPE_SCAN, "图像扫描", "scan")
        self._review_nav_btn = add_nav(PAGE_DEDUPE_REVIEW, "图像审核", "review")
        self._video_dedupe_nav_btn = add_nav(PAGE_VIDEO_DEDUPE, "视频去重", "video_dedupe")

        self._rail_layout.addSpacing(6)
        add_section("结果与工具")
        add_nav(PAGE_OUTPUT, "输出管理", "output")
        add_nav(PAGE_COMPARE, "效果对比", "compare")

        self._rail_layout.addSpacing(8)
        self._rail_layout.addStretch(1)
        self._rail_layout.addSpacing(4)
        self._rail_layout.addWidget(_divider("railDivider"))
        self._rail_layout.addSpacing(4)
        add_nav(PAGE_GUIDE, "参数指南", "guide")
        add_nav(PAGE_SETTINGS, "设置与日志", "settings")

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

        self.video_dedupe_panel = VideoDedupePanel(
            self._runtime.db, self._video_dedupe_settings, self._runtime.log.logger, self
        )
        self.video_dedupe_panel.status_message.connect(self.statusBar().showMessage)
        self.video_dedupe_panel.settings_changed.connect(self._video_dedupe_settings_changed)
        self.video_dedupe_panel.groups_changed.connect(self._update_video_dedupe_nav_badge)
        self.video_dedupe_panel.compare_requested.connect(self._open_video_dedupe_comparison)

        self.compare_panel = ComparePanel()
        self.compare_panel.fullscreen_requested.connect(self._toggle_compare_fullscreen)
        self.compare_panel.open_output_requested.connect(lambda: self.switch_page(PAGE_OUTPUT))

        self.pages.addWidget(page_scroll(self._task_page()))       # 0: PAGE_VIDEO
        self.pages.addWidget(page_scroll(self.audio_panel))        # 1: PAGE_AUDIO
        self.pages.addWidget(page_scroll(self.extract_panel))      # 2: PAGE_EXTRACT
        self.pages.addWidget(page_scroll(self.image_panel))        # 3: PAGE_IMAGE
        self.pages.addWidget(self.dedupe.scan_page)                # 4: PAGE_DEDUPE_SCAN
        self.pages.addWidget(self.dedupe.review_page)              # 5: PAGE_DEDUPE_REVIEW
        self.pages.addWidget(self.video_dedupe_panel)              # 6: PAGE_VIDEO_DEDUPE
        self.pages.addWidget(self.output_panel)                    # 7: PAGE_OUTPUT
        self.pages.addWidget(self.compare_panel)                   # 8: PAGE_COMPARE
        self.pages.addWidget(self._guide_page())                   # 9: PAGE_GUIDE
        self.pages.addWidget(page_scroll(self._settings_page()))   # 10: PAGE_SETTINGS

        escape = QShortcut(QKeySequence("Escape"), self)
        escape.activated.connect(self._leave_compare_fullscreen)

        self._nav_group.idClicked.connect(self.switch_page)
        self.pages.currentChanged.connect(self._on_page_changed)
        self.switch_page(PAGE_VIDEO)
        self._update_review_nav_badge(self.dedupe._group_count)
        self._update_video_dedupe_nav_badge(self.video_dedupe_panel._group_count)
        self._sync_sidebar_for_width()

        outer.addWidget(self.pages, 1)
        self.setCentralWidget(host)
        self.statusBar().showMessage("就绪 · 添加媒体文件或选择去重任务开始")

    def _build_menu_bar(self) -> None:
        menu_bar = self.menuBar()
        self._menu_actions: dict[str, QAction] = {}

        file_menu = menu_bar.addMenu("文件 (&F)")
        act_add_file = file_menu.addAction("添加文件…")
        act_add_file.setShortcut(QKeySequence("Ctrl+O"))
        act_add_file.triggered.connect(self._menu_add_files)
        self._menu_actions["add_file"] = act_add_file

        act_add_folder = file_menu.addAction("添加目录…")
        act_add_folder.setShortcut(QKeySequence("Ctrl+Shift+O"))
        act_add_folder.triggered.connect(self._menu_add_folder)
        self._menu_actions["add_folder"] = act_add_folder

        act_open_output = file_menu.addAction("打开输出目录")
        act_open_output.triggered.connect(self._menu_open_output_dir)
        self._menu_actions["open_output"] = act_open_output

        file_menu.addSeparator()
        act_settings = file_menu.addAction("设置与日志…")
        act_settings.setShortcut(QKeySequence("Ctrl+,"))
        act_settings.triggered.connect(lambda: self.switch_page(PAGE_SETTINGS))
        self._menu_actions["settings"] = act_settings

        file_menu.addSeparator()
        act_quit = file_menu.addAction("退出")
        act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        act_quit.triggered.connect(self.close)
        self._menu_actions["quit"] = act_quit

        view_menu = menu_bar.addMenu("视图 (&V)")
        act_sidebar = view_menu.addAction("切换侧边栏")
        act_sidebar.setShortcut(QKeySequence("Ctrl+B"))
        act_sidebar.triggered.connect(self.toggle_sidebar)
        self._menu_actions["toggle_sidebar"] = act_sidebar

        appearance_menu = view_menu.addMenu("外观主题")
        self._appearance_menu_group = QActionGroup(self)
        self._appearance_menu_group.setExclusive(True)
        self._appearance_actions: dict[str, QAction] = {}
        for mode, label in (
            ("system", "跟随系统"),
            ("light", "浅色"),
            ("dark", "深色"),
        ):
            act = appearance_menu.addAction(label)
            act.setCheckable(True)
            act.setData(mode)
            act.triggered.connect(lambda _checked=False, m=mode: self._set_appearance_mode(m))
            self._appearance_menu_group.addAction(act)
            self._appearance_actions[mode] = act
        self._appearance_actions["system"].setChecked(True)

        act_fullscreen = view_menu.addAction("对比全屏")
        act_fullscreen.setShortcut(QKeySequence("F11"))
        act_fullscreen.triggered.connect(self._menu_toggle_fullscreen)
        self.addAction(act_fullscreen)
        self._menu_actions["fullscreen"] = act_fullscreen

        view_menu.addSeparator()
        page_shortcuts = (
            (PAGE_VIDEO, "视频转码", "Ctrl+1"),
            (PAGE_AUDIO, "音频转码", "Ctrl+2"),
            (PAGE_EXTRACT, "音频提取", "Ctrl+3"),
            (PAGE_IMAGE, "图像压缩", "Ctrl+4"),
            (PAGE_DEDUPE_SCAN, "图像扫描", "Ctrl+5"),
            (PAGE_DEDUPE_REVIEW, "图像审核", "Ctrl+6"),
            (PAGE_VIDEO_DEDUPE, "视频去重", "Ctrl+7"),
            (PAGE_OUTPUT, "输出管理", "Ctrl+8"),
            (PAGE_COMPARE, "效果对比", "Ctrl+9"),
        )
        for index, title, shortcut in page_shortcuts:
            act = view_menu.addAction(title)
            act.setShortcut(QKeySequence(shortcut))
            act.triggered.connect(lambda _checked=False, idx=index: self.switch_page(idx))
            self._menu_actions[f"page_{index}"] = act

        task_menu = menu_bar.addMenu("任务 (&T)")
        act_start = task_menu.addAction("开始所选")
        act_start.triggered.connect(self._menu_start_selected)
        self._menu_actions["start_selected"] = act_start

        act_start_all = task_menu.addAction("全部开始")
        act_start_all.triggered.connect(self._menu_start_all)
        self._menu_actions["start_all"] = act_start_all

        act_pause = task_menu.addAction("暂停所选")
        act_pause.triggered.connect(self._menu_pause_selected)
        self._menu_actions["pause_selected"] = act_pause

        act_stop = task_menu.addAction("停止所选")
        act_stop.triggered.connect(self._menu_stop_selected)
        self._menu_actions["stop_selected"] = act_stop

        task_menu.addSeparator()
        act_remove = task_menu.addAction("移除所选")
        act_remove.setShortcut(QKeySequence("Delete"))
        act_remove.triggered.connect(self._menu_remove_selected)
        self._menu_actions["remove_selected"] = act_remove

        act_clear = task_menu.addAction("清空当前队列")
        act_clear.triggered.connect(self._menu_clear_queue)
        self._menu_actions["clear_queue"] = act_clear

        help_menu = menu_bar.addMenu("帮助 (&H)")
        act_guide = help_menu.addAction("参数与使用指南")
        act_guide.setShortcut(QKeySequence("F1"))
        act_guide.triggered.connect(lambda: self.switch_page(PAGE_GUIDE))
        self._menu_actions["guide"] = act_guide

        help_menu.addSeparator()
        act_open_log = help_menu.addAction("打开运行日志")
        act_open_log.triggered.connect(lambda: self._open_location(self._runtime.log.path))
        self._menu_actions["open_log"] = act_open_log

        act_export_log = help_menu.addAction("导出本次日志…")
        act_export_log.triggered.connect(self._export_log)
        self._menu_actions["export_log"] = act_export_log

    def toggle_sidebar(self) -> None:
        """Toggle the sidebar between full rail and compact 56 px icon rail."""
        if self._sidebar_collapsed:
            if self.width() < SIDEBAR_AUTO_COLLAPSE_WIDTH:
                self._force_expanded_narrow = True
            else:
                self._user_sidebar_collapsed = False
        else:
            if self.width() < SIDEBAR_AUTO_COLLAPSE_WIDTH:
                self._force_expanded_narrow = False
            else:
                self._user_sidebar_collapsed = True
        self._sync_sidebar_for_width()

    def _sync_sidebar_for_width(self) -> None:
        if self.width() >= SIDEBAR_AUTO_COLLAPSE_WIDTH:
            self._force_expanded_narrow = False
        collapsed = self._user_sidebar_collapsed or (
            self.width() < SIDEBAR_AUTO_COLLAPSE_WIDTH and not self._force_expanded_narrow
        )
        self._apply_sidebar_collapsed(collapsed)

    def _apply_sidebar_collapsed(self, collapsed: bool) -> None:
        self._sidebar_collapsed = collapsed
        if not hasattr(self, "nav_host"):
            return
        self.nav_host.setFixedWidth(
            SIDEBAR_COLLAPSED_WIDTH if collapsed else SIDEBAR_EXPANDED_WIDTH
        )
        self._rail_layout.setContentsMargins(6 if collapsed else 10, 14, 6 if collapsed else 10, 12)
        self._brand_row.setContentsMargins(0 if collapsed else 2, 0, 0, 0)
        self._brand_row.setSpacing(0 if collapsed else 6)
        self._brand_logo.setVisible(not collapsed)
        self._brand_label.setVisible(not collapsed)
        for lbl in self._rail_sections:
            lbl.setVisible(not collapsed)
        for index, btn in self._nav_buttons.items():
            title = self._nav_button_label(index)
            btn.setProperty("collapsed", collapsed)
            if collapsed:
                btn.setText("")
                btn.setToolTip(title)
                btn.setAccessibleName(title)
            else:
                btn.setText(title)
                btn.setToolTip("")
                btn.setAccessibleName(title)
            repolish(btn)

    def _nav_button_label(self, index: int) -> str:
        base = self._nav_titles[index]
        if index == PAGE_DEDUPE_REVIEW and self._review_badge_count > 0:
            return f"{base} · {self._review_badge_count}"
        if index == PAGE_VIDEO_DEDUPE and self._video_dedupe_badge_count > 0:
            return f"{base} · {self._video_dedupe_badge_count}"
        return base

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
        self._review_badge_count = count
        if hasattr(self, "_review_nav_btn"):
            label = self._nav_button_label(PAGE_DEDUPE_REVIEW)
            if self._sidebar_collapsed:
                self._review_nav_btn.setToolTip(label)
                self._review_nav_btn.setAccessibleName(label)
            else:
                self._review_nav_btn.setText(label)
        if hasattr(self, "_db_summary_label"):
            self._refresh_db_summary()

    def _update_video_dedupe_nav_badge(self, count: int) -> None:
        self._video_dedupe_badge_count = count
        if hasattr(self, "_video_dedupe_nav_btn"):
            label = self._nav_button_label(PAGE_VIDEO_DEDUPE)
            if self._sidebar_collapsed:
                self._video_dedupe_nav_btn.setToolTip(label)
                self._video_dedupe_nav_btn.setAccessibleName(label)
            else:
                self._video_dedupe_nav_btn.setText(label)
        if hasattr(self, "_db_summary_label"):
            self._refresh_db_summary()

    def _task_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(3)

        layout.addWidget(
            PageHeader(
                "视频转码",
                "支持 H.265 / AV1 硬件与软件编码，按场景快速配置并可展开微调参数。",
                compact=True,
            )
        )

        source_row = FlowLayout(h_spacing=6, v_spacing=4)
        self.add_file = text_button("添加视频", icon_name="add")
        self.add_folder = text_button("添加目录", icon_name="folder")
        self.recursive = QCheckBox("包括子目录")
        self.recursive.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_matching = QCheckBox("跳过同编码")
        self.skip_matching.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_matching.setToolTip(
            "启用后自动跳过源视频与目标编码相同的任务；关闭后正常转码。"
        )
        self.auto_archive = QCheckBox("自动归档")
        self.auto_archive.setCursor(Qt.CursorShape.PointingHandCursor)
        self.auto_archive.setToolTip(
            "任务启动时读取此选项；转码后若文件更小则替换源视频，"
            "否则删除转码结果并保留源视频。"
        )
        self.max_parallel_tasks = QSpinBox()
        self.max_parallel_tasks.setRange(1, 16)
        self.max_parallel_tasks.setValue(1)
        self.max_parallel_tasks.setToolTip("最多同时运行的视频转码或归档任务；默认 1 个")
        self.max_parallel_tasks.setAccessibleName("视频队列最大并发数")

        concurrency_box = QWidget()
        concurrency_layout = QHBoxLayout(concurrency_box)
        concurrency_layout.setContentsMargins(0, 0, 0, 0)
        concurrency_layout.setSpacing(4)
        concurrency_lbl = QLabel("并发数")
        concurrency_lbl.setToolTip("最多同时运行的视频转码或归档任务；默认 1 个")
        concurrency_layout.addWidget(concurrency_lbl)
        concurrency_layout.addWidget(parallelism_controls(self.max_parallel_tasks))

        self.add_file.clicked.connect(self._choose_files)
        self.add_folder.clicked.connect(self._choose_folder)
        self.skip_matching.toggled.connect(self._set_skip_matching_codec)
        for widget in (
            self.add_file,
            self.add_folder,
            self.recursive,
            self.skip_matching,
            self.auto_archive,
            concurrency_box,
        ):
            source_row.addWidget(widget)
        layout.addLayout(source_row)

        core_card = SurfaceCard(margins=(10, 3, 10, 3), spacing=3)
        core_layout = core_card.body_layout

        top_opts = FlowLayout(h_spacing=8, v_spacing=4)
        container_box = QWidget()
        container_layout = QHBoxLayout(container_box)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(4)
        container_layout.addWidget(QLabel("封装"))
        self.container_segment = SegmentedControl(
            [
                (0, "MP4", "输出 MP4；文本字幕会转为 mov_text，图像字幕不支持"),
                (1, "MKV", "输出 Matroska；保留源字幕轨道及其编码"),
                (2, "匹配源", "保持每个源文件自己的容器格式和扩展名，例如 MOV、MP4、MKV、FLV"),
            ],
            use_value_as_id=True,
        )
        self.container = self.container_segment.group
        self.container.idClicked.connect(lambda _identifier: self._save_settings())
        container_layout.addWidget(self.container_segment)
        top_opts.addWidget(container_box)

        codec_box = QWidget()
        codec_layout = QHBoxLayout(codec_box)
        codec_layout.setContentsMargins(0, 0, 0, 0)
        codec_layout.setSpacing(4)
        codec_layout.addWidget(QLabel("编码"))
        self.codec_segment = SegmentedControl(
            [(0, "H.265", ""), (1, "AV1", "")],
            use_value_as_id=True,
        )
        self.codec = self.codec_segment.group
        self.codec.idClicked.connect(self._apply_method)
        codec_layout.addWidget(self.codec_segment)
        top_opts.addWidget(codec_box)

        profile_box = QWidget()
        profile_layout = QHBoxLayout(profile_box)
        profile_layout.setContentsMargins(0, 0, 0, 0)
        profile_layout.setSpacing(4)
        profile_layout.addWidget(QLabel("场景"))
        self.profile = QComboBox()
        self.profile.addItem("默认（原帧率）", None)
        for key in sorted(VIDEO_PROFILES):
            self.profile.addItem(key, key)
        self.profile.setMinimumWidth(128)
        profile_layout.addWidget(self.profile)
        top_opts.addWidget(profile_box)
        core_layout.addLayout(top_opts)

        method_row = FlowLayout(h_spacing=6, v_spacing=4)
        method_row.addWidget(QLabel("方案"))
        self.method_segment = SegmentedControl(
            [(key, preset.label, preset.description) for key, preset in METHOD_PRESETS.items()],
            wrap=True,
        )
        self.method = self.method_segment.group
        self.method_buttons: dict[str, QPushButton] = self.method_segment.buttons
        for key, btn in self.method_buttons.items():
            btn.setProperty("method", key)
        self.method_buttons["cpu-balanced"].setChecked(True)
        self.method.idClicked.connect(self._apply_method)
        method_row.addWidget(self.method_segment)
        core_layout.addLayout(method_row)
        layout.addWidget(core_card)

        self.advanced_section = CollapsibleSection(
            "高级微调 · 质量 CRF/CQ · 编码速度 · 帧率与峰值码率",
            expanded=False,
        )
        tuning_layout = self.advanced_section.body_layout

        quality_row = FlowLayout(h_spacing=10, v_spacing=6)
        quality_box = QWidget()
        qbox_layout = QHBoxLayout(quality_box)
        qbox_layout.setContentsMargins(0, 0, 0, 0)
        qbox_layout.setSpacing(6)
        self.quality_label = QLabel("质量 CRF")
        qbox_layout.addWidget(self.quality_label)
        self.crf = QSpinBox()
        self.crf.setRange(0, 63)
        self.crf.setValue(DEFAULT_CRF)
        self.crf.setAccessibleName("质量数值")
        self.quality_stepper = parallelism_controls(self.crf, "CRF/CQ 数值")
        self.quality_up = self.quality_stepper.up_button
        self.quality_down = self.quality_stepper.down_button
        qbox_layout.addWidget(self.quality_stepper)
        quality_row.addWidget(quality_box)

        speed_box = QWidget()
        sbox_layout = QHBoxLayout(speed_box)
        sbox_layout.setContentsMargins(0, 0, 0, 0)
        sbox_layout.setSpacing(6)
        sbox_layout.addWidget(QLabel("编码速度"))
        self.speed_preset = QComboBox()
        self.speed_preset.addItems(
            [
                "ultrafast",
                "superfast",
                "veryfast",
                "faster",
                "fast",
                "medium",
                "slow",
                "slower",
                "veryslow",
            ]
        )
        self.speed_preset.setCurrentText(DEFAULT_PRESET)
        self.speed_preset.setMinimumWidth(112)
        sbox_layout.addWidget(self.speed_preset)
        quality_row.addWidget(speed_box)
        tuning_layout.addLayout(quality_row)

        fps_row = FlowLayout(h_spacing=8, v_spacing=6)
        fps_row.addWidget(QLabel("帧率上限"))
        self.fps_segment = SegmentedControl(
            [(0, "原帧率", ""), (24, "24", ""), (30, "30", ""), (60, "60", ""), (-2, "自定义", "")],
            wrap=True,
            use_value_as_id=True,
        )
        self.fps_choices = self.fps_segment.group
        self.fps_choices.button(0).setChecked(True)
        self.fps_choices.idClicked.connect(self._select_fps)
        fps_row.addWidget(self.fps_segment)
        self.fps = QDoubleSpinBox()
        self.fps.setRange(1, 240)
        self.fps.setDecimals(2)
        self.fps.setMinimumWidth(84)
        self.fps.setValue(48)
        self.fps.setAccessibleName("自定义帧率上限")
        self.fps.setToolTip("仅当源帧率更高时降低帧率")
        self.fps.setVisible(False)
        fps_row.addWidget(self.fps)
        tuning_layout.addLayout(fps_row)

        bitrate_row = FlowLayout(h_spacing=8, v_spacing=6)
        bitrate_row.addWidget(QLabel("峰值码率"))
        self.bitrate_segment = SegmentedControl(
            [(0, "不限", ""), (2, "2M", ""), (4, "4M", ""), (6, "6M", ""), (-2, "自定义", "")],
            wrap=True,
            use_value_as_id=True,
        )
        self.bitrate_choices = self.bitrate_segment.group
        self.bitrate_choices.button(0).setChecked(True)
        self.bitrate_choices.idClicked.connect(self._select_bitrate)
        bitrate_row.addWidget(self.bitrate_segment)
        self.max_bitrate = QLineEdit()
        self.max_bitrate.setMinimumWidth(96)
        self.max_bitrate.setPlaceholderText("如 4.5M")
        self.max_bitrate.setAccessibleName("自定义峰值码率")
        self.max_bitrate.setToolTip("正数及可选 k/M/G 单位；留空即不限")
        self.max_bitrate.textChanged.connect(self._validate_video_bitrate)
        self.max_bitrate.setVisible(False)
        bitrate_row.addWidget(self.max_bitrate)
        self.bitrate_error = text_label("", "fieldError")
        self.bitrate_error.hide()
        bitrate_row.addWidget(self.bitrate_error)
        tuning_layout.addLayout(bitrate_row)
        layout.addWidget(self.advanced_section)

        self.advice_toggle = text_button(
            "选中视频建议 · 选择一条队列视频查看推荐参数与预期",
            "adviceToggle",
            "chevron_right",
            icon_size=14,
        )
        self.advice_toggle.setCheckable(True)
        self.advice_toggle.setChecked(False)
        self.advice_toggle.toggled.connect(self._toggle_advice_details)
        layout.addWidget(self.advice_toggle)

        self.advice_details = SurfaceCard(margins=(12, 8, 12, 8), spacing=4)
        self.advice_source = text_label("", "fileName", wrap=True)
        self.advice_recommendation = text_label("", "", wrap=True)
        self.advice_expectation = text_label("", "muted", wrap=True)
        for widget in (
            self.advice_source,
            text_label("建议设置", "sectionTitle"),
            self.advice_recommendation,
            text_label("体积与画质预期", "sectionTitle"),
            self.advice_expectation,
        ):
            self.advice_details.body_layout.addWidget(widget)
        self.advice_details.hide()
        layout.addWidget(self.advice_details)

        self.profile.currentIndexChanged.connect(self._apply_profile)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["序号", "视频", "状态", "进度 / 结果位置", "操作"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(200)
        setup_interactive_table(
            self.table,
            column_widths={0: 52, 1: 280, 2: 94, 3: 280, 4: 54},
            stretch_columns=(1, 3),
        )
        self.table.setIconSize(QSize(96, 54))
        self.table.setItemDelegateForColumn(1, VideoCellDelegate(self.table))
        self.table.itemSelectionChanged.connect(self._refresh_actions)
        self.table.itemSelectionChanged.connect(self._refresh_advice)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_video_context_menu)

        empty_add = text_button("添加视频", "primaryButton", "add")
        empty_add.clicked.connect(self._choose_files)
        empty_folder = text_button("添加目录", icon_name="folder")
        empty_folder.clicked.connect(self._choose_folder)
        attach_table_empty_state(
            self.table,
            EmptyState(
                "video",
                "视频队列为空",
                "点击添加视频或目录开始转码，也可以直接将视频文件拖放到此处。",
                [empty_add, empty_folder],
            ),
        )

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

        actions = FlowLayout(h_spacing=8, v_spacing=6)
        self.start_one = text_button("开始", "primaryButton", "play")
        self.pause_one = text_button("暂停", icon_name="pause")
        self.stop_one = text_button("停止", icon_name="stop")
        self.start_all = text_button("全部开始", icon_name="play")
        self.pause_all = text_button("全部暂停", icon_name="pause")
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
        self.start_one.clicked.connect(self._start_selected)
        self.pause_one.clicked.connect(self._pause_selected)
        self.stop_one.clicked.connect(self._stop_selected)
        self.start_all.clicked.connect(self._start_everything)
        self.pause_all.clicked.connect(self._pause_everything)
        self.archive_one.clicked.connect(self._archive_selected)
        self.remove_all.clicked.connect(self._remove_all_tasks)
        layout.addLayout(actions)

        enable_file_drop(
            page,
            self._handle_video_drop,
            accept_files=True,
            accept_dirs=True,
            extensions=VIDEO_EXTENSIONS,
            extra_targets=[self.table.viewport()],
        )
        return page

    def _toggle_advice_details(self, expanded: bool) -> None:
        self.advice_details.setVisible(expanded)
        apply_themed_icon(
            self.advice_toggle,
            "chevron_down" if expanded else "chevron_right",
            size=14,
        )

    def _settings_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(12)

        layout.addWidget(
            PageHeader(
                "设置与日志",
                "管理外观主题、统一数据目录、去重删除策略与本机运行日志。",
            )
        )

        appearance_card = SurfaceCard("外观主题")
        self.appearance_segment = SegmentedControl(
            [
                ("system", "跟随系统", "自动匹配操作系统的浅色或深色外观"),
                ("light", "浅色", "始终使用浅色界面"),
                ("dark", "深色", "始终使用深色界面"),
            ],
            wrap=True,
        )
        self.appearance_segment.valueChanged.connect(
            lambda mode: self._set_appearance_mode(str(mode))
        )
        appearance_card.body_layout.addWidget(
            self.appearance_segment, 0, Qt.AlignmentFlag.AlignLeft
        )
        appearance_card.body_layout.addWidget(
            text_label("默认跟随操作系统外观；切换后即时生效并保存。", "muted", wrap=True)
        )
        layout.addWidget(appearance_card)

        storage_card = SurfaceCard("数据目录与数据库")
        storage_layout = storage_card.body_layout
        dir_field = QLineEdit(str(self._runtime.paths.root))
        dir_field.setReadOnly(True)
        dir_field.setCursorPosition(0)
        dir_field.setAccessibleName("用户数据目录")
        dir_field.setToolTip(str(self._runtime.paths.root))
        storage_layout.addWidget(dir_field)

        self._db_summary_label = text_label("", "muted", wrap=True)
        storage_layout.addWidget(self._db_summary_label)

        log_row = FlowLayout(h_spacing=8, v_spacing=6)
        open_dir = text_button("打开数据目录", icon_name="folder")
        open_log = text_button("打开运行日志", icon_name="log")
        self._export_btn = text_button("导出本次日志")
        self._open_export_btn = text_button("打开导出目录", icon_name="folder")
        self._open_export_btn.hide()
        open_dir.clicked.connect(lambda: self._open_location(self._runtime.paths.root))
        open_log.clicked.connect(lambda: self._open_location(self._runtime.log.path))
        self._export_btn.clicked.connect(self._export_log)
        self._open_export_btn.clicked.connect(self._open_export)
        for btn in (open_dir, open_log, self._export_btn, self._open_export_btn):
            log_row.addWidget(btn)
        storage_layout.addLayout(log_row)

        self._settings_status = text_label("", "notice", wrap=True)
        self._settings_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if self._runtime.migrated:
            self._settings_status.setText("已自动迁移旧版数据：" + " · ".join(self._runtime.migrated))
        else:
            self._settings_status.hide()
        storage_layout.addWidget(self._settings_status)
        layout.addWidget(storage_card)

        dedupe_card = SurfaceCard("删除策略与去重参数")
        dedupe_layout = dedupe_card.body_layout
        self.recycle = QCheckBox(
            "删除时移入系统回收站（同时适用于图像去重、视频去重与音频提取源视频清理）"
        )
        self.recycle.setChecked(self._dedupe_settings.move_to_recycle_bin)
        self.recycle.toggled.connect(self._recycle_toggled)
        dedupe_layout.addWidget(self.recycle)
        self._recycle_hint = text_label("", "muted", wrap=True)
        dedupe_layout.addWidget(self._recycle_hint)
        dedupe_btn_row = FlowLayout(h_spacing=8, v_spacing=6)
        self._dedupe_params_btn = text_button("图像去重高级对比参数…", icon_name="settings")
        self._dedupe_params_btn.clicked.connect(self._open_dedupe_settings)
        self._video_dedupe_params_btn = text_button("视频去重高级参数…", icon_name="settings")
        self._video_dedupe_params_btn.clicked.connect(self._open_video_dedupe_settings)
        dedupe_btn_row.addWidget(self._dedupe_params_btn)
        dedupe_btn_row.addWidget(self._video_dedupe_params_btn)
        dedupe_layout.addLayout(dedupe_btn_row)
        layout.addWidget(dedupe_card)

        env_card = SurfaceCard("运行环境与说明")
        env_layout = env_card.body_layout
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
        layout.setContentsMargins(16, 10, 16, 10)
        layout.setSpacing(10)
        layout.addWidget(
            PageHeader(
                "参数与使用指南",
                "汇总视频、音频、图像转码与去重参数的体积、画质及策略说明。",
                compact=True,
            )
        )
        self.guide_browser = QTextBrowser()
        self.guide_browser.setObjectName("guideBrowser")
        self.guide_browser.setOpenExternalLinks(True)
        self.guide_browser.setAccessibleName("参数与使用指南内容")
        theme_manager().register(self.guide_browser, self._apply_guide_theme, invoke_now=True)
        layout.addWidget(self.guide_browser, 1)
        return page

    def _apply_guide_theme(self, palette: ThemePalette | None = None) -> None:
        if not hasattr(self, "guide_browser"):
            return
        active = palette or current_palette()
        bar = self.guide_browser.verticalScrollBar()
        scroll_pos = bar.value() if bar is not None else 0
        self.guide_browser.document().setDefaultStyleSheet(_guide_stylesheet(active))
        self.guide_browser.setMarkdown(guide_markdown())
        if bar is not None:
            bar.setValue(min(scroll_pos, bar.maximum()))
