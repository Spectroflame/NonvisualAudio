"""Test-only identity, fixture and environment guards for phase 6a.

Nothing in the application imports this module. Explicit binary binding is
limited to a harness process and restored even when an analysis fails.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import tempfile
from types import ModuleType
from collections.abc import Iterator, Sequence


ROOT = Path(__file__).resolve().parents[1]
GOLD_SHA256 = "b68f795f7fb4528daf697f57a2b6780846a1ae762a71907e994442ad103ee88f"
GOLD_TARGET = "macos-x86_64-rosetta"
# Identities are committed to a public repository, so they must not reveal where
# the binary was stored locally. The checksum identifies it; this stand-in stays
# absolute because validate_stored_identity requires an absolute path.
NEUTRAL_BINARY_DIRECTORY = "/phase6a-reference"
TARGETS = {
    "macos-arm64": ("Darwin", "arm64"),
    GOLD_TARGET: ("Darwin", "x86_64"),
    "windows-x86_64": ("Windows", "AMD64"),
    "linux-x86_64": ("Linux", "x86_64"),
}
# Set only by the explicit fresh-process worker entrypoint. Its descendants
# stay in the group owned by the supervising process, including nested probes.
SHARE_WORKER_GROUP = False


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def load_object(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        document = json.load(handle)
    if not isinstance(document, dict):
        raise ValueError("metadata must be a JSON object")
    return document


def publish_json_new(path: Path, document: dict) -> None:
    """Atomically publish complete JSON, without replacing an existing name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(document, handle, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run_process(args: Sequence[str], *, timeout: float = 30) -> subprocess.CompletedProcess:
    """Drain both pipes; terminate the process group on timeout or interruption.

    Phase 6a's first implementation runs on POSIX. Windows external execution
    is deliberately rejected until its process-tree cleanup is qualified.
    """
    if os.name != "posix":
        raise ValueError("external process cleanup is not yet qualified on this host")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    proc = subprocess.Popen(
        list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=not SHARE_WORKER_GROUP,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        try:
            os.killpg(os.getpgrp() if SHARE_WORKER_GROUP else proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # The complete group already exited.
        proc.communicate()
        raise
    return subprocess.CompletedProcess(list(args), proc.returncode, stdout, stderr)


def checked_text(args: Sequence[str]) -> str:
    result = run_process(args)
    if result.returncode:
        # Raw external output can contain paths, credentials or control codes.
        raise ValueError(f"reference helper failed: exit {result.returncode}")
    return result.stdout.decode("utf-8", errors="strict")


def binary_identity(path: Path, target: str, *, expected_sha256: str | None = None) -> dict:
    if target not in TARGETS:
        raise ValueError("unknown reference target")
    system, architecture = TARGETS[target]
    if platform.system() != system:
        raise ValueError("reference target does not match host operating system")
    if not path.is_absolute() or not path.is_file():
        raise ValueError("an existing absolute FFmpeg path is required")
    digest = sha256(path)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("FFmpeg checksum mismatch")
    if system != "Darwin":
        raise ValueError("native architecture evidence is not yet qualified for this target")
    resolved = path.resolve()
    # Brief mode omits the path, which could otherwise satisfy the architecture check.
    file_evidence = checked_text(["/usr/bin/file", "-b", str(resolved)])
    archs = checked_text(["/usr/bin/lipo", "-archs", str(path)]).strip()
    if archs != architecture or architecture not in file_evidence:
        raise ValueError("FFmpeg architecture mismatch; a single matching slice is required")
    if platform.machine() != "arm64":
        raise ValueError("these macOS reference modes require an arm64 Python host")
    translated = None
    if target == GOLD_TARGET:
        translated = checked_text([
            "/usr/bin/arch", "-x86_64", "/usr/sbin/sysctl", "-n", "sysctl.proc_translated",
        ]).strip()
        if translated != "1":
            raise ValueError("Rosetta execution was not positively established")
    version = checked_text([str(path), "-version"])
    if not version.startswith("ffmpeg version "):
        raise ValueError("FFmpeg version evidence missing")
    build = run_process([str(path), "-buildconf"])
    if build.returncode:
        raise ValueError("FFmpeg build configuration evidence missing")
    if sha256(path) != digest:
        raise ValueError("FFmpeg changed during identity verification")
    neutral_path = f"{NEUTRAL_BINARY_DIRECTORY}/{resolved.name}"
    return {
        "schema_version": 1, "target": target, "sha256": digest,
        "architecture": architecture, "file": f"{neutral_path}: {file_evidence}", "lipo_archs": archs,
        "proc_translated": translated, "path": neutral_path,
        "version": version, "buildconf_stdout": build.stdout.decode("utf-8"),
        "buildconf_stderr": build.stderr.decode("utf-8"),
    }


def gold_identity(path: Path, target: str) -> dict:
    if target != GOLD_TARGET:
        raise ValueError("the immutable gold corpus requires macos-x86_64-rosetta")
    identity = binary_identity(path, target, expected_sha256=GOLD_SHA256)
    gold = load_object(ROOT / "tests/fixtures/analysis_baseline.json")
    if identity["version"] != gold["environment"]["ffmpeg_version_and_build_options"]:
        raise ValueError("gold FFmpeg version/build output mismatch")
    return identity


def validate_stored_identity(identity) -> None:
    if not isinstance(identity, dict) or identity.get("schema_version") != 1 or identity.get("target") not in TARGETS:
        raise ValueError("invalid stored binary identity")
    for key in ("sha256", "architecture", "file", "lipo_archs", "path", "version", "buildconf_stdout", "buildconf_stderr"):
        if not isinstance(identity.get(key), str) or not identity[key].strip():
            raise ValueError("incomplete stored binary identity")
    if not re.fullmatch(r"[0-9a-f]{64}", identity["sha256"]) or not Path(identity["path"]).is_absolute():
        raise ValueError("invalid stored binary checksum/path")
    architecture = TARGETS[identity["target"]][1]
    if identity["architecture"] != architecture or identity["lipo_archs"] != architecture or architecture not in identity["file"]:
        raise ValueError("contradictory stored binary architecture")
    if not identity["version"].startswith("ffmpeg version "):
        raise ValueError("invalid stored version evidence")
    if identity["target"] == GOLD_TARGET and identity.get("proc_translated") != "1":
        raise ValueError("missing stored Rosetta evidence")


@contextmanager
def bind_ffmpeg(path: Path, harness: ModuleType) -> Iterator[None]:
    from nonvisualaudio.audio import decoder, ffmpeg_runner
    from nonvisualaudio.analysis import loudness, project

    resolved = str(path.resolve(strict=True))
    modules = (harness, decoder, ffmpeg_runner, loudness, project)
    previous = [module.find_ffmpeg for module in modules]
    active = ffmpeg_runner._active_info
    ffmpeg_runner._active_info = None
    try:
        for module in modules:
            module.find_ffmpeg = lambda: resolved
        yield
    finally:
        for module, original in zip(modules, previous):
            module.find_ffmpeg = original
        ffmpeg_runner._active_info = active


def fixture_paths(directory: Path, filenames: Sequence[str]) -> dict[str, Path]:
    manifest = load_object(directory / "manifest.json")
    if manifest.get("schema_version") != 1 or manifest.get("kind") != "decoder-fixtures":
        raise ValueError("invalid decoder fixture manifest schema")
    if manifest.get("encoder_sha256") != GOLD_SHA256:
        raise ValueError("unrecognized fixture encoder provenance")
    identity = manifest.get("encoder_identity")
    provenance = manifest.get("encoder_provenance")
    if not isinstance(identity, dict) or identity.get("schema_version") != 1:
        raise ValueError("missing encoder identity")
    for key, value in {
        "sha256": GOLD_SHA256, "target": GOLD_TARGET, "architecture": "x86_64",
        "lipo_archs": "x86_64", "proc_translated": "1",
    }.items():
        if identity.get(key) != value:
            raise ValueError("contradictory encoder identity")
    for key in ("file", "path", "version", "buildconf_stdout", "buildconf_stderr"):
        if not isinstance(identity.get(key), str) or not identity[key].strip():
            raise ValueError("incomplete encoder identity")
    if not identity["version"].startswith("ffmpeg version 8.1-tessus "):
        raise ValueError("contradictory encoder version")
    if not isinstance(provenance, dict):
        raise ValueError("missing encoder provenance")
    for key in ("archive_url", "signature_url", "verified_primary_fingerprint", "verification_date"):
        if not isinstance(provenance.get(key), str) or not provenance[key].strip():
            raise ValueError("incomplete encoder provenance")
    if provenance["archive_url"] != "https://evermeet.cx/ffmpeg/ffmpeg-8.1.zip" or provenance["verified_primary_fingerprint"] != "20F6EA3E0CFD6B4C53447A73476C4B611A660874":
        raise ValueError("unrecognized encoder authenticity evidence")
    entries = manifest.get("files")
    if not isinstance(entries, dict) or set(entries) != set(filenames):
        raise ValueError("fixture manifest does not match the complete corpus")
    result = {}
    for name in filenames:
        if Path(name).name != name or name in {".", ".."}:
            raise ValueError("fixture name must be a plain filename")
        entry = entries[name]
        if not isinstance(entry, dict) or not {
            "sha256", "container", "codec", "sample_rate", "channels", "provenance",
        } <= entry.keys():
            raise ValueError("incomplete fixture metadata")
        if not isinstance(entry["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
            raise ValueError("invalid fixture checksum metadata")
        for field in ("container", "codec", "provenance"):
            if not isinstance(entry[field], str) or not entry[field].strip():
                raise ValueError("invalid fixture text metadata")
        for field in ("sample_rate", "channels"):
            if type(entry[field]) is not int or entry[field] <= 0:
                raise ValueError("invalid fixture audio metadata")
        path = directory / name
        if path.is_symlink() or not path.is_file() or sha256(path) != entry["sha256"]:
            raise ValueError("fixture missing, symlinked or checksum mismatch")
        result[name] = path
    return result


def approved_environment(expected: dict, actual: dict, approval_path: Path | None) -> set[str]:
    if approval_path is None:
        return set()
    approval = load_object(approval_path)
    if approval.get("schema_version") != 1 or not isinstance(approval.get("approvals"), list):
        raise ValueError("invalid environment approval schema")
    accepted = set()
    for entry in approval["approvals"]:
        if not isinstance(entry, dict) or set(entry) != {
            "field", "expected", "actual", "decision", "date",
        }:
            raise ValueError("incomplete environment approval")
        field = entry["field"]
        if field != "platform" or not all(
            isinstance(entry[key], str) and entry[key].strip() for key in entry
        ):
            raise ValueError("only a concrete documented platform approval is supported")
        if entry["expected"] != expected.get(field) or entry["actual"] != actual.get(field):
            raise ValueError("environment approval does not match this exact transition")
        if field in accepted:
            raise ValueError("duplicate environment approval")
        accepted.add(field)
    return accepted
