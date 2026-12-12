"""Safe validation and deletion for duplicate video groups."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable

from mediaslim.db.database import Database
from mediaslim.dedupe.deletion import (
    _GROUP_BATCH_SIZE,
    DeleteStats,
    _DeletionPlan,
    _apply_plans,
    _make_plan,
)


def delete_video_group_unselected(
    rows: Iterable[sqlite3.Row],
    selected_ids: set[int],
    recycle: bool,
    logger: logging.Logger,
) -> DeleteStats:
    """Apply the reviewer's selection with file-identity revalidation."""
    plan = _make_plan(list(rows), selected_ids, logger)
    _apply_plans((plan,), recycle, logger)
    return plan.stats


def auto_deduplicate_videos(
    db: Database,
    recycle: bool,
    logger: logging.Logger,
    progress: Callable[[int, int], None] | None = None,
    *,
    keep_lowest: bool = False,
) -> DeleteStats:
    """Keep each group's target-clarity video and delete the rest."""
    total = DeleteStats()
    groups = db.list_video_groups()
    group_count = len(groups)
    if progress:
        progress(0, group_count)

    for start in range(0, group_count, _GROUP_BATCH_SIZE):
        plans: dict[int, _DeletionPlan] = {}
        for group in groups[start : start + _GROUP_BATCH_SIZE]:
            gid = int(group["id"])
            rows = db.get_video_group(gid)
            if not rows:
                continue
            keep = int((rows[-1] if keep_lowest else rows[0])["id"])
            plans[gid] = _make_plan(rows, {keep}, logger)

        _apply_plans(plans.values(), recycle, logger)
        for gid, plan in plans.items():
            total.add(plan.stats)
            if plan.stats.errors == 0:
                db.remove_video_group(gid)
                logger.info("Auto video group resolved: group=%d", gid)
        if progress:
            progress(min(start + _GROUP_BATCH_SIZE, group_count), group_count)

    return total
