"""Frequency-domain analysis using Welch's method.

Produces:
- Energy per frequency band in dB (relative to full scale).
- Notable spectral peaks as (frequency_hz, prominence_db) tuples.

Peaks are detected as bins that exceed a smoothed-neighborhood estimate by
at least ``PEAK_PROMINENCE_DB``. This gives us specific frequencies to cite
in the natural-language report ("a buildup around 480 Hz").

Multi-channel input is transformed channel by channel and the power
spectra are averaged. A mono mixdown before the transform would cancel
out-of-phase content, so wide material would read too quiet and tones
that are opposed between left and right would go missing.
"""

from __future__ import annotations

import math

import numpy as np

from nonvisualaudio.analysis.result import BandEnergies, SpectralPeak, SpectrumMetrics

BAND_EDGES: tuple[tuple[str, float, float], ...] = (
    ("sub", 20.0, 80.0),
    ("bass", 80.0, 250.0),
    ("low_mid", 250.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("presence", 2000.0, 6000.0),
    ("air", 6000.0, 20000.0),
)

# Internal refinements of the public bands above. They feed the
# speech-aware report interpretation only and are never reported as
# bands of their own.
SUBBAND_EDGES: tuple[tuple[str, float, float], ...] = (
    ("bass_low", 80.0, 150.0),
    ("bass_high", 150.0, 250.0),
    ("air_low", 6000.0, 10000.0),
    ("air_high", 10000.0, 20000.0),
)

PEAK_PROMINENCE_DB = 4.0
# Reference smoothing spans ~1/3 octave on a log-frequency axis; at the bottom
# of the analysis range that means roughly ±5 bins, at the top many more.
SMOOTHING_OCTAVE_FRACTION = 1.0 / 3.0
# Lower limit for peak reporting. Real low-frequency issues (rumble around
# 40 Hz, AC hum at 50/60 Hz) must still surface — the phantom "always 43 Hz"
# bug was caused by zero-padded mean smoothing at the FFT edge, which is
# already fixed by the log-frequency median reference below.
PEAK_FREQ_LOW_HZ = 40.0
PEAK_FREQ_HIGH_HZ = 8000.0
# Minimum spacing between two reported peaks, in octaves. Peaks closer than
# this to a stronger one are suppressed so we don't list three variants of the
# same resonance.
PEAK_MIN_SEPARATION_OCTAVES = 1.0 / 3.0
# Upper bound on how many peaks we ever report, to keep the natural-language
# report readable. This is NOT a default — if only two peaks clear the
# prominence threshold, only two are reported.
MAX_REPORTED_PEAKS = 6
SILENCE_FLOOR_DB = -120.0


def _band_energy_db(freqs: np.ndarray, psd: np.ndarray, f_low: float, f_high: float) -> float:
    mask = (freqs >= f_low) & (freqs < f_high)
    if not np.any(mask):
        return SILENCE_FLOOR_DB
    # Integrate PSD across the band, then convert to dB.
    # np.trapezoid was np.trapz before NumPy 2.0.
    _trapz = getattr(np, "trapezoid", getattr(np, "trapz", None))
    energy = float(_trapz(psd[mask], freqs[mask]))
    if energy <= 0.0 or not math.isfinite(energy):
        return SILENCE_FLOOR_DB
    # Reference energy: total in-band across 20 Hz – Nyquist, so dB is
    # relative to full-spectrum energy. This gives comparable numbers across
    # files regardless of level.
    total_mask = (freqs >= 20.0) & (freqs <= freqs[-1])
    total = float(_trapz(psd[total_mask], freqs[total_mask]))
    if total <= 0.0:
        return SILENCE_FLOOR_DB
    return 10.0 * math.log10(energy / total)


def _log_frequency_reference(freqs: np.ndarray, psd_db: np.ndarray) -> np.ndarray:
    """Estimate the local spectral baseline on a log-frequency axis.

    For each bin i above the analysis floor, take the median of all bins
    within ±SMOOTHING_OCTAVE_FRACTION octaves. Median (not mean) keeps narrow
    peaks from contaminating their own reference, so a real resonance shows
    up with the full excess we want to detect.
    """
    ref = np.copy(psd_db)
    # Everything below PEAK_FREQ_LOW_HZ stays at its own psd_db — we don't
    # evaluate peaks there anyway, and using it as context would be fine.
    lo_factor = 2.0 ** (-SMOOTHING_OCTAVE_FRACTION)
    hi_factor = 2.0 ** (+SMOOTHING_OCTAVE_FRACTION)
    for i in range(len(freqs)):
        f = freqs[i]
        if f <= 0.0:
            continue
        # Window in Hz, converted to the bin range via searchsorted.
        lo = f * lo_factor
        hi = f * hi_factor
        start = int(np.searchsorted(freqs, lo, side="left"))
        end = int(np.searchsorted(freqs, hi, side="right"))
        if end - start < 3:
            start = max(0, i - 1)
            end = min(len(freqs), i + 2)
        ref[i] = np.median(psd_db[start:end])
    return ref


def _local_maxima_indices(values: np.ndarray) -> np.ndarray:
    """Return scipy-compatible midpoint indices for one-dimensional maxima."""
    peaks: list[int] = []
    index = 1
    last_index = values.size - 1
    while index < last_index:
        if values[index - 1] < values[index]:
            next_index = index + 1
            while (
                next_index < last_index
                and values[next_index] == values[index]
            ):
                next_index += 1
            if values[next_index] < values[index]:
                # scipy reports the rounded-down midpoint of a flat peak. This
                # intentional bias for even plateaus must not be "corrected".
                peaks.append((index + next_index - 1) // 2)
            index = next_index
        else:
            index += 1
    return np.asarray(peaks, dtype=np.intp)


def _filter_peak_distance(
    peak_indices: np.ndarray,
    values: np.ndarray,
    minimum_distance: int,
) -> np.ndarray:
    """Keep higher peaks when scipy-compatible distance zones overlap."""
    keep = np.ones(peak_indices.size, dtype=np.bool_)
    priority_order = np.argsort(values[peak_indices])
    for position in priority_order[::-1]:
        if not keep[position]:
            continue
        # scipy removes neighbours only when the distance is strictly smaller;
        # peaks exactly at the requested distance must both survive.
        keep &= np.abs(peak_indices - peak_indices[position]) >= minimum_distance
        keep[position] = True
    return peak_indices[keep]


def _find_peaks_db(freqs: np.ndarray, psd: np.ndarray) -> tuple[SpectralPeak, ...]:
    # Work in dB so prominence thresholds are perceptually reasonable.
    psd_safe = np.where(psd > 0.0, psd, 1e-20)
    psd_db = 10.0 * np.log10(psd_safe)
    reference = _log_frequency_reference(freqs, psd_db)
    excess = psd_db - reference

    in_range_mask = (freqs >= PEAK_FREQ_LOW_HZ) & (freqs <= PEAK_FREQ_HIGH_HZ)

    # `distance` is in bins; pick enough to span ~1/6 octave near the low end
    # of the analysis range.
    bin_width = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 1.0
    min_distance_bins = max(
        2,
        int(round((PEAK_FREQ_LOW_HZ * (2.0 ** (1.0 / 6.0) - 1.0)) / bin_width)),
    )
    peak_idx = _local_maxima_indices(excess)
    peak_idx = peak_idx[excess[peak_idx] >= PEAK_PROMINENCE_DB]
    peak_idx = _filter_peak_distance(
        peak_idx,
        excess,
        min_distance_bins,
    )
    peak_idx = peak_idx[in_range_mask[peak_idx]]
    if peak_idx.size == 0:
        return ()

    # Sort candidates by prominence (strongest first), then apply a
    # 1/3-octave exclusion zone around each kept peak. This prevents two
    # bins of the same resonance from both being reported.
    ordered = sorted(
        ((float(freqs[i]), float(excess[i])) for i in peak_idx),
        key=lambda fe: fe[1],
        reverse=True,
    )
    sep = 2.0 ** PEAK_MIN_SEPARATION_OCTAVES
    kept: list[tuple[float, float]] = []
    for freq, prom in ordered:
        if all(
            (max(freq, kf) / min(freq, kf)) >= sep for kf, _ in kept
        ):
            kept.append((freq, prom))
        if len(kept) >= MAX_REPORTED_PEAKS:
            break

    return tuple(
        SpectralPeak(
            frequency_hz=round(freq, 1),
            prominence_db=round(prom, 2),
        )
        for freq, prom in kept
    )


def compute_spectrum(samples: np.ndarray, sample_rate: int) -> SpectrumMetrics:
    """Measure mono ``(n,)`` or multi-channel ``(n, channels)`` samples."""
    if samples.size == 0 or sample_rate <= 0:
        return _silent_spectrum()

    nperseg = min(4096, samples.shape[0])
    freqs, psd = _channel_mean_psd(
        samples.astype(np.float64, copy=False), sample_rate, nperseg
    )

    return _spectrum_from_psd(freqs, psd)


# --------------------------------------------------------------------------- #
# Streaming variant — Phase 1 of the end-to-end RAM rewrite.
# --------------------------------------------------------------------------- #


# Welch parameters shared by the batch and streaming paths.
_STREAMER_NPERSEG = 4096
_STREAMER_NOVERLAP = _STREAMER_NPERSEG // 2  # 50 % overlap = matches batch
_STREAMER_HOP = _STREAMER_NPERSEG - _STREAMER_NOVERLAP


def _periodic_hann_window(length: int) -> np.ndarray:
    """Return scipy's fftbins=True Hann window bit-for-bit."""
    if length == 1:
        return np.ones(1, dtype=np.float64)
    # np.hanning is symmetric, and the shorter 0.5 - 0.5*cos formula
    # rounds differently. Keep scipy's general-cosine construction so
    # replacing get_window does not change the raw PSD.
    angles = np.linspace(-np.pi, np.pi, length + 1)
    window = np.zeros(length + 1)
    for harmonic, coefficient in enumerate((0.5, 0.5)):
        window += coefficient * np.cos(harmonic * angles)
    return window[:-1]


def _welch_psd(
    samples: np.ndarray, sample_rate: int, nperseg: int
) -> tuple[np.ndarray, np.ndarray]:
    """Return the one-sided mean Welch PSD used by both spectrum paths."""
    window = _periodic_hann_window(nperseg)
    normalizer = float(sample_rate) * float(np.sum(window * window))
    noverlap = nperseg // 2
    hop = nperseg - noverlap
    n_freqs = nperseg // 2 + 1
    psd_sum = np.zeros(n_freqs, dtype=np.float64)
    n_segments = 0

    for start in range(0, samples.size - nperseg + 1, hop):
        segment = samples[start : start + nperseg]
        windowed = segment * window
        # NumPy's FFT backend surfaces extra backend-specific warnings for
        # non-finite inputs that scipy's pocketfft kept internal. Suppress
        # only that backend call; windowing and power overflow stay visible.
        with np.errstate(invalid="ignore", over="ignore"):
            transformed = np.fft.rfft(windowed)
        if np.all(np.isfinite(segment)):
            segment_psd = (transformed * np.conj(transformed)).real
        else:
            # scipy kept invalid complex-power warnings inside its backend
            # for non-finite input while returning these same Inf/NaN bins.
            with np.errstate(invalid="ignore", over="ignore"):
                segment_psd = (transformed * np.conj(transformed)).real
        if nperseg % 2:
            segment_psd[1:] *= 2.0
        else:
            segment_psd[1:-1] *= 2.0
        segment_psd /= normalizer
        psd_sum += segment_psd
        n_segments += 1

    psd = psd_sum / n_segments
    freqs = np.fft.rfftfreq(nperseg, d=1.0 / sample_rate)
    return freqs, psd


def _channel_mean_psd(
    samples: np.ndarray, sample_rate: int, nperseg: int
) -> tuple[np.ndarray, np.ndarray]:
    """Return the Welch PSD averaged over the channels of ``samples``."""
    frames = samples.reshape(samples.shape[0], -1)
    channels = frames.shape[1]
    psd_sum = np.zeros(nperseg // 2 + 1, dtype=np.float64)
    for channel in range(channels):
        freqs, psd = _welch_psd(frames[:, channel], sample_rate, nperseg)
        psd_sum += psd
    return freqs, psd_sum / channels


def _silent_spectrum() -> SpectrumMetrics:
    """The result returned for empty input or invalid sample rates."""
    return SpectrumMetrics(
        bands=BandEnergies(
            sub_db=SILENCE_FLOOR_DB,
            bass_db=SILENCE_FLOOR_DB,
            low_mid_db=SILENCE_FLOOR_DB,
            mid_db=SILENCE_FLOOR_DB,
            presence_db=SILENCE_FLOOR_DB,
            air_db=SILENCE_FLOOR_DB,
            bass_low_db=SILENCE_FLOOR_DB,
            bass_high_db=SILENCE_FLOOR_DB,
            air_low_db=SILENCE_FLOOR_DB,
            air_high_db=SILENCE_FLOOR_DB,
        ),
        peaks=(),
    )


def _spectrum_from_psd(
    freqs: np.ndarray, psd: np.ndarray
) -> SpectrumMetrics:
    """Final post-processing — bands + peaks — shared by both paths."""
    band_values: dict[str, float] = {}
    for name, lo, hi in BAND_EDGES + SUBBAND_EDGES:
        hi_clamped = min(hi, float(freqs[-1]))
        band_values[name] = round(_band_energy_db(freqs, psd, lo, hi_clamped), 2)
    bands = BandEnergies(
        sub_db=band_values["sub"],
        bass_db=band_values["bass"],
        low_mid_db=band_values["low_mid"],
        mid_db=band_values["mid"],
        presence_db=band_values["presence"],
        air_db=band_values["air"],
        bass_low_db=band_values["bass_low"],
        bass_high_db=band_values["bass_high"],
        air_low_db=band_values["air_low"],
        air_high_db=band_values["air_high"],
    )
    peaks = _find_peaks_db(freqs, psd)
    return SpectrumMetrics(bands=bands, peaks=peaks)


class SpectrumStreamer:
    """Streaming Welch implementation, output-equivalent to compute_spectrum.

    Welch's method is intrinsically a streaming algorithm: the input is
    cut into overlapping windowed segments, each segment's |FFT|² is
    accumulated, and the average PSD comes out at the end. The batch
    ``compute_spectrum`` above runs the local Welch helper on the full
    mono buffer, which materialises a float64 copy of the whole input
    (~12 GB on a 9-hour mono recording at 48 kHz). This streamer keeps
    only:

      - the running PSD sum (``nperseg/2 + 1`` float64 bins ≈ 16 kB), and
      - a carry of at most ``nperseg - hop`` samples (≈ 16 kB) so
        segment boundaries straddling a chunk are reconstructed
        correctly.

    The segmentation pattern is identical to Welch's method — segments
    at offsets 0, hop, 2·hop, … — and matches the local batch path.
    Tests pin the raw PSD against the former scipy implementation and
    the displayed metrics against the immutable analysis corpus.

    The sub-segment fallback (input shorter than 4096 samples) mirrors
    the batch path's ``nperseg = samples.size`` branch by calling
    the local Welch helper on the accumulated tail once at finalize time.
    The buffer is by definition small there, so RAM is not a concern.
    """

    def __init__(self, sample_rate: int, channels: int = 1) -> None:
        self.sample_rate = sample_rate
        self._channels = channels
        self._nperseg = _STREAMER_NPERSEG
        self._hop = _STREAMER_HOP
        self._window = _periodic_hann_window(self._nperseg)
        self._rfft = np.fft.rfft
        # Density-scaling normaliser. scipy.welch with
        # ``scaling="density"`` divides each segment's |FFT|² by
        # ``fs * sum(window²)``; we match that exactly. The channel count
        # is folded in so ``_psd_sum`` is already a mean over the channels.
        self._win_norm = (
            float(sample_rate)
            * float(np.sum(self._window * self._window))
            * channels
            if sample_rate > 0
            else 1.0
        )
        n_freqs = self._nperseg // 2 + 1
        self._psd_sum = np.zeros(n_freqs, dtype=np.float64)
        self._n_segments = 0
        # Unprocessed tail of the input stream, kept in float64 so the
        # next feed can window it without re-promotion.
        self._carry = np.zeros((0, channels), dtype=np.float64)
        self._total_samples = 0
        # When we never see a full segment, the entire input lives here
        # and ``finalize`` runs the small-input fallback on it.
        self._sub_segment_chunks: list[np.ndarray] = []
        self._got_full_segment = False

    def feed(self, chunk: np.ndarray) -> None:
        """Consume one PCM chunk of shape ``(n, channels)``.

        Mono streamers also take ``(n,)``. Any other shape raises
        ``ValueError`` because it would mix up the channels.
        """
        if chunk.size == 0:
            return
        if (chunk.shape[1] if chunk.ndim == 2 else 1) != self._channels:
            raise ValueError("chunk does not match the channel count")
        chunk = chunk.reshape(-1, self._channels)
        if self.sample_rate <= 0:
            # Match compute_spectrum, which returns the silent sentinel
            # for invalid sample rates.
            self._total_samples += chunk.shape[0]
            return
        x_f64 = chunk.astype(np.float64, copy=False)
        self._total_samples += x_f64.shape[0]

        if not self._got_full_segment:
            # Hold a copy so the caller's chunk memory can be freed.
            self._sub_segment_chunks.append(np.ascontiguousarray(x_f64))

        # Stitch carry + new samples into one float64 working buffer,
        # then process whole segments at offsets 0, hop, 2·hop, …
        # exactly like scipy.signal.welch does internally.
        if self._carry.size:
            buf = np.concatenate([self._carry, x_f64])
        else:
            buf = x_f64
        start = 0
        n_samples = buf.shape[0]
        while start + self._nperseg <= n_samples:
            for channel in range(self._channels):
                seg = buf[start:start + self._nperseg, channel] * self._window
                X = self._rfft(seg)
                psd = (X * np.conj(X)).real
                # One-sided correction: scipy.welch doubles all bins except
                # DC (0) and Nyquist (last) when ``return_onesided=True``.
                if psd.size >= 3:
                    psd[1:-1] *= 2.0
                psd /= self._win_norm
                self._psd_sum += psd
            self._n_segments += 1
            start += self._hop

        if self._n_segments > 0 and not self._got_full_segment:
            # First whole segment produced — drop the sub-segment buffer.
            self._got_full_segment = True
            self._sub_segment_chunks = []

        # Save the unprocessed tail — at most ``nperseg - hop`` samples
        # behind a complete segment, plus whatever didn't fit at all.
        if start >= n_samples:
            self._carry = np.zeros((0, self._channels), dtype=np.float64)
        else:
            self._carry = buf[start:].copy()

    def finalize(self) -> SpectrumMetrics:
        """Return the spectral metrics for everything fed so far."""
        if self._total_samples == 0 or self.sample_rate <= 0:
            return _silent_spectrum()

        if self._n_segments == 0:
            # Sub-nperseg input: replicate the batch path exactly.
            # ``compute_spectrum`` uses the frame count as ``nperseg`` and
            # runs Welch on the whole buffer in one shot. The buffer is
            # tiny (< 4096 samples) so memory is not a concern.
            if not self._sub_segment_chunks:
                return _silent_spectrum()
            samples = (
                self._sub_segment_chunks[0]
                if len(self._sub_segment_chunks) == 1
                else np.concatenate(self._sub_segment_chunks)
            )
            if samples.size == 0:
                return _silent_spectrum()
            freqs, psd = _channel_mean_psd(
                samples, self.sample_rate, samples.shape[0]
            )
            return _spectrum_from_psd(freqs, psd)

        # Average across all segments seen so far. scipy.welch divides
        # by the segment count too (default ``average='mean'``).
        psd = self._psd_sum / self._n_segments
        # rfftfreq is in numpy — same bin layout scipy.welch reports.
        freqs = np.fft.rfftfreq(self._nperseg, d=1.0 / self.sample_rate)
        return _spectrum_from_psd(freqs, psd)
