"""Regression tests for links between documentation pages and commands."""

from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).parents[2]


class DocumentationContractsTests(unittest.TestCase):
    def test_maintainer_guide_and_pages_ci_use_the_same_build_command(self):
        guide = (ROOT / "docs/development/documentation-site.md").read_text(
            encoding="utf-8"
        )
        workflow = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertIn("\nscripts/docs/serve build\n", guide)
        self.assertIn("run: scripts/docs/serve build", workflow)


if __name__ == "__main__":
    unittest.main()
