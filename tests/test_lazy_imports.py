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
