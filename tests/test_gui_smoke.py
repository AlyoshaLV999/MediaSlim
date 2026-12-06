"""GUI smoke tests for the unified MediaSlim MainWindow across all pages."""

import json

from PySide6.QtWidgets import QApplication

from mediaslim.storage import Runtime, RuntimePaths
from mediaslim.ui.main_window import MainWindow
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
)
from mediaslim.ui.theme import apply_appearance


def test_main_window_all_pages_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    app = QApplication.instance() or QApplication([])
    apply_appearance(app)

    paths = RuntimePaths(tmp_path / "MediaSlim")
    runtime = Runtime.open(
        paths,
        legacy_picmatch=tmp_path / "NoPicmatch",
        legacy_transcode=tmp_path / "NoTranscode",
    )
    window = MainWindow(runtime)
    try:
        for index in (
            PAGE_VIDEO,
            PAGE_AUDIO,
            PAGE_EXTRACT,
            PAGE_IMAGE,
            PAGE_DEDUPE_SCAN,
            PAGE_DEDUPE_REVIEW,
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

        window.extract_panel.format_buttons["mp3"].click()
        window.recycle.setChecked(False)
        assert window._save_settings()

        saved = json.loads(paths.settings.read_text(encoding="utf-8"))
        assert saved["extract_format"] == "mp3"
        assert saved["dedupe"]["move_to_recycle_bin"] is False
    finally:
        assert window.close()
