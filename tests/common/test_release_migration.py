"""Release references and migration instructions must agree across entry points."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('pricetag_installer', ROOT / 'scripts/pricetag/install.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class ReleaseMigrationTest(unittest.TestCase):
    def test_metadata_import_is_independent_of_gateway_test_fixture(self):
        result = subprocess.run([sys.executable, '-c', '''
import runpy, sys, types
sys.modules['gateway'] = types.ModuleType('gateway')
original_path = list(sys.path)
runpy.run_path(sys.argv[1])
assert sys.path == original_path
assert 'prepare' not in sys.modules
''', str(ROOT / 'tests/pricetag/published-images.py')],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_image_check_rejects_wrong_architecture_and_revision(self):
        spec = importlib.util.spec_from_file_location('published_images', ROOT / 'tests/pricetag/published-images.py')
        images = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(images)
        for labels in ({'Labels': {'org.opencontainers.image.revision': 'expected'}},
                       {'Config': {'Labels': {'org.opencontainers.image.revision': 'expected'}}}):
            metadata = {'Os': 'linux', 'Architecture': 'amd64', **labels}
            images.verify_metadata(metadata, 'expected')
            with self.assertRaisesRegex(ValueError, 'revision'):
                images.verify_metadata(metadata, 'other')
            with self.assertRaisesRegex(ValueError, 'amd64'):
                images.verify_metadata({**metadata, 'Architecture': 'arm64'}, 'expected')

    def test_installer_consumes_the_upstream_metering_image_and_ci_only_verifies_it(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/pricetag-images.yml').read_text())
        job = workflow['jobs']['verify-metering-image']
        # redhat-et/pricetag-metering publishes quay.io/redhat-et/pricetag-metering
        # from its own pipeline; this repository consumes that image and must
        # not build or publish a metering image of its own.
        image = installer.PUBLISHED_METERING_IMAGE
        self.assertEqual(image.split('@')[0], 'quay.io/redhat-et/pricetag-metering')
        self.assertRegex(installer.METERING_COMMIT, r'^[0-9a-f]{40}$')
        self.assertRegex(image, r'@sha256:[0-9a-f]{64}$')
        # The pin is recorded in the retained development notes; the user guide
        # that also lists it is published from redhat-et/enmaas-docs.
        metering_digest = image.split('@sha256:')[1]
        self.assertIn(metering_digest[:8],
                      (ROOT / 'docs/development/image-repo-correlation.md').read_text())
        # No publisher, no build and no registry credentials may remain here.
        serialized = json.dumps(job)
        for forbidden in ('QUAY_TOKEN', 'QUAY_USERNAME', 'podman push', 'build-metering',
                          'secure-single-server-pricetag-metering'):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn('environment', job)
        # The external MaaS image must still be a digest pin recorded in the
        # retained development notes and exercised by the workflow's component test.
        self.assertRegex(installer.PUBLISHED_MAAS_IMAGE, r'@sha256:[0-9a-f]{64}$')
        self.assertIn(installer.PUBLISHED_MAAS_IMAGE.split('@sha256:')[1][:8],
                      (ROOT / 'docs/development/maas-api.md').read_text())
        self.assertNotIn('MAAS_IMAGE', job.get('env', {}))
        test_step = next(step for step in job['steps'] if 'component-images.py' in str(step))
        # CI reads the installer's immutable pins without importing it, so
        # future digest refreshes never need to edit workflow definitions.
        run_block = test_step['run']
        self.assertIn('python3 scripts/ci/image_ref.py PUBLISHED_MAAS_IMAGE', run_block)
        self.assertIn('python3 scripts/ci/image_ref.py PUBLISHED_METERING_IMAGE', run_block)
        self.assertNotIn('maas=quay.io/', run_block)
        self.assertIn('--maas-image "$maas"', run_block)
        self.assertIn('--metering-image "$metering"', run_block)
        # The pinned PriceTag revision rejects unverified private HTTP MaaS
        # validation, so the component test must exercise verified HTTPS.
        self.assertIn('--maas-tls', run_block)

    def test_maas_release_contract_and_demo_use_installer_digest(self):
        for name in ('pricetag-demo.yml', 'pricetag-images.yml'):
            with self.subTest(workflow=name):
                document = yaml.safe_load((ROOT / '.github/workflows' / name).read_text())
                steps = next(iter(document['jobs'].values()))['steps']
                contract = next(step['run'] for step in steps
                                if 'maas-contract.py' in step.get('run', ''))
                self.assertIn('python3 scripts/ci/image_ref.py PUBLISHED_MAAS_IMAGE', contract)
                self.assertIn('maas-contract.py --image "$maas"', contract)
                self.assertIn('--report "$RUNNER_TEMP/maas-contract.json"', contract)
                serialized = json.dumps(steps)
                self.assertNotIn('build-maas', serialized)
                self.assertNotIn('localhost/maas:', serialized)
                consumer = next(step['run'] for step in steps
                                if any(script in step.get('run', '') for script in
                                       ('python3 tests/pricetag/container-demo.py', 'component-images.py --maas-image')))
                self.assertIn('python3 scripts/ci/image_ref.py PUBLISHED_MAAS_IMAGE', consumer)
                self.assertIn('--maas-image "$maas"', consumer)

    def test_aws_clone_enters_the_created_directory(self):
        source = (ROOT / 'docs/testing/aws-pricetag.md').read_text()
        self.assertRegex(source, r'git clone https://github.com/redhat-et/single-server-ai-gw.git\ncd single-server-ai-gw')

    def test_imported_issue_numbers_are_not_retargeted_to_the_new_repository(self):
        for path in (ROOT / 'docs').rglob('*.md'):
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertNotRegex(path.read_text(),
                    r'https://github.com/redhat-et/(?:single-server-ai-gw|enmaas-mini)/(?:issues|pull)/(?:45|58|91|92|100|103|104)(?![0-9])')

    def test_bootc_is_explicitly_opt_in_and_remains_fork_isolated(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/bootc-images.yml').read_text())
        condition = workflow['jobs']['build']['if']
        self.assertIn("vars.BOOTC_IMAGE_BUILDS_ENABLED == 'true'", condition)
        self.assertIn("github.repository == 'redhat-et/single-server-ai-gw'", condition)
        self.assertIn('github.event.pull_request.head.repo.fork == false', condition)
