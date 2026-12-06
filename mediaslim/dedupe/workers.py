"""Qt worker entry points. Widgets receive work results through queued signals."""

from __future__ import annotations

import logging
import sqlite3

from PySide6.QtCore import QObject, QThread, Signal, Slot

from mediaslim.db.database import Database
from .deletion import DeleteStats, auto_deduplicate, delete_group_unselected
from .scanner import Scanner


class ScanWorker(QObject):
    progress = Signal(object)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, scanner: Scanner, folders: list[str]) -> None:
        super().__init__()
        self.scanner = scanner
        self.folders = folders

    @Slot()
    def run(self) -> None:
        try:
            result = self.scanner.run(self.folders, self.progress.emit)
        except Exception as exc:
            self.scanner.logger.exception("Scan worker failed")
            self.failed.emit(str(exc))
        else:
            self.done.emit(result)


class DeleteWorker(QObject):
    progress = Signal(int, int)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, db: Database, recycle: bool, logger: logging.Logger) -> None:
        super().__init__()
        self.db = db
        self.recycle = recycle
        self.logger = logger

    @Slot()
    def run(self) -> None:
        try:
            result = auto_deduplicate(
                self.db, self.recycle, self.logger, self.progress.emit
            )
        except Exception as exc:
            self.logger.exception("Automatic deletion worker failed")
            self.failed.emit(str(exc))
        else:
            self.done.emit(result)


class ReviewDeleteThread(QThread):
    """Apply one manually reviewed group while the reviewer stays responsive."""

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
            result = delete_group_unselected(
                self._rows, self._selected, self._recycle, self._logger
            )
            if not result.errors:
                self._db.remove_group(self._group)
        except Exception as exc:
            self._logger.exception("Manual review action failed: group=%d", self._group)
            self.error = str(exc)
        else:
            self.result = result
