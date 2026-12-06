"""Generate rejection-only candidates in verification-friendly order."""

from __future__ import annotations

import threading
from collections.abc import Iterator

import numpy as np

from .config import Settings
from .imaging import THUMB_SIDE, Fingerprint, phash_to_unsigned

_WINDOW_BLOCK = 512
_POPCOUNT = np.array([value.bit_count() for value in range(256)], dtype=np.uint8)
_BITWISE_COUNT = getattr(np, "bitwise_count", None)
_CORRELATION_ROUNDING = 1e-6


def _hamming(values: np.ndarray, target: np.uint64) -> np.ndarray:
    xor = values ^ target
    if _BITWISE_COUNT is not None:
        return _BITWISE_COUNT(xor)
    return _POPCOUNT[xor.view(np.uint8).reshape(-1, 8)].sum(axis=1)


def candidate_rows(
    images: list[Fingerprint],
    settings: Settings,
    stop: threading.Event,
) -> Iterator[tuple[int, np.ndarray]]:
    """Yield candidate neighbors for each index of the aspect-sorted images."""
    if not images or stop.is_set():
        return
    ratios = np.array([fp.width / fp.height for fp in images])
    hashes = np.array([phash_to_unsigned(fp.phash) for fp in images], dtype=np.uint64)
    histograms = np.stack([fp.hist for fp in images])
    empty_hist = ~np.any(histograms, axis=1)
    thumbs = np.frombuffer(b"".join(fp.thumb64 for fp in images), dtype=np.uint8)
    thumbs = thumbs.reshape(len(images), THUMB_SIDE**2).astype(np.int16)
    thumb_threshold = max(settings.final_mae_max * 3.5, 12.0) * (THUMB_SIDE**2)

    right = 0
    for left, ratio in enumerate(ratios):
        if stop.is_set():
            return
        right = max(right, left + 1)
        while right < len(images):
            if ratios[right] - ratio > settings.aspect_ratio_rel_tol * ratios[right]:
                break
            right += 1

        # Bounded blocks keep the histogram and thumbnail temporaries small
        # even for a library whose images all have the same aspect ratio.
        for start in range(left + 1, right, _WINDOW_BLOCK):
            if stop.is_set():
                return
            end = min(right, start + _WINDOW_BLOCK)
            distances = _hamming(hashes[start:end], hashes[left])
            hits = (
                np.flatnonzero(distances <= settings.candidate_phash_distance) + start
            )
            if not hits.size:
                continue

            correlation = histograms[hits] @ histograms[left]
            # OpenCV HISTCMP_CORREL returns 1 for either constant histogram.
            correlation[empty_hist[hits] | empty_hist[left]] = 1.0
            hits = hits[
                correlation >= settings.candidate_hist_corr_min - _CORRELATION_ROUNDING
            ]
            if not hits.size:
                continue

            distance = np.abs(thumbs[hits] - thumbs[left]).sum(axis=1, dtype=np.int32)
            yield left, hits[distance <= thumb_threshold]
        yield left, np.empty(0, dtype=np.intp)
