import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[2] / 'scripts/ci/update_images.py'
spec = importlib.util.spec_from_file_location('update_images', MODULE)
u = importlib.util.module_from_spec(spec)
spec.loader.exec_module(u)

OLD = 'sha256:' + 'a' * 64
NEW = 'sha256:' + 'b' * 64
REV = 'c' * 40
REPO = 'quay.io/example/praxis'
CATALOG = f'''praxis:
  image:
    repository: {REPO}
    tag: ""
    digest: "{OLD}"
postgresql:
  image:
    repository: registry.example/postgres
    digest: "{OLD}"
'''


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)

    def track(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        subprocess.run(['git', '-C', str(self.root), 'add', path], check=True)

    def resolve(self, repository):
        return {'digest': NEW, 'revision': REV,
                'source': 'https://github.com/redhat-et/praxis-ai'}

    def plan(self, catalog=CATALOG, resolver=None):
        return u.plan(self.root, catalog, resolver or self.resolve)

    def test_discovery_only_quay(self):
        self.assertEqual(u.discover(CATALOG), {'praxis': REPO})
        with self.assertRaises(ValueError):
            u.discover('invalid: [')

    def test_updates_chart_readme_and_all_matching_full_references(self):
        self.track('charts/enmaas/values.yaml', CATALOG)
        self.track('README.md', f'| {REPO} | `{OLD}` |\n')
        self.track('example.env', f'IMAGE={REPO}@{OLD}\nOTHER=quay.io/example/other@{OLD}\n')
        self.track('.github/workflows/test.yml', f'image: {REPO}@{OLD}\n')
        files, changes, skipped = self.plan()
        self.assertEqual(len(changes), 1)
        self.assertFalse(skipped)
        self.assertEqual(set(files), {'charts/enmaas/values.yaml', 'README.md', 'example.env'})
        self.assertNotIn('.github/workflows/test.yml', files)
        self.assertIn(NEW, files['charts/enmaas/values.yaml'])
        self.assertIn(f'OTHER=quay.io/example/other@{OLD}', files['example.env'])
        self.assertIn(f'`{NEW}`', files['README.md'])
        # A planning failure or dry run must never change tracked files.
        self.assertEqual((self.root / 'charts/enmaas/values.yaml').read_text(), CATALOG)

    def test_workflows_are_excluded_even_when_only_matching_reference(self):
        original = f'image: {REPO}@{OLD}\n'
        self.track('.github/workflows/nested/test.yaml', original)
        files, changes, skipped = self.plan()
        self.assertEqual((files, changes, len(skipped)), ({}, [], 1))
        self.assertEqual((self.root / '.github/workflows/nested/test.yaml').read_text(), original)

    def test_publisher_uses_builtin_token_and_excludes_workflows(self):
        workflow = u.yaml.safe_load((MODULE.parents[2] / '.github/workflows/image-refresh.yml').read_text())
        steps = workflow['jobs']['refresh']['steps']
        publisher = next(step for step in steps if 'create-pull-request@' in step.get('uses', ''))
        self.assertEqual(publisher['with']['token'], '${{ github.token }}')
        assets = next(step for step in steps if step.get('id') == 'assets')
        self.assertIn(':(exclude).github/workflows/**', assets['run'])
        self.assertNotIn('IMAGE_UPDATE_TOKEN', str(workflow))

    def test_updates_companion_revision_and_is_idempotent(self):
        self.track('scripts/pricetag/install.py', f"PRAXIS_IMAGE = '{REPO}@{OLD}'\nPRAXIS_REVISION = '{'d'*40}'\n")
        files, changes, skipped = self.plan()
        self.assertIn("PRAXIS_REVISION = '" + REV, files['scripts/pricetag/install.py'])
        for path, content in files.items():
            (self.root / path).write_text(content)
        files, changes, skipped = self.plan()
        self.assertEqual((files, changes, skipped), ({}, [], []))

    def test_missing_companion_revision_fails(self):
        self.track('scripts/pricetag/install.py', f"PRAXIS_IMAGE = '{REPO}@{OLD}'\n")
        with self.assertRaisesRegex(ValueError, 'PRAXIS_REVISION'):
            self.plan()

    def test_repository_migration_skipped(self):
        self.track('scripts/pricetag/install.py', f"PUBLISHED_MAAS_IMAGE = 'quay.io/old/maas@{OLD}'\n")
        files, changes, skipped = self.plan(CATALOG.replace('praxis:', 'maasApi:').replace(REPO, 'quay.io/example/maas'), lambda r: {**self.resolve(r), 'source': 'https://github.com/redhat-et/maas-api'})
        self.assertEqual(files, {})
        self.assertEqual(changes, [])
        self.assertEqual(len(skipped), 1)

    def test_no_partial_writes_on_registry_failure(self):
        self.track('image.env', f'IMAGE={REPO}@{OLD}\n')
        catalog = CATALOG + 'metering:\n  image:\n    repository: quay.io/example/metering\n'
        def fail_second(repo):
            if repo.endswith('/metering'):
                raise ValueError('registry unavailable')
            return self.resolve(repo)
        with self.assertRaisesRegex(ValueError, 'registry unavailable'):
            self.plan(catalog, fail_second)
        self.assertIn(OLD, (self.root / 'image.env').read_text())

    def test_ignores_untracked_and_binary_files(self):
        (self.root / 'secret.env').write_text(f'IMAGE={REPO}@{OLD}')
        self.track('image.env', f'IMAGE={REPO}@{OLD}')
        self.track('binary.dat', 'x')
        (self.root / 'binary.dat').write_bytes(b'\xff' + f'{REPO}@{OLD}'.encode())
        files, _, _ = self.plan()
        self.assertEqual(set(files), {'image.env'})

    def test_invalid_digest_or_revision_or_provenance_fails(self):
        self.track('image.env', f'IMAGE={REPO}@{OLD}')
        for key, bad in [('digest', 'latest'), ('revision', 'not-a-commit'), ('source', 'https://github.com/other/praxis-ai')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.plan(resolver=lambda repo: {**self.resolve(repo), key: bad})

    def test_multiple_components_grouped_and_preserves_tag(self):
        repo = 'quay.io/example/maas'
        catalog = CATALOG + f'maasApi:\n  image:\n    repository: {repo}\n'
        self.track('images.env', f'A={REPO}:main@{OLD}\nB={repo}@{OLD}\n')
        files, changes, _ = self.plan(catalog, lambda r: {**self.resolve(r), 'source': 'https://github.com/redhat-et/maas-api' if r == repo else self.resolve(r)['source']})
        self.assertEqual(len(changes), 2)
        self.assertIn(f'{REPO}:main@{NEW}', files['images.env'])

    def test_chart_report_excludes_unrelated_digest(self):
        other = 'sha256:' + 'e' * 64
        self.track('charts/enmaas/values.yaml', CATALOG.replace('registry.example/postgres\n    digest: "' + OLD, 'registry.example/postgres\n    digest: "' + other))
        _, changes, _ = self.plan()
        self.assertEqual(changes[0]['previous'], [OLD])

    def test_inventory_table_does_not_rewrite_other_cells(self):
        other = 'sha256:' + 'e' * 64
        self.track('README.md', f'| `{REPO}` | `{OLD}` | `{other}` |\n')
        files, _, _ = self.plan()
        self.assertIn(other, files['README.md'])

    def test_repository_prefix_does_not_match_sibling(self):
        self.track('images.env', f'IMAGE={REPO}-other@{OLD}\n')
        files, changes, skipped = self.plan()
        self.assertEqual((files, changes, len(skipped)), ({}, [], 1))

    def test_inventory_repository_prefix_does_not_match_sibling(self):
        self.track('README.md', f'| `{REPO}-other` | `{OLD}` |\n')
        files, changes, skipped = self.plan()
        self.assertEqual((files, changes, len(skipped)), ({}, [], 1))

    def test_full_reference_does_not_match_embedded_registry_path(self):
        self.track('images.env', f'IMAGE=mirror.example/{REPO}@{OLD}\n')
        self.assertEqual(self.plan()[:2], ({}, []))

    def test_tag_only_yaml_gets_digest(self):
        self.track('example.yaml', f'image:\n  repository: {REPO}\n  tag: main\n')
        files, changes, skipped = self.plan()
        self.assertIn(NEW, files['example.yaml'])
        self.assertFalse(skipped)
        self.assertEqual(u.yaml.safe_load(files['example.yaml'])['image']['digest'], NEW)

    def test_tag_only_flow_yaml_gets_digest(self):
        self.track('example.yaml', f'image: {{repository: {REPO}, tag: main}}\n')
        files, _, _ = self.plan()
        self.assertEqual(u.yaml.safe_load(files['example.yaml'])['image']['digest'], NEW)

    def test_anchored_digest_fails_without_writing(self):
        original = f'image:\n  repository: {REPO}\n  digest: &pin "{OLD}"\nother:\n  digest: *pin\n'
        self.track('example.yaml', original)
        with self.assertRaisesRegex(ValueError, 'anchor'):
            self.plan()
        self.assertEqual((self.root / 'example.yaml').read_text(), original)

    def test_tag_only_yaml_sequence_gets_valid_digest(self):
        self.track('example.yaml', f'images:\n  - repository: {REPO}\n    tag: main\n')
        files, _, _ = self.plan()
        self.assertEqual(u.yaml.safe_load(files['example.yaml'])['images'][0]['digest'], NEW)

    def test_tagged_anchored_digest_fails_without_writing(self):
        self.track('example.yaml', f'image:\n  repository: {REPO}\n  digest: !!str &pin "{OLD}"\nother:\n  digest: *pin\n')
        with self.assertRaisesRegex(ValueError, 'anchor'):
            self.plan()

    def test_registry_reads_provenance_from_immutable_digest(self):
        metadata = {'Digest': NEW, 'Os': 'linux', 'Architecture': 'amd64',
                    'Labels': {'org.opencontainers.image.revision': REV,
                               'org.opencontainers.image.source': 'https://github.com/redhat-et/praxis-ai'}}
        with patch.object(u, 'inspect', side_effect=[{'Digest': NEW}, metadata]) as inspect:
            self.assertEqual(u.resolve(REPO)['revision'], REV)
            self.assertEqual([c.args[0] for c in inspect.call_args_list], [REPO + ':main', REPO + '@' + NEW])

    def test_registry_rejects_digest_mismatch_or_wrong_platform(self):
        for bad in [{'Digest': OLD, 'Os': 'linux', 'Architecture': 'amd64'},
                    {'Digest': NEW, 'Os': 'linux', 'Architecture': 'arm64'}]:
            with self.subTest(bad=bad), patch.object(u, 'inspect', side_effect=[{'Digest': NEW}, bad]):
                with self.assertRaises(ValueError):
                    u.resolve(REPO)

    def test_tag_only_definitions_are_not_silently_ignored(self):
        self.track('images.env', f'IMAGE={REPO}:main\n')
        files, changes, skipped = self.plan()
        self.assertIn(f'{REPO}:main@{NEW}', files['images.env'])


if __name__ == '__main__':
    unittest.main()
