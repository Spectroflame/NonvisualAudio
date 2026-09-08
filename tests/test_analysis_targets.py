"""Target harness negative controls use recorded data, not external binaries."""
import copy
import json
from pathlib import Path
import shutil
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import compare_analysis_targets as targets
from analysis_target_worker import PROJECTS, summary, output_format
from analysis_reference_support import sha256


@pytest.mark.parametrize("target", ["macos-arm64", "macos-x86_64-rosetta"])
def test_historical_reference_is_structurally_complete_and_self_equal(target):
    directory = ROOT / "tests/fixtures/analysis_targets" / target
    capture = targets.read_capture(directory)
    assert capture["identity"]["sha256"] == targets.reference_digest(target)
    assert len(capture["level_b"]) == 13
    assert len(capture["level_c"]) == 30
    assert targets.compare_captures(directory, directory)["pass"]
    for name, entry in capture["level_c"].items():
        assert entry["decoder_paths"]
        assert any(process["loudness"] for process in entry["processes"])
        if name.startswith("project."):
            assert any(process["concat"] for process in entry["processes"])


def test_project_matrix_covers_every_format():
    formats = {case.filename: case.format_name for case in targets.baseline.corpus_cases()}
    assert {formats[name] for files in PROJECTS.values() for name in files} == {
        "WAV", "AIFF", "FLAC", "OGG", "MP3", "M4A/AAC", "Opus", "WMA",
    }


@pytest.mark.parametrize("mutation", ["report", "exit", "summary", "frames", "layout", "pcm", "environment", "user_error", "category"])
def test_negative_controls_detect_each_semantic_mutation(tmp_path, mutation):
    source = ROOT / "tests/fixtures/analysis_targets/macos-arm64"
    changed = tmp_path / "changed"
    shutil.copytree(source, changed)
    path = changed / "capture.json"
    document = json.loads(path.read_text())
    single = document["level_c"]["analyze.wav_short_sine_4095.wav"]
    b = document["level_b"]["wav_short_sine_4095.wav"]
    if mutation == "report":
        single["outcome"]["value"]["report_text"] += "changed"
    elif mutation == "exit":
        single["processes"][0]["exit_code"] = 1
        single["processes"][0]["category"] = "process_exit"
    elif mutation == "summary":
        single["summaries"][0] += "    I: -1 LUFS\n"
    elif mutation == "frames":
        b["frames"] += 1
    elif mutation == "layout":
        b["layout"] = "R,L"
    elif mutation == "pcm":
        pcm = changed / b["pcm_file"]
        data = bytearray(pcm.read_bytes())
        data[0] ^= 1
        pcm.write_bytes(data)
        b["pcm_sha256"] = sha256(pcm)
    elif mutation == "environment":
        document["environment"]["numpy"] = "different"
    else:
        error_path = changed / "errors.json"
        errors = json.loads(error_path.read_text())
        error = errors["cases"]["corrupt.wav"]
        if mutation == "user_error":
            error["visible"]["user_error"]["fields"]["body"] = "changed"
        else:
            error["internal_exception_categories"] = [["different"]]
        error_path.write_text(json.dumps(errors))
    path.write_text(json.dumps(document))
    if mutation == "frames":
        with pytest.raises(ValueError, match="dimensions"):
            targets.compare_captures(source, changed)
    else:
        assert not targets.compare_captures(source, changed)["pass"]


@pytest.mark.parametrize("missing", ["identity", "environment", "level_b", "level_c"])
def test_missing_metadata_is_not_a_warning(tmp_path, missing):
    source = ROOT / "tests/fixtures/analysis_targets/macos-arm64"
    changed = tmp_path / "changed"
    shutil.copytree(source, changed)
    path = changed / "capture.json"
    document = json.loads(path.read_text())
    del document[missing]
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        targets.read_capture(changed)


def test_cross_architecture_comparison_is_rejected():
    root = ROOT / "tests/fixtures/analysis_targets"
    with pytest.raises(ValueError, match="cross-target"):
        targets.compare_captures(root / "macos-arm64", root / "macos-x86_64-rosetta")


def test_summary_changes_only_address_and_excludes_other_log_records():
    source = "[Parsed_ebur128_0 @ 0x123] Summary:\n\n  Integrated loudness:\n    I: -23.0 LUFS\n[out#0 @ 0x456] speed=9x\n"
    parsed = summary(source)
    assert parsed == "[Parsed_ebur128_0 @ <address>] Summary:\n\n  Integrated loudness:\n    I: -23.0 LUFS\n"
    assert summary(source.replace("-23.0", "-24.0")) != parsed


def test_pcm_output_format_never_uses_input_metadata():
    text = "Input #0, wav:\n  Stream #0:0: Audio: pcm_s16le, 48000 Hz, stereo, s16\nOutput #0, f32le, to 'pipe:1':\n  Stream #0:0: Audio: pcm_f32le, 44100 Hz, mono, flt\n"
    assert output_format(text) == (44100, "mono", 1)
    assert output_format(text.replace("Stream #0:0: Audio: pcm_f32le", "Stream #0:0(und): Audio: pcm_f32le")) == (44100, "mono", 1)
    assert output_format(text.replace("44100 Hz, mono", "8000 Hz, stereo")) == (8000, "stereo", 2)
    with pytest.raises(ValueError, match="output description"):
        output_format(text.split("Output #0")[0])


@pytest.mark.parametrize("mutation", ["empty_c", "no_summaries", "no_processes", "unknown_target", "empty_metrics", "wrong_visible", "empty_environment", "tolerances", "null_error_fields"])
def test_self_comparison_of_invalid_metadata_fails(tmp_path, mutation):
    source = ROOT / "tests/fixtures/analysis_targets/macos-arm64"
    changed = tmp_path / "changed"
    shutil.copytree(source, changed)
    path = changed / "capture.json"
    document = json.loads(path.read_text())
    name = next(iter(document["level_c"]))
    if mutation == "empty_c":
        document["level_c"][name] = {}
    elif mutation == "no_summaries":
        document["level_c"][name]["summaries"] = []
    elif mutation == "no_processes":
        document["level_c"][name]["processes"] = []
    elif mutation == "empty_metrics":
        document["level_c"]["analyze.wav_short_sine_4095.wav"]["outcome"]["value"]["metrics"] = {}
    elif mutation == "wrong_visible":
        error_path = changed / "errors.json"
        errors = json.loads(error_path.read_text())
        errors["cases"]["corrupt.wav"]["visible"] = {"anything": True}
        error_path.write_text(json.dumps(errors))
    elif mutation == "empty_environment":
        document["environment"] = {}
    elif mutation == "tolerances":
        document["tolerances"] = {"absolute": 1}
    elif mutation == "null_error_fields":
        document["level_c"]["analyze.wav_silence_2000.wav"]["outcome"]["exception"] = {key: None for key in ("class", "message", "user_message", "fields")}
    else:
        document["identity"]["target"] = "unknown"
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        targets.compare_captures(changed, changed)
