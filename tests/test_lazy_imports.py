"""Regression tests for optional work deferred beyond application import."""

from __future__ import annotations

import subprocess
import sys


def test_importing_app_does_not_import_scipy() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import nonvisualaudio.app; "
                "assert 'scipy' not in sys.modules, "
                "'importing nonvisualaudio.app imported scipy'"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_complete_short_analysis_does_not_import_scipy() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, tempfile; "
                "from pathlib import Path; "
                "import numpy as np; "
                "import soundfile as sf; "
                "from nonvisualaudio.analysis import loudness; "
                "from nonvisualaudio.analysis.pipeline import analyze_streaming; "
                "from nonvisualaudio.analysis.result import LoudnessMetrics; "
                "loudness.measure_loudness = lambda *_args, **_kwargs: "
                "LoudnessMetrics(-70.0, -70.0, -70.0, 0.0); "
                "temporary = tempfile.TemporaryDirectory(); "
                "path = Path(temporary.name) / 'short.wav'; "
                "samples = np.zeros(2400, dtype=np.float32); "
                "sf.write(path, samples, 48000, subtype='PCM_16'); "
                "result = analyze_streaming(path); "
                "assert result.file_info.sample_rate == 48000; "
                "assert not any(name == 'scipy' or name.startswith('scipy.') "
                "for name in sys.modules), "
                "'a complete short analysis imported scipy'"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
