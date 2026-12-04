from pathlib import Path
import re

from aak import __version__


def test_source_version_surfaces_match_distribution():
    root = Path(__file__).resolve().parents[1]
    version = re.search(r'^version = "([^"]+)"$', (root / "pyproject.toml").read_text(), re.M).group(1)
    assert __version__ == version
    assert (root / "VERSION").read_text().strip() == version
