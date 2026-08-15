"""Differential checks against the pinned scipy development reference.

These tests intentionally import scipy directly. Phase 5 removes scipy from
the runtime and bundle, but developers retain the exact pin so every local
replacement continues to be checked against the original implementation.
"""

from __future__ import annotations

import warnings

import numpy as np
import pytest


scipy = pytest.importorskip(
    "scipy", reason="scipy is an optional developer reference after phase 5"
)
from scipy import fft as scipy_fft
from scipy import signal

from nonvisualaudio.analysis.result import SpectralPeak
from nonvisualaudio.analysis.spectrum import (
    MAX_REPORTED_PEAKS,
    PEAK_FREQ_HIGH_HZ,
    PEAK_FREQ_LOW_HZ,
    PEAK_MIN_SEPARATION_OCTAVES,
    PEAK_PROMINENCE_DB,
    SpectrumStreamer,
    _filter_peak_distance,
    _find_peaks_db,
    _local_maxima_indices,
    _log_frequency_reference,
    _periodic_hann_window,
    _spectrum_from_psd,
    _welch_psd,
)


SR = 48000
NPERSEG = 4096


def _input(n_samples: int, seed: int = 20260815) -> np.ndarray:
    rng = np.random.default_rng(seed)
    times = np.arange(n_samples, dtype=np.float64) / SR
    return (
        0.35 * np.sin(2.0 * np.pi * 997.0 * times)
        + 0.05 * rng.standard_normal(n_samples)
    ).astype(np.float32)


@pytest.mark.parametrize("length", (1, 2, 256, 1024, 4096, 8192))
def test_production_hann_window_is_bit_exact_to_scipy(length: int) -> None:
    window = _periodic_hann_window(length)
    reference = signal.get_window("hann", length).astype(np.float64)

    assert window.dtype == reference.dtype
    assert np.array_equal(window, reference)


def test_numpy_rfft_is_bit_exact_to_scipy() -> None:
    rng = np.random.default_rng(20260815)

    for _ in range(5):
        samples = rng.standard_normal(NPERSEG).astype(np.float64)
        assert np.array_equal(np.fft.rfft(samples), scipy_fft.rfft(samples))


def test_production_rfft_psd_is_bit_exact_to_scipy() -> None:
    samples = _input(NPERSEG)
    streamer = SpectrumStreamer(SR)
    streamer.feed(samples)

    window = signal.get_window("hann", NPERSEG).astype(np.float64)
    transformed = scipy_fft.rfft(samples.astype(np.float64) * window)
    reference = (transformed * np.conj(transformed)).real
    reference[1:-1] *= 2.0
    reference /= float(SR) * float(np.sum(window * window))

    assert streamer._n_segments == 1
    assert np.array_equal(streamer._psd_sum, reference)


@pytest.mark.parametrize("n_samples", (1, 2, NPERSEG - 1, NPERSEG, 6144, 10240))
def test_local_welch_raw_psd_matches_scipy(n_samples: int) -> None:
    samples = _input(n_samples).astype(np.float64)
    nperseg = min(NPERSEG, n_samples)
    reference_freqs, reference_psd = signal.welch(
        samples,
        fs=SR,
        window="hann",
        nperseg=nperseg,
        noverlap=nperseg // 2,
        scaling="density",
        detrend=False,
    )

    freqs, psd = _welch_psd(samples, SR, nperseg)

    assert np.array_equal(freqs, reference_freqs)
    np.testing.assert_allclose(psd, reference_psd, rtol=1e-12, atol=0.0)


@pytest.mark.parametrize("n_samples", (1, 2, NPERSEG - 1, NPERSEG))
def test_local_welch_silence_matches_scipy(n_samples: int) -> None:
    samples = np.zeros(n_samples, dtype=np.float64)
    nperseg = min(NPERSEG, n_samples)
    reference_freqs, reference_psd = signal.welch(
        samples,
        fs=SR,
        window="hann",
        nperseg=nperseg,
        noverlap=nperseg // 2,
        scaling="density",
        detrend=False,
    )

    freqs, psd = _welch_psd(samples, SR, nperseg)

    assert np.array_equal(freqs, reference_freqs)
    assert np.array_equal(psd, reference_psd)


