"""Tests for documentation staging."""

from __future__ import annotations

import shutil
import unittest

import stage


class StageTests(unittest.TestCase):
    def staged_paths(self, name: str, pattern: str) -> set[str]:
        destination = stage.STAGE / name
        try:
            stage.stage_docs(destination)
            return {
                path.relative_to(destination).as_posix()
                for path in destination.rglob(pattern)
            }
        finally:
            shutil.rmtree(destination)

    def test_published_testing_guides_are_staged(self):
        staged_paths = self.staged_paths("test-stage", "*.md")
        for path in (
            "docs/testing/README.md",
            "docs/testing/aws.md",
            "docs/testing/aws-operations.md",
            "docs/testing/mocked-provider.md",
            "docs/testing/pricetag.md",
            "docs/testing/aws-pricetag.md",
            "docs/testing/pricetag-perf.md",
            "docs/testing/external-services/local-podman.md",
            "docs/testing/external-services/topology.md",
            "docs/testing/external-services/security-acceptance.md",
            "docs/testing/external-services/providers.md",
            "docs/testing/external-services/keycloak-users.md",
            "docs/testing/external-services/certificates.md",
        ):
            self.assertIn(path, staged_paths)

    def test_removed_legacy_documents_are_not_staged(self):
        staged_paths = self.staged_paths("test-legacy-stage", "*.md")
        self.assertNotIn("docs/roadmap.md", staged_paths)
        self.assertNotIn("docs/testing/compatibility.md", staged_paths)
        self.assertNotIn("docs/testing/compatibility.md", staged_paths)

    def test_internal_development_record_is_not_staged(self):
        staged_paths = self.staged_paths("test-internal-stage", "*.md")
        self.assertNotIn(
            "docs/development/enmaas-vs-mini-production-readiness.md",
            staged_paths,
        )
        self.assertIn("docs/development/documentation-site.md", staged_paths)

    def test_internal_topology_visualizer_is_not_staged(self):
        destination = stage.STAGE / "test-visualizer-stage"
        try:
            stage.stage_docs(destination)
            staged = {
                path.relative_to(destination).as_posix()
                for path in destination.rglob("*.html")
            }
        finally:
            shutil.rmtree(destination)
        self.assertNotIn("docs/architecture/single-server-ai-gw-flow.html", staged)


if __name__ == "__main__":
    unittest.main()
