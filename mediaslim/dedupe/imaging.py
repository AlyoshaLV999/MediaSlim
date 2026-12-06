from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageOps, TiffImagePlugin

from .config import Settings
from .filesystem import FileInfo, is_reparse_point, open_checked, read_file_info

ALGO_VERSION = 2
FINGERPRINT_SIDE = 256
THUMB_SIDE = 64
HISTOGRAM_BINS = 24 * 16

SUPPORTED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"
}


@dataclass(slots=True)
class Fingerprint:
    path: str
    file_size: int
    width: int
    height: int
    phash: int
    hist: np.ndarray
    mtime_ns: int = 0
    thumb64: bytes = b""
    file_hash: str | None = None

    @property
    def file_info(self) -> FileInfo:
        return FileInfo(self.path, self.file_size, self.mtime_ns)


@dataclass(slots=True)
class CompareMetrics:
    same: bool
    ssim: float
    mae: float
    edge_mismatch: float
    local_change_frac: float
    reason: str


_VerificationImage = tuple[int, int, np.ndarray]


@dataclass(slots=True)
class _PendingImageLoad:
    event: threading.Event
    image: _VerificationImage | None = None
    error: BaseException | None = None


class ImageArrayCache:
    """Thread-safe byte-bounded LRU cache for verification grayscale images."""

    def __init__(
        self, max_bytes: int, max_side: int = 1600,
        files: Mapping[str, FileInfo] | None = None,
    ) -> None:
        self.max_bytes = max(0, int(max_bytes))
        self.max_side = max_side
        self._files = files if files is not None else {}
        self._bytes = 0
        self._items: OrderedDict[str, _VerificationImage] = OrderedDict()
        self._loading: dict[str, _PendingImageLoad] = {}
        self._lock = threading.Lock()

    def get(self, path: str) -> _VerificationImage:
        with self._lock:
            cached = self._items.get(path)
            if cached is not None:
                self._items.move_to_end(path)
                return cached

            pending = self._loading.get(path)
            if pending is None:
                pending = _PendingImageLoad(threading.Event())
                self._loading[path] = pending
                owner = True
            else:
                owner = False

        if not owner:
            pending.event.wait()
            if pending.error is not None:
                raise pending.error
            if pending.image is None:
                raise RuntimeError(f"Image cache load failed without result: {path}")
            return pending.image

        try:
            image = _verification_image(self.read_rgb(path), self.max_side)
        except BaseException as exc:
            with self._lock:
                pending.error = exc
                self._loading.pop(path, None)
                pending.event.set()
            raise

        with self._lock:
            pending.image = image
            size_bytes = image[2].nbytes
            if 0 < size_bytes <= self.max_bytes:
                while self._items and self._bytes + size_bytes > self.max_bytes:
                    _, evicted = self._items.popitem(last=False)
                    self._bytes -= evicted[2].nbytes
                if self._bytes + size_bytes <= self.max_bytes:
                    self._items[path] = image
                    self._bytes += size_bytes

            self._loading.pop(path, None)
            pending.event.set()

        return image

    def read_rgb(self, path: str) -> np.ndarray:
        """Decode a comparison input against the scan snapshot, when available."""
        return _read_rgb(path, self._files.get(path))

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


def discover_images(
    folders: list[str],
    include_subfolders: bool,
    stop_event: threading.Event | None = None,
) -> list[FileInfo]:
    """Discover regular images without following nested symlinks or junctions."""
    out: list[FileInfo] = []
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    pending = [os.path.realpath(folder) for folder in reversed(folders)]
    while pending:
        if stop_event is not None and stop_event.is_set():
            break
        directory = pending.pop()
        key = os.path.normcase(directory)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)

        with os.scandir(directory) as entries:
            for entry in entries:
                if stop_event is not None and stop_event.is_set():
                    return out
                if entry.is_symlink():
                    continue
                if include_subfolders and entry.is_dir(follow_symlinks=False):
                    if os.name != "nt" or not is_reparse_point(entry.stat(follow_symlinks=False)):
                        pending.append(entry.path)
                    continue
                if os.path.splitext(entry.name)[1].lower() not in SUPPORTED_EXTENSIONS:
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue

                key = os.path.normcase(entry.path)
                if key in seen_files:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not is_reparse_point(info):
                    out.append(FileInfo(entry.path, info.st_size, info.st_mtime_ns))
                    seen_files.add(key)
    return out


