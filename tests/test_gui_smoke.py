"""GUI smoke and design-system tests for the unified MediaSlim MainWindow."""

from __future__ import annotations

import json
import logging

from PySide6.QtCore import QEvent, QMimeData, QObject, QPointF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QIcon,
    QImage,
    QPainter,
    QPalette,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QCheckBox,
    QHeaderView,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyleOptionViewItem,
    QToolButton,
)

from mediaslim.audio.core import AudioInfo
from mediaslim.audio.tasks import AudioOptions, AudioTask
from mediaslim.db.database import Database
from mediaslim.dedupe.config import DedupeSettings
from mediaslim.dedupe.imaging import Fingerprint
from mediaslim.dedupe.video_config import VideoDedupeSettings
from mediaslim.dedupe.video_fingerprint import SAMPLE_COUNT, VideoFingerprint
from mediaslim.storage import Runtime, RuntimePaths
from mediaslim.ui.dedupe_reviewer import ReviewerDialog
from mediaslim.ui.main_window import COMPARE_AVAILABLE, MainWindow
from mediaslim.ui.main_window_pages import (
    PAGE_AUDIO,
    PAGE_COMPARE,
    PAGE_DEDUPE_REVIEW,
    PAGE_DEDUPE_SCAN,
    PAGE_EXTRACT,
    PAGE_GUIDE,
    PAGE_IMAGE,
    PAGE_OUTPUT,
    PAGE_SETTINGS,
    PAGE_VIDEO,
    PAGE_VIDEO_DEDUPE,
    SIDEBAR_COLLAPSED_WIDTH,
    SIDEBAR_EXPANDED_WIDTH,
)
from mediaslim.ui.queue_outcome import QueueOutcomeWidget
from mediaslim.ui.theme import (
    DARK_PALETTE,
    LIGHT_PALETTE,
    ThemePalette,
    apply_appearance,
    theme_manager,
)
from mediaslim.ui.video_cell import VideoCellDelegate
from mediaslim.ui.video_dedupe_reviewer import VideoReviewerDialog


def _relative_luminance(hex_color: str) -> float:
    color = QColor(hex_color)
    channels = []
    for c in (color.red(), color.green(), color.blue()):
        s = c / 255.0
        channels.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _assert_palette_wcag(p: ThemePalette) -> None:
    text_pairs = [
        (p.label, p.surface),
        (p.label, p.bg_grouped),
        (p.label, p.surface_subtle),
        (p.label, p.sidebar_bg),
        (p.label_secondary, p.surface),
        (p.label_secondary, p.bg_grouped),
        (p.label_secondary, p.surface_subtle),
        (p.label_secondary, p.sidebar_bg),
        (p.sidebar_active_text, p.sidebar_active),
        ("#ffffff", p.accent_fill),
        ("#ffffff", p.accent_hover),
        (p.accent_text, p.surface),
        (p.accent_text, p.bg_grouped),
        (p.accent_text, p.surface_subtle),
        (p.danger_text, p.surface),
        (p.danger_text, p.danger_tint),
        (p.success_text, p.surface),
        (p.warning_text, p.surface),
        (p.disabled_text, p.disabled_bg),
        (p.badge_text, p.badge_bg),
        (p.label, p.progress_chunk),
    ]
    for fg, bg in text_pairs:
        ratio = _contrast_ratio(fg, bg)
        assert ratio >= 4.5, f"{p.scheme} text {fg} on {bg} contrast {ratio:.2f} < 4.5"

    ui_pairs = [
        (p.border_control, p.surface),
        (p.border_control, p.bg_grouped),
        (p.step_active_border, p.sidebar_active),
        (p.step_active_border, p.surface),
        (p.focus_ring, p.surface),
        (p.focus_ring, p.bg_grouped),
        (p.primary_focus_border, p.accent_fill),
    ]
    for fg, bg in ui_pairs:
        ratio = _contrast_ratio(fg, bg)
        assert ratio >= 3.0, f"{p.scheme} UI {fg} on {bg} contrast {ratio:.2f} < 3.0"


def _make_runtime(tmp_path, monkeypatch) -> tuple[Runtime, RuntimePaths]:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    paths = RuntimePaths(tmp_path / "MediaSlim")
    runtime = Runtime.open(
        paths,
        legacy_picmatch=tmp_path / "NoPicmatch",
        legacy_transcode=tmp_path / "NoTranscode",
    )
    return runtime, paths


def test_wcag_contrast_light_and_dark():
    _assert_palette_wcag(LIGHT_PALETTE)
    _assert_palette_wcag(DARK_PALETTE)