@pytest.mark.parametrize(
    ("kind", "n_samples"),
    (
        ("nan", 3),
        ("inf", 3),
        ("negative-inf", 3),
        ("all-inf", 2),
        ("all-inf", 4095),
        ("all-inf", 4096),
    ),
)
def test_local_welch_nonfinite_input_matches_scipy(
    kind: str, n_samples: int
) -> None:
    if kind == "nan":
        samples = np.array([0.0, np.nan, 0.5], dtype=np.float64)
    elif kind == "inf":
        samples = np.array([0.0, np.inf, 0.5], dtype=np.float64)
    elif kind == "negative-inf":
        samples = np.array([0.0, -np.inf, 0.5], dtype=np.float64)
    else:
        samples = np.full(n_samples, np.inf, dtype=np.float64)
    with warnings.catch_warnings(record=True) as reference_warnings:
        warnings.simplefilter("always")
        reference_freqs, reference_psd = signal.welch(
            samples,
            fs=SR,
            window="hann",
            nperseg=samples.size,
            noverlap=samples.size // 2,
            scaling="density",
            detrend=False,
        )
    with warnings.catch_warnings(record=True) as actual_warnings:
        warnings.simplefilter("always")
        freqs, psd = _welch_psd(samples, SR, samples.size)

    assert [str(item.message) for item in actual_warnings] == [
        str(item.message) for item in reference_warnings
    ]
    assert np.array_equal(freqs, reference_freqs)
    assert np.array_equal(psd, reference_psd, equal_nan=True)


def test_local_welch_extreme_finite_input_keeps_overflow_visible() -> None:
    samples = np.full(NPERSEG, np.finfo(np.float64).max)
    with warnings.catch_warnings(record=True) as reference_warnings:
        warnings.simplefilter("always")
        reference_freqs, reference_psd = signal.welch(
            samples,
            fs=SR,
            window="hann",
            nperseg=samples.size,
            noverlap=samples.size // 2,
            scaling="density",
            detrend=False,
        )
    with warnings.catch_warnings(record=True) as actual_warnings:
        warnings.simplefilter("always")
        freqs, psd = _welch_psd(samples, SR, samples.size)

    assert reference_warnings
    assert actual_warnings
    assert all(item.category is RuntimeWarning for item in actual_warnings)
    assert np.array_equal(freqs, reference_freqs)
    assert psd.shape == reference_psd.shape
    assert not np.all(np.isfinite(reference_psd))
    assert not np.all(np.isfinite(psd))


def test_short_welch_path_matches_scipy_metrics_exactly() -> None:
    samples = _input(NPERSEG - 1)
    streamer = SpectrumStreamer(SR)
    streamer.feed(samples[:999])
    streamer.feed(samples[999:])

    samples_f64 = samples.astype(np.float64)
    freqs, psd = signal.welch(
        samples_f64,
        fs=SR,
        window="hann",
        nperseg=samples.size,
        noverlap=samples.size // 2,
        scaling="density",
        detrend=False,
    )

    window = signal.get_window("hann", samples.size).astype(np.float64)
    transformed = scipy_fft.rfft(samples_f64 * window)
    reproduced_psd = (transformed * np.conj(transformed)).real
    reproduced_psd[1:] *= 2.0
    reproduced_psd /= float(SR) * float(np.sum(window * window))
    relative_error = np.max(np.abs(reproduced_psd - psd) / np.abs(psd))

    assert relative_error <= 1e-12
    assert streamer.finalize() == _spectrum_from_psd(freqs, psd)


def _replacement_find_peaks(
    values: np.ndarray, height: float, distance: int
) -> np.ndarray:
    indices = _local_maxima_indices(values)
    indices = indices[values[indices] >= height]
    return _filter_peak_distance(indices, values, distance)


