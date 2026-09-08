import importlib.util
from pathlib import Path
import sys
import json
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import analysis_canonical as canonical


def test_level_a_uses_neither_ffmpeg_nor_production_analysis(monkeypatch):
    import subprocess
    from nonvisualaudio.audio import decoder, ffmpeg_runner
    from nonvisualaudio.analysis import loudness, pipeline, project

    def forbidden(*args, **kwargs):
        pytest.fail("level A invoked an external or end-to-end path")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    for module in (canonical.baseline, decoder, ffmpeg_runner, loudness, project):
        monkeypatch.setattr(module, "find_ffmpeg", forbidden)
    for module, name in ((pipeline, "analyze"), (pipeline, "analyze_streaming"),
                         (project, "analyze_project"), (canonical.baseline, "analyze"),
                         (canonical.baseline, "analyze_streaming"), (canonical.baseline, "analyze_project")):
        monkeypatch.setattr(module, name, forbidden)
    assert canonical.check() == []


def test_report_data_cannot_choose_an_import():
    with pytest.raises(ValueError, match="unknown"):
        canonical.deserialize({"type": "dataclass", "class": "os.system", "fields": {}})


@pytest.mark.parametrize("field", ["decoder_identity", "source_sha256", "format", "captures"])
def test_missing_canonical_provenance_or_coverage_is_rejected(tmp_path, field):
    changed = tmp_path / "canonical"
    shutil.copytree(canonical.DEFAULT, changed)
    path = changed / "manifest.json"
    document = json.loads(path.read_text())
    if field == "decoder_identity":
        del document[field]
    elif field == "captures":
        document["files"][0][field] = {}
    else:
        del document["files"][0][field]
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        canonical.check(changed)
