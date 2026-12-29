"""Dynamics and spectrum must measure channels, not their mono sum.

Expected values are analytic (a sine of amplitude A has peak A and RMS
A/sqrt(2)) or come from ffmpeg's ``astats`` as an independent meter.
"""

from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from nonvisualaudio.analysis.dynamics import DynamicsStreamer, compute_dynamics
from nonvisualaudio.analysis.pipeline import analyze
from nonvisualaudio.analysis.project import analyze_project
from nonvisualaudio.analysis.spectrum import SpectrumStreamer, compute_spectrum
from nonvisualaudio.audio.decoder import _parse_channel_layout
from nonvisualaudio.audio.ffmpeg_runner import find_ffmpeg
from nonvisualaudio.errors import MissingFFmpegError

SR = 48000

try:
    _FFMPEG: str | None = str(find_ffmpeg())
except MissingFFmpegError:
    _FFMPEG = None
needs_ffmpeg = pytest.mark.skipif(_FFMPEG is None, reason="no working ffmpeg")


def _sine(freq: float, amplitude: float, seconds: float = 4.0) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (amplitude * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _stream(streamer, frames: np.ndarray, chunk: int = 7001):
    for start in range(0, frames.shape[0], chunk):
        streamer.feed(frames[start : start + chunk])
    return streamer.finalize()


def _write(path: Path, frames: np.ndarray) -> Path:
    sf.write(str(path), frames, SR, subtype="FLOAT")
    return path


def _encode(source: Path, target: Path, *options: str) -> Path:
    assert _FFMPEG is not None
    subprocess.run(
        [_FFMPEG, "-v", "error", "-nostdin", "-i", str(source), *options, str(target)],
        check=True,
        timeout=60,
    )
    return target


def test_antiphase_stereo_is_not_silence() -> None:
    tone = _sine(1000.0, 0.5)
    frames = np.column_stack((tone, -tone))

    for metrics in (
        compute_dynamics(frames, SR),
        _stream(DynamicsStreamer(SR, 2), frames),
    ):
        assert metrics.peak_db == pytest.approx(20 * math.log10(0.5), abs=0.01)
        assert metrics.rms_db == pytest.approx(
            20 * math.log10(0.5 / math.sqrt(2)), abs=0.01
        )
        assert metrics.crest_factor_db == pytest.approx(3.01, abs=0.01)
        assert metrics.dr_score == 3.0

    for spectrum in (
        compute_spectrum(frames, SR),
        _stream(SpectrumStreamer(SR, 2), frames),
    ):
        assert spectrum.bands.mid_db == pytest.approx(0.0, abs=0.01)
        assert spectrum.peaks[0].frequency_hz == pytest.approx(1000.0, abs=12.0)


def test_level_uses_highest_channel_peak_and_pooled_energy() -> None:
    """Left at 0.8, right at 0.2: peak 0.8, RMS sqrt((0.32 + 0.02) / 2)."""
    frames = np.column_stack((_sine(500.0, 0.8), _sine(900.0, 0.2)))

    metrics = _stream(DynamicsStreamer(SR, 2), frames)

    assert metrics.peak_db == pytest.approx(20 * math.log10(0.8), abs=0.01)
    assert metrics.rms_db == pytest.approx(10 * math.log10(0.17), abs=0.01)


def test_stereo_dr_blocks_last_three_seconds() -> None:
    """1.5 s tone, 1.5 s silence: every 3 s block has RMS A / 2, so DR 6.

    Blocks of half that length would isolate the tone and give DR 3.
    """
    tone = _sine(1000.0, 0.5, seconds=1.5)
    period = np.concatenate((tone, np.zeros_like(tone)))
    left = np.tile(period, 5)
    frames = np.column_stack((left, -left))

    assert compute_dynamics(frames, SR).dr_score == 6.0
    assert _stream(DynamicsStreamer(SR, 2), frames).dr_score == 6.0


@pytest.mark.parametrize("silent", [0.0, 1e-7])
@pytest.mark.parametrize(("channels", "used"), [(2, 0), (6, 2)])
def test_silent_channels_do_not_inflate_crest_and_dr(
    channels: int, used: int, silent: float
) -> None:
    """A sine has a crest factor of 3.01 dB, however many channels are empty."""
    frames = np.full((4 * SR, channels), silent, dtype=np.float32)
    frames[:, used] = _sine(1000.0, 0.5)

    batch = compute_dynamics(frames, SR)

    assert batch == _stream(DynamicsStreamer(SR, channels), frames)
    assert batch.crest_factor_db == pytest.approx(3.01, abs=0.01)
    assert batch.dr_score == 3.0
    assert batch.peak_db == pytest.approx(-6.02, abs=0.01)


def test_dithered_empty_channel_does_not_count() -> None:
    rng = np.random.default_rng(1)
    n = 4 * SR
    dither = np.round(rng.random(n) - rng.random(n)) / 32768
    frames = np.column_stack((_sine(1000.0, 0.5), dither)).astype(np.float32)

    metrics = compute_dynamics(frames, SR)

    assert metrics.crest_factor_db == pytest.approx(3.01, abs=0.01)
    assert metrics.dr_score == 3.0


@pytest.mark.parametrize(("peak_db", "expected"), [(-81.0, 3.01), (-79.0, 1.505)])
def test_empty_channel_limit_is_minus_80_dbfs(peak_db: float, expected: float) -> None:
    """A square wave (crest 0 dB) halves the average once it counts."""
    level = 10 ** (peak_db / 20)
    square = np.where(_sine(500.0, 1.0) >= 0.0, level, -level)
    frames = np.column_stack((_sine(1000.0, 0.5), square)).astype(np.float32)

    assert compute_dynamics(frames, SR).crest_factor_db == pytest.approx(
        expected, abs=0.01
    )


def test_quiet_file_is_still_measured() -> None:
    """When no channel exceeds the limit, all channels count."""
    tone = _sine(1000.0, 1e-5)
    metrics = compute_dynamics(np.column_stack((tone, tone)), SR)
    assert metrics.crest_factor_db == pytest.approx(3.01, abs=0.01)


@needs_ffmpeg
@pytest.mark.parametrize("sample_rate", [44100, 48000])
def test_ac3_residue_in_empty_channels_does_not_count(
    tmp_path: Path, sample_rate: int
) -> None:
    """Centre-only tone in 5.1 AC-3: crest factor of a sine, 3.01 dB."""
    t = np.arange(6 * sample_rate) / sample_rate
    frames = np.zeros((t.size, 6), dtype=np.float32)
    frames[:, 2] = 0.5 * np.sin(2 * np.pi * 1000.0 * t)
    raw = tmp_path / "centre.wav"
    sf.write(str(raw), frames, sample_rate, subtype="FLOAT")
    path = _encode(raw, tmp_path / "centre.ac3", "-c:a", "ac3")

    dynamics = analyze(path).dynamics

    assert dynamics.crest_factor_db == pytest.approx(3.01, abs=0.05)
    assert dynamics.dr_score == pytest.approx(3.0, abs=0.1)


def test_crest_and_dr_are_channel_averages() -> None:
    """Sine left (3.01 dB) and square wave right (0 dB) average to 1.51 dB.

    The level difference between the channels must not matter.
    """
    square = np.where(_sine(500.0, 1.0) >= 0.0, 0.05, -0.05)
    frames = np.column_stack((_sine(1000.0, 0.8), square)).astype(np.float32)

    metrics = _stream(DynamicsStreamer(SR, 2), frames)

    assert metrics.crest_factor_db == pytest.approx(1.505, abs=0.01)
    assert metrics.dr_score == pytest.approx(1.5, abs=0.01)


def test_band_balance_weighs_channels_by_energy() -> None:
    """Equal tones, one centred in phase and one in antiphase, are equal."""
    centre, side = _sine(300.0, 0.3), _sine(3000.0, 0.3)
    frames = np.column_stack((centre + side, centre - side))

    bands = _stream(SpectrumStreamer(SR, 2), frames).bands

    assert bands.low_mid_db == pytest.approx(-3.01, abs=0.02)
    assert bands.presence_db == pytest.approx(-3.01, abs=0.02)


@pytest.mark.parametrize("frames", [1, 1500, 4095, 4096, 4 * SR])
def test_dual_mono_equals_mono(frames: int) -> None:
    rng = np.random.default_rng(7)
    mono = (0.1 * rng.standard_normal(frames)).astype(np.float32)
    dual = np.column_stack((mono, mono))

    assert _stream(DynamicsStreamer(SR, 2), dual) == compute_dynamics(mono, SR)
    assert _stream(SpectrumStreamer(SR, 2), dual) == compute_spectrum(mono, SR)


@pytest.mark.parametrize("streamer", [DynamicsStreamer, SpectrumStreamer])
@pytest.mark.parametrize("shape", [(100,), (50, 1), (50, 3)])
def test_chunks_with_wrong_channel_count_are_rejected(streamer, shape) -> None:
    with pytest.raises(ValueError):
        streamer(SR, 2).feed(np.zeros(shape, dtype=np.float32))


@pytest.mark.parametrize(
    ("layout", "count"),
    [("5.1(side)", 6), ("7.1(wide)", 8), ("quad(side)", 4), ("5.1", 6),
     ("3.1", 4), ("binaural", 2), ("7.1.4", 12), ("22.2", 24),
     ("4 channels (FL+FR+LFE+BC)", 4), ("nonsense(side)", 0), ("(side)", 0),
     ("64 channels", 64), ("65 channels", 0), ("999999999 channels", 0)],
)
def test_layout_variants_are_counted(layout: str, count: int) -> None:
    assert _parse_channel_layout(layout) == count


@needs_ffmpeg
@pytest.mark.parametrize(
    "title",
    ["Audio: pcm, 8000 Hz, 5.1, flt", "Stream #0:0: Audio: pcm, 8000 Hz, 5.1, flt",
     "x\nStream #0:0: Audio: pcm, 8000 Hz, 999999999 channels, flt",
     "Duration: 1:02:03"],
)
def test_file_tags_cannot_pose_as_stream_information(
    tmp_path: Path, title: str
) -> None:
    """M4A is probed through ffmpeg; soundfile reads MP3 without a probe."""
    raw = _write(tmp_path / "in.wav", np.column_stack((_sine(1000.0, 0.5),) * 2))
    path = _encode(
        raw, tmp_path / "in.m4a", "-c:a", "alac", "-metadata", f"title={title}"
    )

    result = analyze(path)

    assert result.file_info.sample_rate == SR
    assert result.file_info.channels == 2
    assert result.file_info.duration_seconds == pytest.approx(4.0, abs=0.05)
    assert result.dynamics.crest_factor_db == pytest.approx(3.01, abs=0.01)


@needs_ffmpeg
def test_analysis_matches_ffmpeg_astats(tmp_path: Path) -> None:
    rng = np.random.default_rng(11)
    noise = 0.05 * rng.standard_normal((5 * SR, 2))
    noise[:, 0] *= 2.5
    path = _write(tmp_path / "wide.wav", noise.astype(np.float32))
    assert _FFMPEG is not None
    log = subprocess.run(
        [_FFMPEG, "-nostdin", "-i", str(path), "-af", "astats", "-f", "null", "-"],
        check=True, capture_output=True, text=True, timeout=60,
    ).stderr
    overall = log[log.index("Overall") :]
    values = {
        name: float(re.search(rf"{name} level dB: (\S+)", overall)[1])
        for name in ("Peak", "RMS")
    }

    dynamics = analyze(path).dynamics

    assert dynamics.peak_db == pytest.approx(values["Peak"], abs=0.01)
    assert dynamics.rms_db == pytest.approx(values["RMS"], abs=0.01)


@needs_ffmpeg
@pytest.mark.parametrize("with_mono_track", [False, True])
def test_project_keeps_antiphase_content(tmp_path: Path, with_mono_track: bool) -> None:
    tone = _sine(1000.0, 0.5)
    stereo = _write(tmp_path / "a.wav", np.column_stack((tone, -tone)))
    other = tone if with_mono_track else np.column_stack((-tone, tone))
    second = _write(tmp_path / "b.wav", other)

    for paths in ([stereo, second], [second, stereo]):
        combined = analyze_project(paths).combined
        assert combined.dynamics.peak_db == pytest.approx(-6.02, abs=0.02)
        assert combined.dynamics.rms_db == pytest.approx(-9.03, abs=0.02)
        assert combined.spectrum.bands.mid_db == pytest.approx(0.0, abs=0.01)
        assert combined.stereo.is_stereo is not with_mono_track


@needs_ffmpeg
@pytest.mark.parametrize("layout", ["5.1", "5.1(side)", "3.0"])
def test_compressed_multichannel_file_keeps_all_channels(
    tmp_path: Path, layout: str
) -> None:
    """ALAC goes through ffmpeg; the channels must arrive unmixed."""
    channels = 3 if layout == "3.0" else 6
    frames = np.zeros((4 * SR, channels), dtype=np.float32)
    frames[:, 0], frames[:, 1] = _sine(1000.0, 0.5), -_sine(1000.0, 0.5)
    frames[:, 2] = _sine(300.0, 0.25)
    raw = _write(tmp_path / "in.wav", frames)
    # channelmap only relabels the channels; aformat would remix them.
    mapping = "|".join(str(index) for index in range(channels))
    # AC-3 keeps 5.1(side); ALAC is lossless and keeps the others.
    codec, suffix = ("ac3", "ac3") if layout == "5.1(side)" else ("alac", "m4a")
    path = _encode(
        raw, tmp_path / f"in.{suffix}",
        "-af", f"channelmap={mapping}:{layout}", "-c:a", codec,
    )

    result = analyze(path)

    assert result.file_info.channels == channels
    if codec == "alac":
        assert result.dynamics.peak_db == pytest.approx(-6.02, abs=0.02)
        energy = (0.125 + 0.125 + 0.03125) / channels
        assert result.dynamics.rms_db == pytest.approx(
            10 * math.log10(energy), abs=0.02
        )
    assert result.spectrum.peaks[0].frequency_hz == pytest.approx(1000.0, abs=12.0)
    project = analyze_project([path, path]).combined
    assert project.file_info.channels == channels
    assert project.dynamics.rms_db == pytest.approx(result.dynamics.rms_db, abs=0.1)
