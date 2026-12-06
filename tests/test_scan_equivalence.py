"""Exercise normal scanning against complete comparison metrics."""
import logging
from dataclasses import replace

from PIL import Image, ImageDraw

from mediaslim.db.database import Database
from mediaslim.dedupe import scanner
from mediaslim.dedupe.config import Settings
from mediaslim.dedupe.scanner import Scanner
from tests.test_compare import make_base


def test_scan_matches_complete_verification(tmp_path, monkeypatch):
    images = tmp_path / "images"
    images.mkdir()
    base = images / "base.png"
    make_base(base)
    with Image.open(base) as source:
        source.save(images / "copy.png")
        source.resize((1800, 1400)).save(images / "large.png")
        changed = source.copy()
    ImageDraw.Draw(changed).rectangle((400, 350, 430, 380), fill="black")
    changed.save(images / "changed.png")
    (images / "broken.png").write_bytes(b"invalid image")

    settings = replace(Settings(), candidate_phash_distance=64, candidate_hist_corr_min=-1)
    compare = scanner.strict_compare

    def run(name):
        db = Database(tmp_path / name)
        try:
            result = Scanner(db, settings, logging.getLogger(__name__)).run([str(images)])
            groups = sorted(
                sorted(row["path"] for row in db.get_group(group["id"]))
                for group in db.list_groups()
            )
            return result, groups
        finally:
            db.close()

    fast_result, fast_groups = run("fast.db")

    def complete(*args, **kwargs):
        kwargs["early_exit"] = False
        return compare(*args, **kwargs)

    monkeypatch.setattr(scanner, "strict_compare", complete)
    full_result, full_groups = run("full.db")
    assert fast_result == full_result
    assert fast_groups == full_groups
    assert fast_groups
    assert len(fast_result.errors) == 1
