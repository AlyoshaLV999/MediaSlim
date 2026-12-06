from pathlib import Path

from PIL import Image, ImageDraw

from mediaslim.dedupe.config import Settings
from mediaslim.dedupe.imaging import strict_compare


def make_base(
    path: Path,
    size=(900, 700),
):
    im = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(im)

    draw.ellipse(
        (240, 120, 660, 580),
        fill=(238, 205, 180),
        outline=(50, 40, 40),
        width=4,
    )
    draw.ellipse((340, 290, 380, 325), fill="black")
    draw.ellipse((520, 290, 560, 325), fill="black")
    draw.arc((380, 330, 530, 470), 20, 160, fill=(100, 20, 30), width=5)

    im.save(path, quality=96)


def test_same_different_resolution(tmp_path):
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"

    make_base(a)

    with Image.open(a) as im:
        im.resize((1800, 1400), Image.Resampling.LANCZOS).save(b, quality=98)

    settings = Settings()
    metrics = strict_compare(str(a), str(b), settings)

    assert metrics.same, metrics


def test_subtle_mouth_change_is_different(tmp_path):
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"

    make_base(a)

    with Image.open(a) as src:
        im = src.convert("RGB")

    draw = ImageDraw.Draw(im)
    draw.arc((430, 382, 500, 425), 10, 170, fill=(20, 20, 20), width=5)
    im.save(b)

    settings = Settings()
    metrics = strict_compare(str(a), str(b), settings)

    assert not metrics.same, metrics


def test_early_exit_matches_full_metrics(tmp_path):
    from dataclasses import replace

    a = tmp_path / "base.png"
    b = tmp_path / "changed.png"
    make_base(a)
    with Image.open(a) as src:
        changed = src.convert("RGB")
    ImageDraw.Draw(changed).rectangle((350, 300, 390, 330), fill="red")
    changed.save(b)
    for settings in (
        Settings(),
        replace(Settings(), final_mae_max=0),
        replace(Settings(), local_change_frac_max=0),
        replace(Settings(), final_ssim_min=1),
        replace(Settings(), edge_mismatch_max=0),
        replace(
            Settings(),
            final_mae_max=255,
            final_ssim_min=0,
            edge_mismatch_max=1,
            local_change_frac_max=1,
        ),
    ):
        for other in (a, b):
            full = strict_compare(str(a), str(other), settings)
            fast = strict_compare(str(a), str(other), settings, early_exit=True)
            assert fast.same == full.same
            if full.same:
                assert fast == full
