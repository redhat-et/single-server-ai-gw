"""Keep default installer pins and explicit OIDC fixture pins consistent."""
import ast
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]


def literal_assignment(path, name):
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f'Missing source pin: {name}')


class SourcePins(unittest.TestCase):
    def test_local_runtime_builds_the_reviewed_oidc_fixture_candidates(self):
        workflow = (ROOT/'.github/workflows/local-stack.yml').read_text()
        revision=literal_assignment(ROOT/'tests/external-services/services.py','OIDC_METERING_COMMIT')
        pins=re.findall(r'https://github.com/Ladas/pricetag-metering\.git ([0-9a-f]{40})',workflow)
        self.assertEqual(pins,[revision])
        guide=(ROOT/'docs/testing/external-services/local-podman.md').read_text()
        for text in (workflow,guide):
            self.assertIn('--revision '+revision,text)
            self.assertIn('--tag localhost/pricetag-metering:upstream-'+revision[:7],text)
            self.assertIn('install.PUBLISHED_MAAS_IMAGE',text)
            self.assertNotIn('build-maas',text)
        self.assertIn('default=installer.PUBLISHED_MAAS_IMAGE',
            (ROOT/'tests/external-services/local-qualification.py').read_text())

    def test_metering_ci_and_builder_match_installer_source_candidate(self):
        installer = literal_assignment(ROOT/'scripts/pricetag/install.py', 'SOURCE_METERING_COMMIT')
        builder = literal_assignment(ROOT/'scripts/pricetag/build-metering', 'REVISION')
        workflow = (ROOT/'.github/workflows/pricetag-demo.yml').read_text()
        pins = re.findall(r'^\s+metering=([0-9a-f]{40})$', workflow, re.MULTILINE)
        self.assertEqual(pins, [installer])
        self.assertEqual(builder, installer)


if __name__ == '__main__':
    unittest.main()
