"""Qt worker threads for video deduplication scan and deletion."""

from __future__ import annotations

import logging
import sqlite3

from PySide6.QtCore import QObject, QThread, Signal, Slot

from mediaslim.db.database import Database
from mediaslim.dedupe.deletion import DeleteStats
from mediaslim.dedupe.video_deletion import (
    auto_deduplicate_videos,
    delete_video_group_unselected,
)
from mediaslim.dedupe.video_scanner import VideoScanner


class VideoScanWorker(QObject):
    progress = Signal(object)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, scanner: VideoScanner, folders: list[str]) -> None:
        super().__init__()
        self.scanner = scanner
        self.folders = folders

    @Slot()
    def run(self) -> None:
        try:
            result = self.scanner.run(self.folders, self.progress.emit)
        except Exception as exc:
            self.scanner.logger.exception("Video scan worker failed")
            self.failed.emit(str(exc))
        else:
            self.done.emit(result)


class VideoDeleteWorker(QObject):
    progress = Signal(int, int)
    done = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        db: Database,
        recycle: bool,
        logger: logging.Logger,
        keep_lowest: bool = False,
    ) -> None:
        super().__init__()
        self.db = db
        self.recycle = recycle
        self.logger = logger
        self.keep_lowest = keep_lowest

    @Slot()
    def run(self) -> None:
        try:
            result = auto_deduplicate_videos(
                self.db,
                self.recycle,
                self.logger,
                self.progress.emit,
                keep_lowest=self.keep_lowest,
            )
        except Exception as exc:
            self.logger.exception("Automatic video deletion worker failed")
            self.failed.emit(str(exc))
        else:
            self.done.emit(result)


class VideoReviewDeleteThread(QThread):
    """Apply one manually reviewed video group off the UI thread."""

    def __init__(
        self,
        db: Database,
        group: int,
        rows: list[sqlite3.Row],
        selected: set[int],
        recycle: bool,
        logger: logging.Logger,
    ) -> None:
        super().__init__()
        self._db = db
        self._group = group
        self._rows = rows
        self._selected = selected
        self._recycle = recycle
        self._logger = logger
        self.result: DeleteStats | None = None
        self.error: str | None = None

    def run(self) -> None:
        try:
            result = delete_video_group_unselected(
                self._rows, self._selected, self._recycle, self._logger
            )
            if not result.errors:
                self._db.remove_video_group(self._group)
        except Exception as exc:
            self._logger.exception("Manual video review action failed: group=%d", self._group)
            self.error = str(exc)
        else:
            self.result = result