@pytest.mark.parametrize(
    ("values", "height", "distance"),
    (
        ([], 0.0, 2),
        ([1.0], 0.0, 2),
        ([0.0, 1.0], 0.0, 2),
        ([0.0, 1.0, 0.0], 0.0, 2),
        ([0.0, 3.0, 3.0, 1.0], 2.0, 1),
        ([0.0, 3.0, 3.0, 3.0, 1.0], 2.0, 1),
        ([0.0, 3.0, 3.0, 3.0, 3.0, 1.0], 2.0, 1),
        ([3.0, 1.0, 0.0], 0.0, 1),
        ([0.0, 1.0, 3.0], 0.0, 1),
        ([3.0, 0.0, 2.0, 0.0, 3.0], 0.0, 1),
        ([0.0, 3.0, 0.0, 1.0, 0.0, 2.0, 0.0], 0.0, 4),
        ([0.0, 3.0, 0.0, 1.0, 2.0, 0.0], 0.0, 4),
        ([0.0, 2.0, 0.0, 2.0, 0.0], 0.0, 3),
        ([2.0, 2.0, 2.0, 2.0], 0.0, 2),
        ([0.0, 1.0, 0.0, 2.0, 0.0], 3.0, 2),
        ([0.0, np.nan, 2.0, 0.0, np.inf, 0.0], 0.0, 2),
        ([0.0, -np.inf, 1.0, -np.inf, 0.0], 0.0, 2),
    ),
    ids=(
        "empty",
        "length-one",
        "length-two",
        "length-three",
        "even-plateau",
        "odd-plateau",
        "long-even-plateau",
        "first-index-is-not-a-peak",
        "last-index-is-not-a-peak",
        "both-edges-are-not-peaks",
        "peaks-at-exact-distance",
        "peaks-one-below-distance",
        "equal-height-distance-tie",
        "all-values-equal",
        "all-peaks-below-height",
        "nan-and-positive-infinity",
        "negative-infinity",
    ),
)
def test_find_peaks_constructed_cases_match_scipy(
    values: list[float], height: float, distance: int
) -> None:
    array = np.asarray(values, dtype=np.float64)
    reference, _ = signal.find_peaks(array, height=height, distance=distance)

    assert np.array_equal(_replacement_find_peaks(array, height, distance), reference)


def test_find_peaks_randomized_cases_match_scipy() -> None:
    rng = np.random.default_rng(20260815)

    for case_number in range(300):
        values = rng.standard_normal(int(rng.integers(0, 150)))
        if values.size >= 4:
            plateau_start = int(rng.integers(1, values.size - 2))
            plateau_length = int(
                rng.integers(2, min(8, values.size - plateau_start) + 1)
            )
            values[plateau_start : plateau_start + plateau_length] = rng.normal()
        height = float(rng.uniform(-2.0, 2.0))
        distance = int(rng.integers(1, 20))
        reference, _ = signal.find_peaks(
            values, height=height, distance=distance
        )
        actual = _replacement_find_peaks(values, height, distance)

        assert np.array_equal(actual, reference), (
            f"randomized case {case_number} differed: "
            f"actual={actual.tolist()}, reference={reference.tolist()}"
        )


def test_production_peak_selection_matches_direct_scipy_candidates() -> None:
    freqs = np.fft.rfftfreq(NPERSEG, d=1.0 / SR)
    psd = np.full(freqs.shape, 1e-12, dtype=np.float64)
    for frequency, height in ((375.0, 1.0), (750.0, 0.8), (3000.0, 0.6)):
        index = int(np.argmin(np.abs(freqs - frequency)))
        psd[index] = height

    psd_db = 10.0 * np.log10(np.where(psd > 0.0, psd, 1e-20))
    excess = psd_db - _log_frequency_reference(freqs, psd_db)
    in_range = (freqs >= PEAK_FREQ_LOW_HZ) & (freqs <= PEAK_FREQ_HIGH_HZ)
    bin_width = float(freqs[1] - freqs[0])
    distance = max(
        2,
        int(round((PEAK_FREQ_LOW_HZ * (2.0 ** (1.0 / 6.0) - 1.0)) / bin_width)),
    )
    indices, _ = signal.find_peaks(
        excess,
        height=PEAK_PROMINENCE_DB,
        distance=distance,
    )
    indices = indices[in_range[indices]]
    ordered = sorted(
        ((float(freqs[index]), float(excess[index])) for index in indices),
        key=lambda item: item[1],
        reverse=True,
    )
    separation = 2.0**PEAK_MIN_SEPARATION_OCTAVES
    kept: list[tuple[float, float]] = []
    for frequency, prominence in ordered:
        if all(
            max(frequency, kept_frequency) / min(frequency, kept_frequency)
            >= separation
            for kept_frequency, _ in kept
        ):
            kept.append((frequency, prominence))
        if len(kept) >= MAX_REPORTED_PEAKS:
            break
    reference = tuple(
        SpectralPeak(round(frequency, 1), round(prominence, 2))
        for frequency, prominence in kept
    )

    assert _find_peaks_db(freqs, psd) == reference
    assert reference
