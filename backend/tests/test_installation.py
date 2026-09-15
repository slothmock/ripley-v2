import subprocess
import sys


def test_package_is_importable_outside_the_source_tree(tmp_path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", "from ripley.api import app; print(app.title)"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Ripley Agent API"