def load_rgb(path: str) -> np.ndarray:
    """Decode the first frame in its displayed orientation."""
    return _read_rgb(path)


def _read_rgb(path: str, expected: FileInfo | None = None) -> np.ndarray:
    source_context = open_checked(expected) if expected else nullcontext(path)
    with source_context as source, Image.open(source) as im:
        image = ImageOps.exif_transpose(im)
        return np.asarray(image.convert("RGB"))


def _phash64(gray: np.ndarray) -> int:
    small = cv2.resize(
        gray,
        (32, 32),
        interpolation=cv2.INTER_AREA,
    ).astype(np.float32)
    dct = cv2.dct(small)
    vals = dct[:8, :8].flatten()
    med = float(np.median(vals[1:]))
    return int.from_bytes(np.packbits(vals > med).tobytes(), "big", signed=True)


def phash_to_unsigned(value: int) -> int:
    return value if value >= 0 else value + (1 << 64)


def hamming64(a: int, b: int) -> int:
    return ((a ^ b) & 0xFFFFFFFFFFFFFFFF).bit_count()


def _histogram(rgb: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    hist = cv2.calcHist(
        [hsv],
        [0, 1],
        None,
        [24, 16],
        [0, 180, 0, 256],
    )
    hist = hist.ravel()
    hist -= hist.mean()
    magnitude = float(np.linalg.norm(hist))
    if magnitude:
        hist /= magnitude
    return hist


_TRANSPOSES = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def fingerprint(file: str | FileInfo) -> Fingerprint:
    """Fingerprint a small rendition while retaining the original display dimensions."""
    info = read_file_info(file) if isinstance(file, str) else file
    with open_checked(info) as stream, Image.open(stream) as im:
        w, h = im.size
        orientation = im.getexif().get(274, 1)
        if isinstance(im, TiffImagePlugin.TiffImageFile):
            # Some Pillow versions have already oriented im.size at header read.
            w, h = int(im.tag_v2.get(256, w)), int(im.tag_v2.get(257, h))
        if orientation in (5, 6, 7, 8):
            w, h = h, w
        if im.format == "JPEG":
            im.draft("RGB", (FINGERPRINT_SIDE, FINGERPRINT_SIDE))
        im.load()
        # The TIFF decoder can apply and clear its orientation during load.
        transpose = _TRANSPOSES.get(im.getexif().get(274, 1))
        small = im.convert("RGB")
        small.thumbnail((FINGERPRINT_SIDE, FINGERPRINT_SIDE), Image.Resampling.LANCZOS)
        if transpose is not None:
            small = small.transpose(transpose)
        rgb = np.asarray(small)

    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    thumb = cv2.resize(gray, (THUMB_SIDE, THUMB_SIDE), interpolation=cv2.INTER_AREA)
    return Fingerprint(
        info.path, info.file_size, w, h, _phash64(gray),
        _histogram(rgb), info.mtime_ns, thumb.tobytes(),
    )


def hist_to_json(hist: np.ndarray) -> str:
    return json.dumps(
        hist.tolist(),
        separators=(",", ":"),
    )


def hist_corr(a: np.ndarray, b: np.ndarray) -> float:
    return float(
        cv2.compareHist(
            np.asarray(a, dtype=np.float32),
            np.asarray(b, dtype=np.float32),
            cv2.HISTCMP_CORREL,
        )
    )


def aspect_ratio_close(
    a: Fingerprint,
    b: Fingerprint,
    rel_tol: float,
) -> bool:
    ra = a.width / max(1, a.height)
    rb = b.width / max(1, b.height)
    return abs(ra - rb) <= rel_tol * max(ra, rb)


def _common_size(
    dims_a: tuple[int, int],
    dims_b: tuple[int, int],
    max_side: int,
) -> tuple[int, int]:
    wa, ha = dims_a
    wb, hb = dims_b

    base = min(min(wa, ha), min(wb, hb), max_side)
    ar = ((wa / ha) + (wb / hb)) / 2.0

    if ar >= 1.0:
        h = base
        w = round(h * ar)
    else:
        w = base
        h = round(w / ar)

    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        w = max(1, round(w * scale))
        h = max(1, round(h * scale))

    return max(32, w), max(32, h)


def _resize_common(
    img: np.ndarray,
    size: tuple[int, int],
) -> np.ndarray:
    w, h = size
    ih, iw = img.shape[:2]
    interp = (
        cv2.INTER_AREA
        if w < iw or h < ih
        else cv2.INTER_CUBIC
    )
    return cv2.resize(img, (w, h), interpolation=interp)


def _gray_at_size(rgb: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    if rgb.shape[:2] != size[::-1]:
        rgb = _resize_common(rgb, size)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)


def _verification_image(rgb: np.ndarray, max_side: int) -> _VerificationImage:
    h, w = rgb.shape[:2]
    size = _common_size((w, h), (w, h), max_side)
    return w, h, _gray_at_size(rgb, size)


def _ssim_gray(a: np.ndarray, b: np.ndarray) -> float:
    a32 = a.astype(np.float32)
    b32 = b.astype(np.float32)

    c1 = (0.01 * 255) ** 2
    c2 = (0.03 * 255) ** 2

    mu1 = cv2.GaussianBlur(a32, (11, 11), 1.5)
    mu2 = cv2.GaussianBlur(b32, (11, 11), 1.5)

    mu1_sq = mu1 * mu1
    mu2_sq = mu2 * mu2
    mu12 = mu1 * mu2

    sigma1_sq = cv2.GaussianBlur(a32 * a32, (11, 11), 1.5)
    sigma1_sq -= mu1_sq
    sigma2_sq = cv2.GaussianBlur(b32 * b32, (11, 11), 1.5)
    sigma2_sq -= mu2_sq
    sigma12 = cv2.GaussianBlur(a32 * b32, (11, 11), 1.5)
    sigma12 -= mu12

    del a32, b32, mu1, mu2

    # Reuse moment arrays in-place. This preserves the original float32
    # arithmetic while avoiding several full-frame temporary arrays.
    mu12 *= 2.0
    mu12 += c1
    sigma12 *= 2.0
    sigma12 += c2
    mu12 *= sigma12

    mu1_sq += mu2_sq
    mu1_sq += c1
    sigma1_sq += sigma2_sq
    sigma1_sq += c2
    mu1_sq *= sigma1_sq
    mu1_sq += 1e-12

    mu12 /= mu1_sq
    return float(np.mean(mu12))


def _edge_mismatch(
    a: np.ndarray,
    b: np.ndarray,
    tolerance_px: float,
) -> float:
    ea = cv2.Canny(a, 60, 150, L2gradient=True)
    eb = cv2.Canny(b, 60, 150, L2gradient=True)

    count_a = cv2.countNonZero(ea)
    count_b = cv2.countNonZero(eb)

    if count_a == 0 and count_b == 0:
        return 0.0
    if count_a == 0 or count_b == 0:
        return 1.0

    total = count_a + count_b
    if tolerance_px < 1:
        matched = cv2.countNonZero(cv2.bitwise_and(ea, eb))
        return (total - 2 * matched) / total

    disk, legacy_disk = _edge_disks(tolerance_px)
    unmatched = _unmatched_edges(ea, eb, disk, total)
    if legacy_disk is not None:
        # At fractional tolerances the old chamfer distance can exceed the
        # true distance. Enforce both checks where the new disk could accept
        # additional edge matches.
        unmatched = max(unmatched, _unmatched_edges(ea, eb, legacy_disk, total))
    return unmatched / total


def _unmatched_edges(
    a: np.ndarray, b: np.ndarray, kernel: np.ndarray, total: int,
) -> int:
    near_a = cv2.dilate(a, kernel)
    near_b = cv2.dilate(b, kernel)
    return total - (
        cv2.countNonZero(cv2.bitwise_and(a, near_b))
        + cv2.countNonZero(cv2.bitwise_and(b, near_a))
    )


@lru_cache(maxsize=32)
def _edge_disks(radius: float) -> tuple[np.ndarray, np.ndarray | None]:
    extent = int(radius * 1.1) + 1
    offsets = np.arange(-extent, extent + 1, dtype=np.float64)
    disk = offsets[:, None] ** 2 + offsets ** 2 <= radius ** 2
    # Reproduce the old chamfer geometry once on a tiny impulse image.
    impulse = np.ones(disk.shape, dtype=np.uint8)
    impulse[extent, extent] = 0
    legacy = cv2.distanceTransform(impulse, cv2.DIST_L2, 3) <= radius
    trim = extent - int(radius)
    disk_kernel = disk[trim:-trim, trim:-trim].astype(np.uint8)
    return disk_kernel, legacy.astype(np.uint8) if np.any(disk & ~legacy) else None


def _local_change_fraction(
    a: np.ndarray,
    b: np.ndarray,
    pixel_threshold: int,
    window: int,
) -> float:
    return _local_change_from_diff(cv2.absdiff(a, b), pixel_threshold, window)


def _local_change_from_diff(
    diff: np.ndarray,
    pixel_threshold: int,
    window: int,
) -> float:
    changed = (diff >= pixel_threshold).astype(np.float32)
    del diff
    k = max(3, int(window))
    frac = cv2.boxFilter(
        changed,
        ddepth=-1,
        ksize=(k, k),
        normalize=True,
    )
    return float(frac.max(initial=0.0))


def strict_compare(
    path_a: str,
    path_b: str,
    settings: Settings,
    cache: ImageArrayCache | None = None,
    *,
    early_exit: bool = False,
) -> CompareMetrics:
    """Compare images; early_exit leaves uncomputed rejected metrics as NaN."""
    read_rgb = load_rgb if cache is None else cache.read_rgb
    if cache is not None and cache.max_side == settings.verify_max_side:
        wa, ha, ga = cache.get(path_a)
        wb, hb, gb = cache.get(path_b)
        rgb_a = rgb_b = None
    else:
        rgb_a = read_rgb(path_a)
        rgb_b = read_rgb(path_b)
        ha, wa = rgb_a.shape[:2]
        hb, wb = rgb_b.shape[:2]
        ga = gb = None

    ar_a = wa / ha
    ar_b = wb / hb

    if abs(ar_a - ar_b) > (
        settings.aspect_ratio_rel_tol * max(ar_a, ar_b)
    ):
        return CompareMetrics(
            False,
            0.0,
            255.0,
            1.0,
            1.0,
            "宽高比不同",
        )

    size = _common_size((wa, ha), (wb, hb), settings.verify_max_side)
    # Mixed dimensions can require a different resize. Recreate that gray image
    # from RGB to preserve interpolation and rounding in the strict metrics.
    if ga is None or ga.shape != size[::-1]:
        ga = _gray_at_size(rgb_a if rgb_a is not None else read_rgb(path_a), size)
    if gb is None or gb.shape != size[::-1]:
        gb = _gray_at_size(rgb_b if rgb_b is not None else read_rgb(path_b), size)
    del rgb_a, rgb_b

    ga = cv2.GaussianBlur(ga, (3, 3), 0.55)
    gb = cv2.GaussianBlur(gb, (3, 3), 0.55)

    diff = cv2.absdiff(ga, gb)
    mae = float(np.mean(diff))
    if early_exit and not mae <= settings.final_mae_max:
        return CompareMetrics(False, float("nan"), mae, float("nan"),
                              float("nan"), "MAE threshold failed")
    local = _local_change_from_diff(
        diff, settings.local_diff_pixel_threshold, settings.local_window,
    )
    del diff
    if early_exit and not local <= settings.local_change_frac_max:
        return CompareMetrics(False, float("nan"), mae, float("nan"),
                              local, "Local change threshold failed")
    ssim = _ssim_gray(ga, gb)
    if early_exit and not ssim >= settings.final_ssim_min:
        return CompareMetrics(False, ssim, mae, float("nan"),
                              local, "SSIM threshold failed")
    edge = _edge_mismatch(
        ga,
        gb,
        settings.edge_tolerance_px,
    )

    same = (
        ssim >= settings.final_ssim_min
        and mae <= settings.final_mae_max
        and edge <= settings.edge_mismatch_max
        and local <= settings.local_change_frac_max
    )

    if same:
        reason = "通过全部严格指标"
    else:
        reason = (
            f"未通过: SSIM={ssim:.6f}, "
            f"MAE={mae:.3f}, "
            f"edge={edge:.4f}, "
            f"local={local:.4f}"
        )

    return CompareMetrics(
        same,
        ssim,
        mae,
        edge,
        local,
        reason,
    )
