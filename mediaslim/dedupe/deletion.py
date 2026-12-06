"""Revalidate review snapshots and apply deletions in bounded batches."""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import islice

from send2trash import send2trash

from mediaslim.db.database import Database
from .filesystem import FileInfo, read_file_info, require_unchanged

_TRASH_BATCH_SIZE = 32
_GROUP_BATCH_SIZE = 32


@dataclass(slots=True)
class DeleteStats:
    count: int = 0
    bytes: int = 0
    errors: int = 0

    def add(self, other: DeleteStats) -> None:
        self.count += other.count
        self.bytes += other.bytes
        self.errors += other.errors


@dataclass(slots=True)
class _DeletionPlan:
    keep: list[FileInfo] = field(default_factory=list)
    remove: list[FileInfo] = field(default_factory=list)
    stats: DeleteStats = field(default_factory=DeleteStats)


def _fail(
    plan: _DeletionPlan, logger: logging.Logger, path: str, exc: Exception
) -> None:
    plan.stats.errors += 1
    logger.warning("Delete skipped or failed: %s | %s", path, exc)


def _record_removal(
    plan: _DeletionPlan,
    item: FileInfo,
    recycle: bool,
    logger: logging.Logger,
) -> None:
    plan.stats.count += 1
    plan.stats.bytes += item.file_size
    logger.info(
        "%s: %s",
        "Moved to recycle bin" if recycle else "Permanently deleted",
        item.path,
    )


def _make_plan(
    rows: list[sqlite3.Row],
    selected_ids: set[int],
    logger: logging.Logger,
) -> _DeletionPlan:
    plan = _DeletionPlan()
    ids = {int(row["id"]) for row in rows}
    if not selected_ids or not selected_ids <= ids:
        _fail(plan, logger, "group", ValueError("至少保留一张有效的图像"))
        return plan
    if selected_ids == ids:
        return plan

    for row in rows:
        path = row["path"]
        if row["mtime_ns"] is None:
            _fail(
                plan, logger, path, ValueError("旧版审核记录缺少修改时间，请重新扫描")
            )
            continue
        item = FileInfo(path, int(row["file_size"]), int(row["mtime_ns"]))
        try:
            require_unchanged(item)
        except OSError as exc:
            _fail(plan, logger, path, exc)
            continue

        if int(row["id"]) in selected_ids:
            plan.keep.append(item)
        else:
            plan.remove.append(item)
    return plan


def _ready(
    plan: _DeletionPlan, targets: Iterable[FileInfo], logger: logging.Logger
) -> bool:
    if plan.stats.errors:
        return False
    for files in (plan.keep, targets):
        for item in files:
            try:
                require_unchanged(item)
            except OSError as exc:
                _fail(plan, logger, item.path, exc)
    return not plan.stats.errors


def _check_recycled(
    plan: _DeletionPlan, item: FileInfo, logger: logging.Logger
) -> None:
    try:
        os.lstat(item.path)
    except FileNotFoundError:
        _record_removal(plan, item, True, logger)
    except OSError as exc:
        _fail(plan, logger, item.path, exc)
    else:
        _fail(plan, logger, item.path, OSError("回收后原路径仍存在"))


def _remove_one(
    plan: _DeletionPlan,
    item: FileInfo,
    recycle: bool,
    logger: logging.Logger,
) -> None:
    if not _ready(plan, (item,), logger):
        return
    try:
        if recycle:
            send2trash(item.path)
        else:
            os.unlink(item.path)
    except Exception:
        plan.stats.errors += 1
        logger.exception("Delete failed: %s", item.path)
    else:
        if recycle:
            _check_recycled(plan, item, logger)
        else:
            _record_removal(plan, item, False, logger)


def _trash_batch(
    batch: list[tuple[FileInfo, _DeletionPlan]],
    logger: logging.Logger,
) -> None:
    # Recheck each keeper once per batch. Exclude every target from an
    # invalid group if even one of its scheduled paths has become stale.
    ready: list[tuple[FileInfo, _DeletionPlan]] = []
    start = 0
    while start < len(batch):
        _, plan = batch[start]
        end = start + 1
        while end < len(batch) and batch[end][1] is plan:
            end += 1
        if _ready(plan, (item for item, _ in batch[start:end]), logger):
            ready.extend(batch[start:end])
        start = end
    if not ready:
        return
    if len(ready) == 1:
        item, plan = ready[0]
        _remove_one(plan, item, True, logger)
        return

    try:
        send2trash([item.path for item, _ in ready])
    except Exception:
        logger.warning(
            "Recycle batch failed; checking files individually", exc_info=True
        )
        # A shell operation may move some files before raising. Missing paths
        # are uncertain outcomes and keep their review group for inspection.
        for item, plan in ready:
            try:
                require_unchanged(item)
            except OSError as item_exc:
                _fail(plan, logger, item.path, item_exc)
            else:
                _remove_one(plan, item, True, logger)
    else:
        for item, plan in ready:
            _check_recycled(plan, item, logger)


def _apply_plans(
    plans: Iterable[_DeletionPlan],
    recycle: bool,
    logger: logging.Logger,
) -> None:
    targets = (
        (item, plan) for plan in plans if not plan.stats.errors for item in plan.remove
    )
    if not recycle:
        for item, plan in targets:
            _remove_one(plan, item, False, logger)
        return
    while batch := list(islice(targets, _TRASH_BATCH_SIZE)):
        _trash_batch(batch, logger)


def delete_file(
    path: str,
    recycle: bool,
    logger: logging.Logger,
) -> tuple[bool, int, str]:
    """Delete a standalone path after reconfirming its identity and size."""
    try:
        item = read_file_info(path)
    except OSError as exc:
        logger.warning("Delete skipped: %s | %s", path, exc)
        return False, 0, str(exc)
    plan = _DeletionPlan()
    _remove_one(plan, item, recycle, logger)
    if plan.stats.errors:
        return False, 0, f"无法删除: {path}"
    return True, plan.stats.bytes, ""


def delete_group_unselected(
    rows: Iterable[sqlite3.Row],
    selected_ids: set[int],
    recycle: bool,
    logger: logging.Logger,
) -> DeleteStats:
    """Apply the reviewer's selection with the same checks as automatic deletion."""
    plan = _make_plan(list(rows), selected_ids, logger)
    _apply_plans((plan,), recycle, logger)
    return plan.stats


def auto_deduplicate(
    db: Database,
    recycle: bool,
    logger: logging.Logger,
    progress: Callable[[int, int], None] | None = None,
) -> DeleteStats:
    """Keep each group's largest file and retain groups with any failed operation."""
    total = DeleteStats()
    groups = db.list_groups()
    group_count = len(groups)
    if progress:
        progress(0, group_count)

    for start in range(0, group_count, _GROUP_BATCH_SIZE):
        plans: dict[int, _DeletionPlan] = {}
        for group in groups[start : start + _GROUP_BATCH_SIZE]:
            gid = int(group["id"])
            rows = db.get_group(gid)
            if not rows:
                continue
            keep = int(rows[0]["id"])
            plans[gid] = _make_plan(rows, {keep}, logger)

        _apply_plans(plans.values(), recycle, logger)
        for gid, plan in plans.items():
            total.add(plan.stats)
            if plan.stats.errors == 0:
                db.remove_group(gid)
                logger.info("Auto group resolved: group=%d", gid)
        if progress:
            progress(min(start + _GROUP_BATCH_SIZE, group_count), group_count)

    return total
