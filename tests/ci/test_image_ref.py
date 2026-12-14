import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('image_ref', Path(__file__).resolve().parents[2] / 'scripts/ci/image_ref.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
PIN = 'quay.io/example/praxis@sha256:' + 'a' * 64


class ImageRefTests(unittest.TestCase):
    def read(self, text, name='PRAXIS_IMAGE'):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'install.py'
            path.write_text(text)
            return r.read_image(path, name)

    def test_reads_literal_without_executing_installer(self):
        self.assertEqual(self.read("raise RuntimeError('must not execute')\nPRAXIS_IMAGE = " + repr(PIN)), PIN)

    def test_rejects_missing_duplicate_dynamic_and_mutable_values(self):
        for text in ['', f'PRAXIS_IMAGE = {PIN!r}\nPRAXIS_IMAGE = {PIN!r}',
                     "PRAXIS_IMAGE = str('dynamic')", "PRAXIS_IMAGE = 'quay.io/example/praxis:main'"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.read(text)

    def test_actual_workflows_read_installer_pins_at_every_use(self):
        root = Path(__file__).resolve().parents[2]
        for filename, counts in [('pricetag-demo.yml', {'PUBLISHED_MAAS_IMAGE': 2, 'PRAXIS_IMAGE': 2}),
                                 ('pricetag-images.yml', {'PUBLISHED_MAAS_IMAGE': 1})]:
            text = (root / '.github/workflows' / filename).read_text()
            for name, count in counts.items():
                self.assertEqual(text.count('python3 scripts/ci/image_ref.py ' + name), count)
            self.assertNotIn('maas=quay.io/', text)
            self.assertNotIn('praxis=quay.io/', text)


if __name__ == '__main__':
    unittest.main()