def test_main_window_all_pages_and_settings(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    apply_appearance(app, scheme="light")
    runtime, paths = _make_runtime(tmp_path, monkeypatch)

    window = MainWindow(runtime)
    try:
        for index in (
            PAGE_VIDEO,
            PAGE_AUDIO,
            PAGE_EXTRACT,
            PAGE_IMAGE,
            PAGE_DEDUPE_SCAN,
            PAGE_DEDUPE_REVIEW,
            PAGE_VIDEO_DEDUPE,
            PAGE_OUTPUT,
            PAGE_COMPARE,
            PAGE_GUIDE,
            PAGE_SETTINGS,
        ):
            window.switch_page(index)
            assert window.pages.currentIndex() == index
            assert window._nav_buttons[index].isChecked()

        window._update_review_nav_badge(12)
        assert "12" in window._review_nav_btn.text()
        window._update_video_dedupe_nav_badge(5)
        assert "5" in window._video_dedupe_nav_btn.text()

        window.extract_panel.format_buttons["mp3"].click()
        window.recycle.setChecked(False)
        lowest_idx = window.video_dedupe_panel.keep_mode_combo.findData("lowest")
        assert lowest_idx >= 0
        window.video_dedupe_panel.keep_mode_combo.setCurrentIndex(lowest_idx)
        window.appearance_segment.buttons["dark"].click()
        assert theme_manager().scheme == "dark"
        assert window._save_settings()

        saved = json.loads(paths.settings.read_text(encoding="utf-8"))
        assert saved["appearance"] == "dark"
        assert saved["extract_format"] == "mp3"
        assert saved["dedupe"]["move_to_recycle_bin"] is False
        assert saved["video_dedupe"]["move_to_recycle_bin"] is False
        assert saved["video_dedupe"]["keep_mode"] == "lowest"

        if COMPARE_AVAILABLE:
            vid_a = tmp_path / "a.mp4"
            vid_b = tmp_path / "b.mp4"
            vid_a.write_bytes(b"a")
            vid_b.write_bytes(b"b")
            window.video_dedupe_panel.compare_requested.emit(str(vid_a), str(vid_b), 24.0)
            assert window.pages.currentIndex() == PAGE_COMPARE
            assert window.compare_panel.source_path == vid_a
            assert window.compare_panel.output_path == vid_b
    finally:
        assert window.close()

    # Re-open with persisted dark appearance
    runtime2 = Runtime.open(
        paths,
        legacy_picmatch=tmp_path / "NoPicmatch",
        legacy_transcode=tmp_path / "NoTranscode",
    )
    window2 = MainWindow(runtime2)
    try:
        assert theme_manager().scheme == "dark"
        assert window2.appearance_segment.current_value() == "dark"
    finally:
        apply_appearance(app, scheme="light")
        assert window2.close()


def test_theme_switching_unknown_fallback_and_live_refresh(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    runtime, _ = _make_runtime(tmp_path, monkeypatch)

    class _FakeHints(QObject):
        colorSchemeChanged = Signal(object)

        def __init__(self) -> None:
            super().__init__()
            self._scheme = Qt.ColorScheme.Unknown

        def colorScheme(self):
            return self._scheme

    fake_hints = _FakeHints()
    monkeypatch.setattr(app, "styleHints", lambda: fake_hints)
    palette = apply_appearance(app, scheme="system")
    assert palette.scheme == "light"

    window = MainWindow(runtime)
    try:
        # OS colorSchemeChanged signal drives live Light <-> Dark switch in system mode
        fake_hints._scheme = Qt.ColorScheme.Dark
        fake_hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
        assert theme_manager().scheme == "dark"
        assert app.palette().color(QPalette.ColorRole.Window).name().lower() == DARK_PALETTE.bg_grouped
        assert DARK_PALETTE.accent_text in window.guide_browser.document().defaultStyleSheet()

        fake_hints._scheme = Qt.ColorScheme.Light
        fake_hints.colorSchemeChanged.emit(Qt.ColorScheme.Light)
        assert theme_manager().scheme == "light"
        assert app.palette().color(QPalette.ColorRole.Window).name().lower() == LIGHT_PALETTE.bg_grouped
        assert LIGHT_PALETTE.accent_text in window.guide_browser.document().defaultStyleSheet()

        # Deleting a registered widget (e.g., removed row / closed dialog) must not crash later switches
        from mediaslim.ui.theme import repolish, text_button

        ephemeral = text_button("ephemeral", "primaryButton", "play", icon_size=18)
        ephemeral.setParent(window)
        ephemeral.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        apply_appearance(app, scheme="dark")
        assert theme_manager().scheme == "dark"

        # Role switch on scan_btn (primaryButton -> dangerButton) refreshes icon color (no white-on-pink)
        apply_appearance(app, scheme="light")
        window.dedupe.scan_btn.setObjectName("dangerButton")
        repolish(window.dedupe.scan_btn)
        scan_img = window.dedupe.scan_btn.icon().pixmap(18, 18).toImage()
        non_transparent = [
            scan_img.pixelColor(x, y)
            for x in range(scan_img.width())
            for y in range(scan_img.height())
            if scan_img.pixelColor(x, y).alpha() > 128
        ]
        assert non_transparent
        assert any(c.name().lower() == LIGHT_PALETTE.danger_text for c in non_transparent)

        # Checkable advice_toggle keeps visible accent icon when expanded on white surface
        window.advice_toggle.setChecked(True)
        advice_img = window.advice_toggle.icon().pixmap(14, 14).toImage()
        advice_pixels = [
            advice_img.pixelColor(x, y)
            for x in range(advice_img.width())
            for y in range(advice_img.height())
            if advice_img.pixelColor(x, y).alpha() > 128
        ]
        assert advice_pixels
        assert any(c.name().lower() == LIGHT_PALETTE.accent_text for c in advice_pixels)
    finally:
        apply_appearance(app, scheme="light")
        assert window.close()


def test_compact_860x560_no_overflow_table_height_and_hit_targets(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    apply_appearance(app, scheme="light")
    runtime, _ = _make_runtime(tmp_path, monkeypatch)

    window = MainWindow(runtime)
    try:
        window.resize(860, 560)
        window.show()
        app.processEvents()

        assert window.width() == 860
        assert window.height() == 560
        assert window.nav_host.width() == SIDEBAR_COLLAPSED_WIDTH

        for index in range(11):
            window.switch_page(index)
            app.processEvents()
            page = window.pages.currentWidget()
            assert page is not None
            if isinstance(page, QScrollArea):
                assert page.horizontalScrollBar().maximum() == 0, f"Page {index} has H-scrollbar"
                inner = page.widget()
                assert inner is not None
                assert inner.width() <= page.viewport().width() + 1, f"Page {index} inner overflow"
            else:
                assert page.width() <= window.pages.width() + 1, f"Page {index} width overflow"

            for btn in page.findChildren(QPushButton) + page.findChildren(QToolButton):
                if btn.isVisible() and btn.width() > 0 and btn.height() > 0:
                    assert btn.width() >= 20 and btn.height() >= 20, (
                        f"Page {index} button '{btn.text() or btn.accessibleName()}' "
                        f"hit target too small: {btn.width()}x{btn.height()}"
                    )

        window.switch_page(PAGE_VIDEO)
        app.processEvents()
        assert window.table.height() >= 200, f"Video table collapsed to {window.table.height()}px"
        video_scroll = window.pages.currentWidget()
        assert isinstance(video_scroll, QScrollArea)
        assert video_scroll.verticalScrollBar().maximum() == 0

        # SegmentedControls lay out horizontally rather than collapsing into narrow vertical stacks
        assert window.method_segment.height() <= 60
        window.switch_page(PAGE_AUDIO)
        app.processEvents()
        assert window.audio_panel.table.height() >= 180
        assert window.audio_panel.format_segment.height() <= 60
        assert window.audio_panel.sample_segment.height() <= 60
        assert window.audio_panel.bitrate_segment.height() <= 60

        window.switch_page(PAGE_EXTRACT)
        app.processEvents()
        assert window.extract_panel.table.height() >= 180
        assert window.extract_panel.format_segment.height() <= 60
        assert window.extract_panel.output_mode_segment.height() <= 60

        window.switch_page(PAGE_IMAGE)
        app.processEvents()
        assert window.image_panel.table.height() >= 180
        assert window.image_panel.format_segment.height() <= 60

        # All 5 tables use alternating row colors and Interactive column resize
        for tbl in (
            window.table,
            window.audio_panel.table,
            window.extract_panel.table,
            window.image_panel.table,
            window.output_panel.table,
        ):
            assert tbl.alternatingRowColors()
            header = tbl.horizontalHeader()
            for col in range(tbl.columnCount()):
                assert header.sectionResizeMode(col) == QHeaderView.ResizeMode.Interactive
            assert tbl.horizontalHeaderItem(tbl.columnCount() - 1).text() == "操作"

        # Responsive 2-column stacking (<960px) vs side-by-side (>=1180px) on both dedupe pages
        window.switch_page(PAGE_DEDUPE_SCAN)
        app.processEvents()
        assert window.dedupe.content_layout.direction() == QBoxLayout.Direction.TopToBottom

        window.switch_page(PAGE_VIDEO_DEDUPE)
        app.processEvents()
        assert window.video_dedupe_panel.content_layout.direction() == QBoxLayout.Direction.TopToBottom

        window.resize(1180, 740)
        app.processEvents()
        assert window.nav_host.width() == SIDEBAR_EXPANDED_WIDTH
        assert window.video_dedupe_panel.content_layout.direction() == QBoxLayout.Direction.LeftToRight
        window.switch_page(PAGE_DEDUPE_SCAN)
        app.processEvents()
        assert window.dedupe.content_layout.direction() == QBoxLayout.Direction.LeftToRight
    finally:
        assert window.close()


def test_stepper_disabled_sync_menu_shortcuts_and_validation(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    apply_appearance(app, scheme="light")
    runtime, _ = _make_runtime(tmp_path, monkeypatch)

    window = MainWindow(runtime)
    try:
        # ImagePanel PNG mode disables quality AND both stepper buttons
        window.switch_page(PAGE_IMAGE)
        window.image_panel.format_segment.set_value("png")
        app.processEvents()
        assert not window.image_panel.quality.isEnabled()
        assert not window.image_panel.quality_stepper.up_button.isEnabled()
        assert not window.image_panel.quality_stepper.down_button.isEnabled()
        assert window.image_panel.quality_stepper.up_button.width() >= 28
        assert window.image_panel.quality_stepper.up_button.height() >= 28

        window.image_panel.format_segment.set_value("webp")
        window.image_panel.lossless.setChecked(False)
        app.processEvents()
        assert window.image_panel.quality.isEnabled()
        assert (
            window.image_panel.quality_stepper.up_button.isEnabled()
            or window.image_panel.quality_stepper.down_button.isEnabled()
        )

        # Sidebar toggle (Ctrl+B)
        window.resize(1180, 740)
        app.processEvents()
        assert window.nav_host.width() == SIDEBAR_EXPANDED_WIDTH
        window.toggle_sidebar()
        assert window.nav_host.width() == SIDEBAR_COLLAPSED_WIDTH
        window.toggle_sidebar()
        assert window.nav_host.width() == SIDEBAR_EXPANDED_WIDTH

        # Native menu bar actions & shortcuts
        titles = [act.text() for act in window.menuBar().actions()]
        assert any("文件" in t for t in titles)
        assert any("视图" in t for t in titles)
        assert any("任务" in t for t in titles)
        assert any("帮助" in t for t in titles)
        shortcuts = {
            key: act.shortcut().toString()
            for key, act in window._menu_actions.items()
            if not act.shortcut().isEmpty()
        }
        for required in ("Ctrl+O", "Ctrl+Shift+O", "Ctrl+B", "Ctrl+,", "F1", "Del", "F11"):
            assert required in shortcuts.values()
        for num in range(1, 10):
            assert f"Ctrl+{num}" in shortcuts.values()

        # Triggering menu actions routes properly
        window._menu_actions["page_4"].trigger()
        assert window.pages.currentIndex() == PAGE_DEDUPE_SCAN
        window._menu_actions["guide"].trigger()
        assert window.pages.currentIndex() == PAGE_GUIDE
        window._menu_actions["settings"].trigger()
        assert window.pages.currentIndex() == PAGE_SETTINGS
        window._menu_actions["toggle_sidebar"].trigger()
        assert window.nav_host.width() == SIDEBAR_COLLAPSED_WIDTH
        window._menu_actions["toggle_sidebar"].trigger()
        assert window.nav_host.width() == SIDEBAR_EXPANDED_WIDTH

        # Inline validation (#fieldError + [invalid="true"])
        window.switch_page(PAGE_VIDEO)
        window.advanced_section.set_expanded(True)
        window.bitrate_choices.button(-2).click()
        window.max_bitrate.setText("bad_rate")
        app.processEvents()
        assert window.max_bitrate.property("invalid") is True
        assert not window.bitrate_error.isHidden()
        window.max_bitrate.setText("4M")
        app.processEvents()
        assert window.max_bitrate.property("invalid") is False
        assert window.bitrate_error.isHidden()

        window.switch_page(PAGE_AUDIO)
        window.audio_panel.format_buttons["ogg"].click()
        window.audio_panel.sample_custom.setValue(22.05)
        window.audio_panel.sample_custom_button.click()
        app.processEvents()
        assert window.audio_panel.sample_custom.property("invalid") is True
        assert not window.audio_panel.sample_error.isHidden()

        # F11 toggles fullscreen ON and OFF even while menuBar() is hidden
        window.show()
        window.switch_page(PAGE_COMPARE)
        app.processEvents()
        QTest.keyClick(window, Qt.Key.Key_F11)
        app.processEvents()
        assert window.compare_fullscreen is True
        assert not window.menuBar().isVisible()
        QTest.keyClick(window, Qt.Key.Key_F11)
        app.processEvents()
        assert window.compare_fullscreen is False
        assert window.menuBar().isVisible()

        # Drag-and-drop (DragEnter -> DragMove -> Drop) works without QDragMoveEvent crash
        drop_dir = tmp_path / "drop_scan_dir"
        drop_dir.mkdir()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(drop_dir))])
        target = window.dedupe.folder_list.viewport()
        pos = QPointF(10, 10)
        enter = QDragEnterEvent(pos.toPoint(), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        move = QDragMoveEvent(pos.toPoint(), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        drop = QDropEvent(pos, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(target, enter)
        QApplication.sendEvent(target, move)
        QApplication.sendEvent(target, drop)
        assert enter.isAccepted()
        assert move.isAccepted()
        assert drop.isAccepted()
        assert window.dedupe.folder_list.count() == 1

        # Busy guard blocks folder removal during active scan
        window.dedupe._set_task_busy(True)
        window.dedupe.folder_list.selectAll()
        window.dedupe.remove_folder()
        assert window.dedupe.folder_list.count() == 1
        window.dedupe._set_task_busy(False)
        window.dedupe.remove_folder()
        assert window.dedupe.folder_list.count() == 0

        # Empty video queue disables remove_all
        assert not window.remove_all.isEnabled()
    finally:
        if window.compare_fullscreen:
            window._leave_compare_fullscreen()
        assert window.close()


def test_output_panel_sorting_preserves_widgets_and_numeric_bytes(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    apply_appearance(app, scheme="light")
    runtime, _ = _make_runtime(tmp_path, monkeypatch)

    window = MainWindow(runtime)
    try:
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        small = out_dir / "z_small.mp4"
        medium = out_dir / "a_medium.mp4"
        large = out_dir / "m_large.mp4"
        small.write_bytes(b"s" * 200)
        medium.write_bytes(b"m" * 2048)
        large.write_bytes(b"l" * 1_500_000)

        src = tmp_path / "src.mp4"
        src.write_bytes(b"x" * 100)

        panel = window.output_panel
        panel.output_path.setText(str(out_dir))
        panel.pairs = {large: src}
        items = [(small, 200), (medium, 2048), (large, 1_500_000)]

        # Simulate OutputScanThread delivery
        from mediaslim.ui.output_view import OutputScanThread

        panel.scanner = OutputScanThread(out_dir)
        panel._items_ready(items)
        panel.scanner.deleteLater()
        panel.scanner = None

        panel.table.sortItems(1, Qt.SortOrder.AscendingOrder)
        names_asc = [panel.table.item(r, 0).text() for r in range(3)]
        assert names_asc == ["z_small.mp4", "a_medium.mp4", "m_large.mp4"]

        for r, expected_name in enumerate(names_asc):
            del_btn = panel.table.cellWidget(r, 3)
            assert isinstance(del_btn, QPushButton)
            assert expected_name in del_btn.accessibleName()
            cmp_btn = panel.table.cellWidget(r, 2)
            if expected_name == "m_large.mp4":
                assert isinstance(cmp_btn, QPushButton)
                assert expected_name in cmp_btn.accessibleName()
            else:
                assert cmp_btn is None

        panel.table.sortItems(1, Qt.SortOrder.DescendingOrder)
        names_desc = [panel.table.item(r, 0).text() for r in range(3)]
        assert names_desc == ["m_large.mp4", "a_medium.mp4", "z_small.mp4"]
    finally:
        assert window.close()


def test_outcome_delegate_and_reviewer_button_semantics(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_appearance(app, scheme="light")

    # QueueOutcomeWidget uses dynamic properties instead of inline styleSheets
    outcome = QueueOutcomeWidget()
    task = AudioTask(
        "id1",
        tmp_path / "song.wav",
        AudioOptions("mp3", None, 192, tmp_path),
        AudioInfo(size_bytes=5_000_000, codec="pcm_s16le", sample_rate=44100, channels=2, duration_seconds=10.0),
        elapsed_seconds=1.5,
        encode_speed=2.0,
        remaining_seconds=3.0,
        output_bitrate_bps=192_000.0,
    )
    outcome.show_progress(task, audio_projection_bps=192_000.0)
    assert outcome.primary.styleSheet() == ""
    assert outcome.secondary.styleSheet() == ""
    assert outcome.secondary.property("tone") == "positive"
    outcome.show_result(None, "failed", error=True)
    assert outcome.result_message.styleSheet() == ""
    assert outcome.result_message.property("tone") == "error"

    # VideoCellDelegate paints cleanly in Light & Dark without errors
    delegate = VideoCellDelegate()
    for scheme in ("light", "dark"):
        apply_appearance(app, scheme=scheme)
        img = QImage(360, 100, QImage.Format.Format_ARGB32)
        painter = QPainter(img)
        opt = QStyleOptionViewItem()
        opt.rect = img.rect()
        from PySide6.QtWidgets import QTableWidget, QTableWidgetItem

        tbl = QTableWidget(1, 1)
        item = QTableWidgetItem("clip.mp4")
        item.setData(Qt.ItemDataRole.UserRole, [("H265", "#e5f3f1"), ("12.3 MB", "#dcecfb")])
        tbl.setItem(0, 0, item)
        delegate.paint(painter, opt, tbl.model().index(0, 0))
        painter.end()

    # Reviewer confirm button uses explicit destructive wording/role when deleting
    db = Database(tmp_path / "rev.db")
    try:
        import threading
        import numpy as np

        a = tmp_path / "a.mp4"
        b = tmp_path / "b.mp4"
        a.write_bytes(b"a" * 3000)
        b.write_bytes(b"b" * 1000)
        fps = [
            VideoFingerprint(
                path=str(p),
                file_size=sz,
                mtime_ns=p.stat().st_mtime_ns,
                duration=5.0,
                width=w,
                height=h,
                fps=30.0,
                bitrate=sz * 8,
                codec="h264",
                frame_hashes=(0,) * SAMPLE_COUNT,
                frame_valid=bytes([2] * SAMPLE_COUNT),
                frame_thumbs=np.zeros((SAMPLE_COUNT, 32, 32), dtype=np.uint8),
                frame_hists=np.zeros((SAMPLE_COUNT, 64), dtype=np.float32),
                preview_jpg=b"",
            )
            for p, w, h, sz in [(a, 1920, 1080, 3000), (b, 640, 360, 1000)]
        ]
        db.save_video_fingerprints(fps)
        db.replace_video_groups([fps], threading.Event())
        dlg = VideoReviewerDialog(db, VideoDedupeSettings(), logging.getLogger("test_rev"))
        try:
            assert dlg.confirm_btn.objectName() == "dangerButton"
            assert "清理 1 项" in dlg.confirm_btn.text()
            dlg.cards[0].check.setChecked(True)
            dlg.cards[1].check.setChecked(True)
            assert dlg.confirm_btn.objectName() == "primaryButton"
            assert "全部保留" in dlg.confirm_btn.text()
        finally:
            dlg.deleteLater()
    finally:
        db.close()


def test_confirm_destructive_and_settings_restore_defaults(monkeypatch):
    from mediaslim.dedupe.config import DedupeSettings
    from mediaslim.ui.components import confirm_destructive
    from mediaslim.ui.dedupe_settings_dialog import DedupeSettingsDialog
    from mediaslim.ui.video_dedupe_settings_dialog import VideoDedupeSettingsDialog

    _app = QApplication.instance() or QApplication([])
    observed: list[tuple[bool, bool]] = []

    def fake_exec(box: QMessageBox) -> int:
        default_btn = box.defaultButton()
        destructive_is_default = (
            default_btn is not None
            and box.buttonRole(default_btn) == QMessageBox.ButtonRole.DestructiveRole
        )
        observed.append((destructive_is_default, box.escapeButton() is not None))
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert confirm_destructive(None, "确认删除", "将永久删除 1 项", "永久删除") is False
    assert observed == [(False, True)]

    img_draft = DedupeSettings.default_for_machine()
    img_dialog = DedupeSettingsDialog(img_draft)
    try:
        img_dialog.controls["candidate_phash_distance"].setValue(25)
        img_dialog.restore_defaults()
        assert (
            img_dialog.controls["candidate_phash_distance"].value()
            == DedupeSettings.default_for_machine().candidate_phash_distance
        )
    finally:
        img_dialog.deleteLater()

    vid_draft = VideoDedupeSettings.default_for_machine()
    vid_dialog = VideoDedupeSettingsDialog(vid_draft)
    try:
        vid_dialog.controls["frame_phash_max_dist"].setValue(28)
        vid_dialog.restore_defaults()
        assert (
            vid_dialog.controls["frame_phash_max_dist"].value()
            == VideoDedupeSettings.default_for_machine().frame_phash_max_dist
        )
    finally:
        vid_dialog.deleteLater()


def _opaque_icon_colors(button: QPushButton, mode: QIcon.Mode) -> list[QColor]:
    img = button.icon().pixmap(18, 18, mode).toImage()
    return [
        img.pixelColor(x, y)
        for x in range(img.width())
        for y in range(img.height())
        if img.pixelColor(x, y).alpha() > 128
    ]


def test_disabled_icon_colors_empty_state_fit_and_dual_mode_render(tmp_path, monkeypatch):
    import threading
    import numpy as np

    from mediaslim.ui.theme import text_button

    app = QApplication.instance() or QApplication([])
    runtime, _ = _make_runtime(tmp_path, monkeypatch)
    window = MainWindow(runtime)
    try:
        # 1. Disabled primaryButton & dangerButton icons use disabled_text (never washed-out #ffffff)
        danger_icon_btn = text_button("停止", "dangerButton", "stop")
        danger_icon_btn.setParent(window)
        icon_only_primary = text_button("", "primaryButton", "play")
        icon_only_primary.setParent(window)
        icon_only_primary.resize(40, 32)
        for scheme, pal in (("light", LIGHT_PALETTE), ("dark", DARK_PALETTE)):
            apply_appearance(app, scheme=scheme)
            app.processEvents()
            expected = QColor(pal.disabled_text)
            for btn in (window.start_one, window.dedupe.scan_btn, danger_icon_btn, icon_only_primary):
                btn.setEnabled(False)
                app.processEvents()
                pixels = _opaque_icon_colors(btn, QIcon.Mode.Disabled)
                assert pixels
                assert all(c.name().lower() != "#ffffff" for c in pixels)
                assert any(
                    abs(c.red() - expected.red()) <= 4
                    and abs(c.green() - expected.green()) <= 4
                    and abs(c.blue() - expected.blue()) <= 4
                    for c in pixels
                ), f"{scheme} {btn.objectName()} disabled icon missing {pal.disabled_text}"
            rendered = icon_only_primary.grab().toImage()
            rendered_cols = {
                rendered.pixelColor(x, y).name().lower()
                for x in range(rendered.width())
                for y in range(rendered.height())
            }
            assert "#ffffff" not in rendered_cols and "#fefefe" not in rendered_cols
            assert any(
                abs(QColor(c).red() - expected.red()) <= 4
                and abs(QColor(c).green() - expected.green()) <= 4
                and abs(QColor(c).blue() - expected.blue()) <= 4
                for c in rendered_cols
            )
            danger_icon_btn.setEnabled(True)
            assert any(
                c.name().lower() == pal.danger_text
                for c in _opaque_icon_colors(danger_icon_btn, QIcon.Mode.Normal)
            )
            for disc_btn in (window.advice_toggle, window.advanced_section.header_button):
                disc_btn.setEnabled(False)
                app.processEvents()
                disc_icon_cols = _opaque_icon_colors(disc_btn, QIcon.Mode.Disabled)
                assert disc_icon_cols
                assert any(
                    abs(c.red() - expected.red()) <= 4
                    and abs(c.green() - expected.green()) <= 4
                    and abs(c.blue() - expected.blue()) <= 4
                    for c in disc_icon_cols
                )
                disc_grab = disc_btn.grab().toImage()
                assert disc_grab.pixelColor(disc_grab.width() // 2, 4).name().lower() == pal.disabled_bg
                disc_btn.setEnabled(True)

        # 2. Checkable toolbar options use QCheckBox and video dedupe controls are unambiguous
        for panel_widgets in (
            (window.skip_matching, window.auto_archive),
            (window.audio_panel.skip_matching, window.audio_panel.auto_archive),
            (window.image_panel.skip_matching, window.image_panel.auto_archive),
        ):
            for control in panel_widgets:
                assert isinstance(control, QCheckBox)

        assert (
            window.video_dedupe_panel.keep_mode_combo.currentText()
            != window.video_dedupe_panel.delete_btn.text()
        )
        assert not window.compare_panel.empty_state.isHidden()
        assert window.compare_panel.status.isHidden()
        window.compare_panel.set_status("对比已关闭")
        assert not window.compare_panel.status.isHidden()
        window.compare_panel.clear()
        assert window.compare_panel.status.isHidden()

        # 3. EmptyState fits inside audio/image/dedupe viewports at 860x560 without clipping
        apply_appearance(app, scheme="light")
        window.resize(860, 560)
        window.show()
        app.processEvents()
        for page_idx, es, container in (
            (
                PAGE_AUDIO,
                window.audio_panel.table.viewport().findChild(object, "emptyState"),
                window.audio_panel.table.viewport(),
            ),
            (
                PAGE_EXTRACT,
                window.extract_panel.table.viewport().findChild(object, "emptyState"),
                window.extract_panel.table.viewport(),
            ),
            (
                PAGE_IMAGE,
                window.image_panel.table.viewport().findChild(object, "emptyState"),
                window.image_panel.table.viewport(),
            ),
            (
                PAGE_DEDUPE_SCAN,
                window.dedupe._folders.widget(1),
                window.dedupe._folders,
            ),
        ):
            window.switch_page(page_idx)
            app.processEvents()
            assert es is not None
            assert es.minimumSizeHint().height() <= container.height()
            assert es.subtitle_label.geometry().bottom() < es.height()
            for btn in es.findChildren(QPushButton):
                assert btn.y() + btn.height() <= es.height()
                assert btn.y() >= es.subtitle_label.geometry().bottom()
            if page_idx in (PAGE_AUDIO, PAGE_EXTRACT, PAGE_IMAGE):
                assert es.property("embedded") is True
                sc = window.pages.currentWidget()
                assert isinstance(sc, QScrollArea)
                assert sc.verticalScrollBar().maximum() == 0

        # Expanding sidebar at 860x560 must still keep audio/extract/image EmptyState unclipped
        window.toggle_sidebar()
        app.processEvents()
        try:
            for page_idx, es, container in (
                (
                    PAGE_AUDIO,
                    window.audio_panel.table.viewport().findChild(object, "emptyState"),
                    window.audio_panel.table.viewport(),
                ),
                (
                    PAGE_EXTRACT,
                    window.extract_panel.table.viewport().findChild(object, "emptyState"),
                    window.extract_panel.table.viewport(),
                ),
                (
                    PAGE_IMAGE,
                    window.image_panel.table.viewport().findChild(object, "emptyState"),
                    window.image_panel.table.viewport(),
                ),
            ):
                window.switch_page(page_idx)
                app.processEvents()
                assert es is not None
                assert es.minimumSizeHint().height() <= container.height()
                for btn in es.findChildren(QPushButton):
                    assert btn.y() + btn.height() <= es.height()
        finally:
            window.toggle_sidebar()
            app.processEvents()

        # VideoDedupePanel fits cleanly at 1180x740 without vertical scroll bisection
        window.resize(1180, 740)
        window.switch_page(PAGE_VIDEO_DEDUPE)
        app.processEvents()
        vd_scroll = window.video_dedupe_panel.findChild(QScrollArea)
        assert vd_scroll is not None
        assert vd_scroll.verticalScrollBar().maximum() == 0
        assert window.video_dedupe_panel.subfolders.isVisible()

        # 4. QueueOutcomeWidget, DedupeReviewerDialog & VideoReviewerDialog render in Light & Dark
        db = Database(tmp_path / "dual_review.db")
        try:
            img_a = tmp_path / "a.png"
            img_b = tmp_path / "b.png"
            QImage(48, 48, QImage.Format.Format_RGB32).save(str(img_a))
            QImage(32, 32, QImage.Format.Format_RGB32).save(str(img_b))
            img_fps = [
                Fingerprint(
                    path=str(p),
                    file_size=p.stat().st_size,
                    width=w,
                    height=w,
                    phash=0,
                    hist=np.zeros(64, dtype=np.float32),
                    mtime_ns=p.stat().st_mtime_ns,
                )
                for p, w in ((img_a, 48), (img_b, 32))
            ]
            db.save_fingerprints(img_fps)
            db.replace_groups([img_fps], threading.Event())

            vid_a = tmp_path / "va.mp4"
            vid_b = tmp_path / "vb.mp4"
            vid_a.write_bytes(b"a" * 3000)
            vid_b.write_bytes(b"b" * 1000)
            vid_fps = [
                VideoFingerprint(
                    path=str(p),
                    file_size=sz,
                    mtime_ns=p.stat().st_mtime_ns,
                    duration=5.0,
                    width=w,
                    height=h,
                    fps=30.0,
                    bitrate=sz * 8,
                    codec="h264",
                    frame_hashes=(0,) * SAMPLE_COUNT,
                    frame_valid=bytes([2] * SAMPLE_COUNT),
                    frame_thumbs=np.zeros((SAMPLE_COUNT, 32, 32), dtype=np.uint8),
                    frame_hists=np.zeros((SAMPLE_COUNT, 64), dtype=np.float32),
                    preview_jpg=b"",
                )
                for p, w, h, sz in ((vid_a, 1920, 1080, 3000), (vid_b, 640, 360, 1000))
            ]
            db.save_video_fingerprints(vid_fps)
            db.replace_video_groups([vid_fps], threading.Event())

            outcome = QueueOutcomeWidget()
            outcome.resize(320, 88)
            img_dlg = ReviewerDialog(db, DedupeSettings(), logging.getLogger("test_img_rev"))
            vid_dlg = VideoReviewerDialog(db, VideoDedupeSettings(), logging.getLogger("test_vid_rev"))
            try:
                for scheme in ("light", "dark"):
                    apply_appearance(app, scheme=scheme)
                    app.processEvents()
                    assert not outcome.grab().isNull()
                    assert not img_dlg.grab().isNull()
                    assert not vid_dlg.grab().isNull()
                    assert img_dlg.confirm_btn.objectName() == "dangerButton"
                    assert vid_dlg.confirm_btn.objectName() == "dangerButton"
            finally:
                img_dlg.deleteLater()
                vid_dlg.deleteLater()
                outcome.deleteLater()
        finally:
            db.close()
    finally:
        apply_appearance(app, scheme="light")
        assert window.close()
