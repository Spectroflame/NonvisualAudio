"""Fresh-process B/C capture using explicit FFmpeg and the real application paths."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import sys

import capture_analysis_baseline as baseline
from analysis_reference_support import bind_ffmpeg, fixture_paths, run_process, sha256
from nonvisualaudio.audio import decoder, ffmpeg_runner


PROJECTS = {
    "mixed_rate_mixed_channels": ("wav_short_sine_4095.wav", "aiff_full_scale_4096.aiff"),
    "same_rate_mono": ("flac_sine_4097.flac", "opus_two_peaks.opus"),
    "mixed_rate_ogg_mp3": ("ogg_noise_two_windows.ogg", "mp3_uncorrelated_stereo.mp3"),
    "same_rate_stereo": ("m4a_antiphase_stereo.m4a", "wma_one_channel_resonance.wma"),
}


def summary(text: str) -> str | None:
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if "Summary:" in line]
    if not starts:
        return None
    # Only the hexadecimal process-address token in the filter prefix changes.
    start = starts[-1]
    stop = start + 1
    while stop < len(lines) and (not lines[stop].strip() or lines[stop][0].isspace()):
        stop += 1
    # Muxer statistics after the indented summary are not part of ebur128.
    block = "".join(lines[start:stop])
    return re.sub(r"(?<= @ )0x[0-9a-fA-F]+(?=\])", "<address>", block, count=1)


@contextmanager
def trace_production(binary: Path):
    processes = []
    selected = []
    summaries = []
    old_spawn = ffmpeg_runner._spawn
    old_wait = ffmpeg_runner._wait_and_collect_stderr
    old_sf = decoder._try_streaming_soundfile
    old_ff = decoder._ffmpeg_decode_with_loudness_streaming
    old_blocks = baseline.sf.blocks

    def spawn(args, cancel):
        if Path(args[0]).resolve() != binary.resolve():
            raise ValueError("production used an unexpected FFmpeg binary")
        proc = old_spawn(args, cancel)
        joined = " ".join(args[1:])
        processes.append((proc, {"loudness": "ebur128=" in joined, "concat": "concat=" in joined}))
        return proc

    def wait(proc, **kwargs):
        try:
            return old_wait(proc, **kwargs)
        finally:
            text = b"".join(kwargs["stderr_chunks"]).decode("utf-8", errors="replace")
            parsed = summary(text)
            if parsed is not None:
                summaries.append(parsed)

    def blocks(*args, **kwargs):
        selected.append("libsndfile")
        return old_blocks(*args, **kwargs)

    def ff(*args, **kwargs):
        selected.append("ffmpeg_combined")
        return old_ff(*args, **kwargs)

    ffmpeg_runner._spawn = spawn
    ffmpeg_runner._wait_and_collect_stderr = wait
    baseline.sf.blocks = blocks
    decoder._ffmpeg_decode_with_loudness_streaming = ff
    try:
        yield processes, selected, summaries
    finally:
        ffmpeg_runner._spawn = old_spawn
        ffmpeg_runner._wait_and_collect_stderr = old_wait
        decoder._try_streaming_soundfile = old_sf
        decoder._ffmpeg_decode_with_loudness_streaming = old_ff
        baseline.sf.blocks = old_blocks


def capture_c(binary: Path, call, *, require_loudness: bool = True, require_concat: bool = False) -> dict:
    with trace_production(binary) as (processes, selected, summaries):
        outcome = baseline.capture(call)
    events = [{**event, "exit_code": proc.returncode,
               "category": "success" if proc.returncode == 0 else "process_exit"}
              for proc, event in processes]
    if any(event["exit_code"] is None for event in events):
        raise ValueError("production left a running child")
    if require_loudness and not any(event["loudness"] for event in events):
        raise ValueError("no explicit-binary loudness execution was observed")
    if require_concat and not any(event["concat"] for event in events):
        raise ValueError("no actual project concat execution was observed")
    return {"outcome": outcome, "decoder_paths": selected, "processes": events, "summaries": summaries}


def output_format(text: str) -> tuple[int, str, int]:
    marker = "Output #0, f32le, to 'pipe:1':\n"
    if text.count(marker) != 1:
        raise ValueError("missing or ambiguous PCM output description")
    block = text.split(marker, 1)[1]
    lines = [line for line in block.splitlines()
             if re.match(r"^  Stream #0:0(?:\([a-z]{3}\))?: Audio: pcm_f32le,", line)]
    if len(lines) != 1:
        raise ValueError("missing or ambiguous PCM output stream")
    match = decoder._FFMPEG_STREAM_RE.search(lines[0])
    if match is None:
        raise ValueError("missing direct decoder output rate/layout evidence")
    rate, layout = int(match.group(1)), match.group(2).strip()
    return rate, layout, decoder._parse_channel_layout(layout)


def capture_b(binary: Path, inputs: dict[str, Path], destination: Path) -> dict:
    entries = {}
    for name, path in inputs.items():
        result = run_process([
            str(binary), "-hide_banner", "-nostdin", "-nostats", "-i", str(path),
            "-map", "0:a:0", "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1",
        ])
        if result.returncode:
            raise ValueError(f"level B decoding failed: exit {result.returncode}")
        text = result.stderr.decode("utf-8", errors="strict")
        rate, layout, channels = output_format(text)
        if channels <= 0 or not result.stdout or len(result.stdout) % (4 * channels):
            raise ValueError("invalid direct decoder PCM shape")
        pcm_name = name + ".f32"
        with (destination / pcm_name).open("xb") as output:
            output.write(result.stdout)
        entries[name] = {
            "sample_rate": rate, "layout": layout, "channels": channels,
            "frames": len(result.stdout) // (4 * channels), "pcm_file": pcm_name,
            "pcm_sha256": hashlib.sha256(result.stdout).hexdigest(), "exit_code": result.returncode,
            "fixture_sha256": sha256(path),
        }
    return entries


def capture_matrix(binary: Path, destination: Path, fixture_directory: Path) -> dict:
    baseline.localization.load("en")
    destination.mkdir()
    inputs = fixture_paths(fixture_directory, [case.filename for case in baseline.corpus_cases()])
    with bind_ffmpeg(binary, baseline):
        b = capture_b(binary, inputs, destination)
        c = {}
        for name, path in inputs.items():
            for endpoint in ("analyze", "analyze_streaming"):
                c[endpoint + "." + name] = capture_c(
                    binary, lambda path=path, endpoint=endpoint: baseline._single_file_value(path, endpoint),
                )
        for name, filenames in PROJECTS.items():
            paths = [inputs[filename] for filename in filenames]

            def project(paths=paths, name=name):
                result = baseline.analyze_project(paths, project_name=name)
                return {"metrics": result, "report_text": baseline.build_project_report(result).to_text()}

            c["project." + name] = capture_c(binary, project, require_concat=True)
        environment = baseline._environment()
        environment.pop("ffmpeg_version_and_build_options")
        from analysis_error_cases import capture_errors
        baseline._atomic_write_json(destination / "errors.json", capture_errors(binary))
    return {"schema_version": 1, "level_b": b, "level_c": c, "environment": environment}
