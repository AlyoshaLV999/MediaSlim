"""Bounded, streaming audio summaries for the comparison timeline.

FFmpeg decodes both files to the same mono PCM format. Bands show absolute
signal energy (dBFS), so lossy codec phase shifts do not produce false waveform
subtraction artifacts. The heatmap is descriptive, not a perceptual score.
"""

import bisect
import logging
import math
import subprocess
import sys
import threading
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from transcode.audio.core import probe_audio


LOG = logging.getLogger(__name__)
SAMPLE_RATE = 32000
FRAME_SAMPLES = 1024
MAX_BINS = 4096
WAVE_SAMPLES = 64
MAX_WAVE_BINS = 8192
# Log frequency axis, with enough resolution to show harmonics at useful zoom levels.
BANDS_HZ = (0,) + tuple(40 * (SAMPLE_RATE / 2 / 40) ** (index / 63)
                        for index in range(64))
BAND_COUNT = len(BANDS_HZ) - 1
MIN_DB = -80.0
_WINDOW = tuple(0.5 - 0.5 * math.cos(2 * math.pi * i / (FRAME_SAMPLES - 1))
                for i in range(FRAME_SAMPLES))
_FREQUENCY_BANDS = tuple(
    next((band for band in range(BAND_COUNT)
          if BANDS_HZ[band] <= i * SAMPLE_RATE / FRAME_SAMPLES < BANDS_HZ[band + 1]), -1)
    for i in range(FRAME_SAMPLES // 2 + 1)
)
_NEAREST_FFT_BIN = tuple(
    min(FRAME_SAMPLES // 2,
        round(((BANDS_HZ[band] + BANDS_HZ[band + 1]) / 2)
              * FRAME_SAMPLES / SAMPLE_RATE))
    for band in range(BAND_COUNT)
)


@dataclass(frozen=True)
class AudioBin:
    """One bounded time slice of mono amplitude and sampled spectral energy."""

    start: float
    end: float
    peak: float
    rms: float
    bands: tuple[float, ...]
    minimum: float = 0.0
    maximum: float = 0.0


@dataclass(frozen=True)
class WaveformBin:
    """Signed extrema from a short PCM window for a zoomable waveform."""

    start: float
    end: float
    minimum: float
    maximum: float


@dataclass(frozen=True)
class AudioAnalysis:
    """Decoded timeline summary with bounded spectral and waveform resolutions."""

    duration: float
    bins: tuple[AudioBin, ...]
    waveform: tuple[WaveformBin, ...] = ()


class AnalysisCancelled(Exception):
    """The user replaced or closed the active comparison."""


class AudioAnalyzer:
    """Own FFmpeg processes so a superseded analysis can end promptly."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            process = self._process
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    def analyze(self, path: Path, progress: Callable[[float], None] | None = None,
                start_seconds: float = 0.0,
                duration_seconds: float | None = None) -> AudioAnalysis:
        """Stream a file through FFmpeg, coarsening bins when duration is unknown.

        :raises AnalysisCancelled: if a new comparison replaces this one.
        :raises RuntimeError: if FFmpeg cannot decode the file or no audio exists.
        """
        if self._cancelled.is_set():
            raise AnalysisCancelled()
        expected = probe_audio(path, timeout=8).duration_seconds
        if self._cancelled.is_set():
            raise AnalysisCancelled()
        if not math.isfinite(start_seconds) or start_seconds < 0:
            raise ValueError("分析起点必须是非负有限秒数")
        if duration_seconds is not None and (not math.isfinite(duration_seconds) or duration_seconds <= 0):
            raise ValueError("分析窗口必须为正的有限秒数")
        estimated_length = (duration_seconds if duration_seconds is not None else
                            max(0.0, (expected or 0) - start_seconds))
        stride = max(1, math.ceil(estimated_length * SAMPLE_RATE /
                                   (FRAME_SAMPLES * MAX_BINS)))
        command = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                   ]
        if start_seconds:
            command.extend(["-ss", f"{start_seconds:.6f}"])
        command.extend(["-i", str(path)])
        if duration_seconds is not None:
            command.extend(["-t", f"{duration_seconds:.6f}"])
        command.extend(["-map", "0:a:0", "-vn", "-ac", "1",
                   "-ar", str(SAMPLE_RATE), "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"])
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as error:
            raise RuntimeError(f"无法启动 FFmpeg：{error}") from error
        with self._lock:
            self._process = process
            if self._cancelled.is_set():
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        bins: list[AudioBin] = []
        waveform: list[WaveformBin] = []
        wave_stride = max(1, math.ceil(estimated_length * SAMPLE_RATE /
                                       (WAVE_SAMPLES * MAX_WAVE_BINS)))
        wave_index = 0
        wave_min, wave_max = 1.0, -1.0
        frame_index = 0
        peak = energy = 0.0
        minimum, maximum = 1.0, -1.0
        count = 0
        band_levels = [MIN_DB] * BAND_COUNT
        leftover = b""
        try:
            assert process.stdout is not None
            while True:
                if self._cancelled.is_set():
                    raise AnalysisCancelled()
                chunk = process.stdout.read(65536)
                if not chunk and not leftover:
                    break
                data = leftover + chunk
                usable = len(data) // (2 * FRAME_SAMPLES) * (2 * FRAME_SAMPLES)
                leftover = data[usable:]
                for offset in range(0, usable, 2 * FRAME_SAMPLES):
                    samples = array('h')
                    samples.frombytes(data[offset:offset + 2 * FRAME_SAMPLES])
                    if samples.itemsize != 2:
                        raise RuntimeError("系统不支持 16 位 PCM 分析")
                    if sys.byteorder != "little":
                        samples.byteswap()
                    for first in range(0, len(samples), WAVE_SAMPLES):
                        fragment = samples[first:first + WAVE_SAMPLES]
                        wave_min = min(wave_min, min(fragment) / 32768)
                        wave_max = max(wave_max, max(fragment) / 32768)
                        wave_index += 1
                        if wave_index % wave_stride == 0:
                            waveform.append(WaveformBin(
                                start_seconds + (wave_index - wave_stride) * WAVE_SAMPLES / SAMPLE_RATE,
                                start_seconds + wave_index * WAVE_SAMPLES / SAMPLE_RATE,
                                wave_min, wave_max))
                            wave_min, wave_max = 1.0, -1.0
                            if len(waveform) >= MAX_WAVE_BINS:
                                waveform = _coarsen_waveform(waveform)
                                wave_stride *= 2
                    peak = max(peak, max(abs(value) for value in samples) / 32768)
                    minimum = min(minimum, min(samples) / 32768)
                    maximum = max(maximum, max(samples) / 32768)
                    energy += sum(value * value for value in samples) / (32768.0 ** 2)
                    count += len(samples)
                    if frame_index % max(1, stride // 2) == 0:
                        spectrum = _spectrum(samples)
                        band_levels = [max(old, new) for old, new in zip(band_levels, spectrum)]
                    frame_index += 1
                    if frame_index % stride == 0:
                        bins.append(AudioBin(start_seconds + (frame_index - stride) * FRAME_SAMPLES / SAMPLE_RATE,
                                             start_seconds + frame_index * FRAME_SAMPLES / SAMPLE_RATE,
                                             peak, math.sqrt(energy / count), tuple(band_levels),
                                             minimum, maximum))
                        peak = energy = 0.0
                        minimum, maximum = 1.0, -1.0
                        count = 0
                        band_levels = [MIN_DB] * BAND_COUNT
                        if len(bins) >= MAX_BINS:
                            bins = _coarsen(bins)
                            stride *= 2
                        if progress and frame_index % 128 < stride:
                            progress(frame_index * FRAME_SAMPLES / SAMPLE_RATE)
                if not chunk:
                    break
            if leftover:
                samples = array('h')
                samples.frombytes(leftover[:len(leftover) - len(leftover) % 2])
                if sys.byteorder != "little":
                    samples.byteswap()
                if samples:
                    for first in range(0, len(samples), WAVE_SAMPLES):
                        fragment = samples[first:first + WAVE_SAMPLES]
                        wave_min = min(wave_min, min(fragment) / 32768)
                        wave_max = max(wave_max, max(fragment) / 32768)
                        wave_index += 1
                    peak = max(peak, max(abs(value) for value in samples) / 32768)
                    minimum = min(minimum, min(samples) / 32768)
                    maximum = max(maximum, max(samples) / 32768)
                    energy += sum(value * value for value in samples) / (32768.0 ** 2)
                    count += len(samples)
            if count:
                start = bins[-1].end if bins else start_seconds
                end = start_seconds + frame_index * FRAME_SAMPLES / SAMPLE_RATE + len(leftover) // 2 / SAMPLE_RATE
                bins.append(AudioBin(start, end, peak, math.sqrt(energy / count),
                                     tuple(band_levels), minimum, maximum))
            if wave_min <= wave_max:
                wave_start = waveform[-1].end if waveform else start_seconds
                wave_end = start_seconds + (frame_index * FRAME_SAMPLES + len(leftover) // 2) / SAMPLE_RATE
                waveform.append(WaveformBin(wave_start, wave_end, wave_min, wave_max))
            code = process.wait()
            if self._cancelled.is_set():
                raise AnalysisCancelled()
            if code != 0 or not bins:
                raise RuntimeError(f"无法解码音轨（FFmpeg 退出码 {code}，或音轨为空）")
            return AudioAnalysis(bins[-1].end, tuple(bins), tuple(waveform))
        finally:
            with self._lock:
                if self._process is process:
                    self._process = None
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            process.wait()
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()


def _coarsen(bins: list[AudioBin]) -> list[AudioBin]:
    merged: list[AudioBin] = []
    for index in range(0, len(bins), 2):
        first = bins[index]
        if index + 1 == len(bins):
            merged.append(first)
            break
        second = bins[index + 1]
        first_length, second_length = first.end - first.start, second.end - second.start
        duration = first_length + second_length
        merged.append(AudioBin(first.start, second.end, max(first.peak, second.peak),
                               math.sqrt((first.rms ** 2 * first_length + second.rms ** 2 * second_length)
                                         / duration),
                               tuple(max(a, b) for a, b in zip(first.bands, second.bands)),
                               min(first.minimum, second.minimum),
                               max(first.maximum, second.maximum)))
    return merged


def _coarsen_waveform(bins: list[WaveformBin]) -> list[WaveformBin]:
    merged = []
    for index in range(0, len(bins), 2):
        first = bins[index]
        if index + 1 == len(bins):
            merged.append(first)
            break
        second = bins[index + 1]
        merged.append(WaveformBin(first.start, second.end,
                                  min(first.minimum, second.minimum),
                                  max(first.maximum, second.maximum)))
    return merged


def spectral_difference(source: AudioAnalysis, output: AudioAnalysis) -> AudioAnalysis:
    """Compare aligned absolute dBFS bands over the overlapping timeline.

    The nearest output time bin is used; outside the shorter file there is no
    valid comparison. This avoids subtracting phase-shifted PCM samples.
    """
    centers = [(item.start + item.end) / 2 for item in output.bins]
    overlap = min(source.duration, output.duration)
    differences: list[AudioBin] = []
    for item in source.bins:
        center = (item.start + item.end) / 2
        if center >= overlap or not centers:
            break
        insertion = bisect.bisect_left(centers, center)
        candidate = min((max(0, insertion - 1), min(insertion, len(centers) - 1)),
                        key=lambda index: abs(centers[index] - center))
        other = output.bins[candidate]
        differences.append(AudioBin(item.start, min(item.end, overlap), 0.0, 0.0,
                                    tuple(abs(left - right)
                                          for left, right in zip(item.bands, other.bands))))
    return AudioAnalysis(overlap, tuple(differences))


def _spectrum(samples: array) -> tuple[float, ...]:
    """Apply a Hann window and a radix-2 FFT to one normalized PCM frame."""
    values = [complex(value * window / 32768.0) for value, window in zip(samples, _WINDOW)]
    size = len(values)
    if size != FRAME_SAMPLES:
        return (MIN_DB,) * BAND_COUNT
    reverse = 0
    for index in range(1, size):
        bit = size >> 1
        while reverse & bit:
            reverse ^= bit
            bit >>= 1
        reverse ^= bit
        if index < reverse:
            values[index], values[reverse] = values[reverse], values[index]
    width = 2
    while width <= size:
        root = complex(math.cos(-2 * math.pi / width), math.sin(-2 * math.pi / width))
        for start in range(0, size, width):
            phase = 1 + 0j
            for offset in range(width // 2):
                left = values[start + offset]
                right = phase * values[start + offset + width // 2]
                values[start + offset] = left + right
                values[start + offset + width // 2] = left - right
                phase *= root
        width *= 2
    bands = [MIN_DB] * BAND_COUNT
    seen = [False] * BAND_COUNT
    for index, band in enumerate(_FREQUENCY_BANDS):
        if band >= 0:
            level = 20 * math.log10(max(1e-8, abs(values[index]) * 4 / size))
            bands[band] = max(bands[band], min(0.0, level))
            seen[band] = True
    # Several low log bands are narrower than one FFT frequency step. Reuse
    # the nearest measured bin instead of rendering unsupported bands as silence.
    for band, observed in enumerate(seen):
        if not observed:
            level = 20 * math.log10(max(1e-8, abs(values[_NEAREST_FFT_BIN[band]]) * 4 / size))
            bands[band] = min(0.0, level)
    return tuple(bands)
