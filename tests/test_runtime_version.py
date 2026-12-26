"""The source container and distribution must agree on the application version."""

import tomllib
import unittest
from pathlib import Path

from lyte import __version__


class RuntimeVersionTest(unittest.TestCase):
    def test_runtime_matches_distribution(self) -> None:
        manifest = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with manifest.open("rb") as stream:
            project = tomllib.load(stream)["project"]
        self.assertEqual(__version__, project["version"])
