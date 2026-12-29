"""Self-tests do not execute downloaded reference binaries."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("reference_support", ROOT / "scripts/analysis_reference_support.py")
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)


def test_all_committed_decoder_checksums():
    directory = ROOT / "tests/fixtures/analysis_audio/decoder"
    manifest = support.load_object(directory / "manifest.json")
    assert len(support.fixture_paths(directory, list(manifest["files"]))) == 13
    assert {item["container"] for item in manifest["files"].values()} == {
        "WAV", "AIFF", "FLAC", "OGG", "MP3", "M4A/AAC", "Opus", "WMA",
    }


@pytest.mark.parametrize("mutation", ["checksum", "missing", "metadata", "schema", "symlink", "identity", "provenance", "target"])
def test_fixture_damage_is_a_failure(tmp_path, mutation):
    directory = tmp_path / "fixtures"
    shutil.copytree(ROOT / "tests/fixtures/analysis_audio/decoder", directory)
    path = directory / "manifest.json"
    manifest = support.load_object(path)
    names = list(manifest["files"])
    first = directory / names[0]
    if mutation == "checksum":
        first.write_bytes(b"changed")
    elif mutation == "missing":
        first.unlink()
    elif mutation == "symlink":
        first.unlink()
        first.symlink_to(directory / names[1])
    elif mutation == "metadata":
        del manifest["files"][names[0]]["channels"]
    elif mutation in {"identity", "provenance"}:
        del manifest["encoder_" + mutation]
    elif mutation == "target":
        manifest["encoder_identity"]["target"] = "macos-arm64"
    else:
        manifest["schema_version"] = 999
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        support.fixture_paths(directory, names)


def test_unknown_target_and_missing_binary_fail_before_execution(monkeypatch, tmp_path):
    monkeypatch.setattr(support.platform, "system", lambda: "Darwin")
    with pytest.raises(ValueError, match="unknown"):
        support.binary_identity(tmp_path / "missing", "typo")
    with pytest.raises(ValueError, match="existing absolute"):
        support.binary_identity(tmp_path / "missing", "macos-arm64")


def test_wrong_architecture_fails_before_binary_launch(monkeypatch, tmp_path):
    binary = tmp_path / "binary"
    binary.write_bytes(b"test")
    monkeypatch.setattr(support.platform, "system", lambda: "Darwin")
    calls = []

    def evidence(args):
        calls.append(args)
        return "x86_64"

    monkeypatch.setattr(support, "checked_text", evidence)
    with pytest.raises(ValueError, match="architecture mismatch"):
        support.binary_identity(binary, "macos-arm64")
    assert all(args[0] != str(binary) for args in calls)


def test_binary_checksum_failure_precedes_execution(monkeypatch, tmp_path):
    binary = tmp_path / "binary"
    binary.write_bytes(b"changed")
    monkeypatch.setattr(support.platform, "system", lambda: "Darwin")
    with pytest.raises(ValueError, match="checksum mismatch"):
        support.binary_identity(binary, "macos-arm64", expected_sha256="0" * 64)


def fake_macos_tools(monkeypatch):
    """Stand in for the host tools and echo paths exactly as they do."""
    def tool_output(args):
        if args[0] == "/usr/bin/file":
            description = "Mach-O 64-bit executable arm64\n"
            return description if "-b" in args else f"{args[-1]}: {description}"
        if args[0] == "/usr/bin/lipo":
            return "arm64\n"
        return "ffmpeg version test\n"

    monkeypatch.setattr(support.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(support.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(support, "checked_text", tool_output)
    monkeypatch.setattr(
        support, "run_process",
        lambda args: support.subprocess.CompletedProcess(args, 0, b"configuration:\n", b"ffmpeg version test\n"),
    )


@pytest.mark.parametrize("symlink", [False, True])
def test_identity_never_contains_the_local_binary_directory(monkeypatch, tmp_path, symlink):
    private = tmp_path / "private user"
    private.mkdir()
    binary = private / "released-arm64-ffmpeg"
    binary.write_bytes(b"binary")
    given = binary
    if symlink:
        given = tmp_path / "ffmpeg"
        given.symlink_to(binary)
    fake_macos_tools(monkeypatch)

    identity = support.binary_identity(given, "macos-arm64")

    assert identity["path"] == "/phase6a-reference/released-arm64-ffmpeg"
    assert identity["file"] == "/phase6a-reference/released-arm64-ffmpeg: Mach-O 64-bit executable arm64\n"
    assert str(tmp_path) not in json.dumps(identity)
    support.validate_stored_identity(identity)


def test_committed_identities_contain_only_neutral_paths():
    fixtures = support.ROOT / "tests/fixtures"
    documents = [
        (path, key)
        for pattern, key in (
            ("analysis_targets/*/capture.json", "identity"),
            ("analysis_audio/canonical/manifest.json", "decoder_identity"),
            ("analysis_audio/decoder/manifest.json", "encoder_identity"),
        )
        for path in sorted(fixtures.glob(pattern))
    ]
    assert len(documents) == 4
    for path, key in documents:
        identity = support.load_object(path)[key]
        for field in ("path", "file"):
            assert identity[field].startswith(("/phase6a-reference/", "/path/to/NonvisualAudio/")), path


def test_environment_approval_cannot_apply_to_a_later_os(tmp_path):
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps({"schema_version": 1, "approvals": [{
        "field": "platform", "expected": "old", "actual": "new",
        "date": "2026-09-08", "decision": "test",
    }]}))
    with pytest.raises(ValueError, match="exact transition"):
        support.approved_environment({"platform": "old"}, {"platform": "later"}, approval)


def test_process_drains_both_pipes():
    if os.name != "posix":
        with pytest.raises(ValueError, match="not yet qualified"):
            support.run_process([sys.executable, "-c", "pass"])
        return
    result = support.run_process([
        sys.executable, "-c", "import sys; sys.stdout.write('a'*200000); sys.stderr.write('b'*200000)",
    ])
    assert result.returncode == 0
    assert result.stdout == b"a" * 200000
    assert result.stderr == b"b" * 200000


def test_hanging_process_times_out():
    if os.name != "posix":
        with pytest.raises(ValueError, match="not yet qualified"):
            support.run_process([sys.executable, "-c", "pass"])
        return
    with pytest.raises(subprocess.TimeoutExpired):
        support.run_process([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)


def test_freezing_captures_the_actual_soundfile_version(monkeypatch, tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import freeze_analysis_fixtures as freeze
    binary = tmp_path / "binary"
    binary.write_bytes(b"encoder")
    digest = support.sha256(binary)
    monkeypatch.setattr(freeze, "gold_identity", lambda *args: {"sha256": digest})
    monkeypatch.setattr(freeze.baseline.sf, "__version__", "test-runtime-version")
    case = freeze.baseline.corpus_cases()[0]
    monkeypatch.setattr(freeze.baseline, "corpus_cases", lambda: [case])
    destination = tmp_path / "new"
    freeze.freeze(destination, binary, support.GOLD_TARGET)
    manifest = support.load_object(destination / "manifest.json")
    assert "soundfile test-runtime-version" in manifest["files"][case.filename]["provenance"]
    with pytest.raises(ValueError, match="already exists"):
        freeze.freeze(destination, binary, support.GOLD_TARGET)


def test_interrupt_terminates_and_reaps_process_group(monkeypatch):
    if os.name != "posix":
        with pytest.raises(ValueError):
            support.run_process([sys.executable, "-c", "pass"])
        return
    original = subprocess.Popen.communicate
    observed = []

    def interrupted(proc, *args, **kwargs):
        if not observed:
            observed.append(proc)
            raise KeyboardInterrupt
        return original(proc, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        support.run_process([sys.executable, "-c", "import time; time.sleep(30)"])
    assert observed[0].poll() is not None
    assert observed[0].stdout.closed and observed[0].stderr.closed


def test_timeout_kills_child_as_well_as_parent(tmp_path):
    if os.name != "posix":
        with pytest.raises(ValueError):
            support.run_process([sys.executable, "-c", "pass"])
        return
    # The child inherits both pipes and the group. communicate() could never
    # return after the timeout if cleanup killed only its parent.
    code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); time.sleep(30)"
    with pytest.raises(subprocess.TimeoutExpired):
        support.run_process([sys.executable, "-c", code], timeout=0.3)


def test_outer_timeout_also_kills_nested_harness_child(tmp_path):
    if os.name != "posix":
        with pytest.raises(ValueError):
            support.run_process([sys.executable, "-c", "pass"])
        return
    pid_path = tmp_path / "child.pid"
    child = "import os,time; from pathlib import Path; Path(" + repr(str(pid_path)) + ").write_text(str(os.getpid())); time.sleep(30)"
    code = "import sys; sys.path.insert(0," + repr(str(ROOT / "scripts")) + "); import analysis_reference_support as s; s.SHARE_WORKER_GROUP=True; s.run_process([sys.executable,'-c'," + repr(child) + "],timeout=30)"
    with pytest.raises(subprocess.TimeoutExpired):
        support.run_process([sys.executable, "-c", code], timeout=1)
    assert pid_path.exists(), "nested process did not start before timeout"
    child_pid = int(pid_path.read_text())
    result = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(child_pid)], capture_output=True, text=True, timeout=5)
    assert not result.stdout.strip() or result.stdout.strip().startswith("Z")
