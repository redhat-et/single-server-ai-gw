"""Fixture failures must not skip later owned-resource cleanup."""
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock,patch

HERE=Path(__file__).resolve().parents[1]


def load(name):
    spec=importlib.util.spec_from_file_location('cleanup_'+name,HERE/(name+'.py'))
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


class Cleanup(unittest.TestCase):
    def test_all_resources_attempted_after_failure_or_timeout(self):
        for name in ('redaction','telemetry-runtime'):
            module=load(name)
            with patch.object(module.subprocess,'run',side_effect=[subprocess.TimeoutExpired('podman',10),Mock(returncode=1),Mock(returncode=0)]) as run:
                with self.assertRaisesRegex(RuntimeError,'cleanup incomplete'):
                    module.cleanup('owned',['secret-a','secret-b'],True)
            self.assertEqual(run.call_count,3)
            self.assertEqual(run.call_args_list[-1].args[0],['podman','secret','rm','secret-a'])
            self.assertTrue(all(call.kwargs['timeout']<=15 for call in run.call_args_list))

    def test_perses_oom_diagnostic_only_reports_owned_state(self):
        module=load('telemetry-runtime')
        start=Mock(returncode=1,stdout=b'CHECK: Perses provisioning\nprivate stdout\n',
                   stderr=b'private stderr')
        for state,message in ((Mock(returncode=0,stdout=b'true\n'),'Perses was OOM-killed'),
                              (subprocess.TimeoutExpired('podman',5),'exit 1')):
            with self.subTest(message=message), redirect_stdout(io.StringIO()) as out, \
                 patch.object(module.subprocess,'run',side_effect=[start,state]) as run:
                with self.assertRaisesRegex(RuntimeError,message):
                    module.command('run','--name','owned-client')
                self.assertEqual(out.getvalue(),'CHECK: Perses provisioning\n')
                self.assertEqual(run.call_args.args[0],
                                 ['podman','inspect','--format','{{.State.OOMKilled}}','owned-perses'])

    def test_cleanup_keeps_the_primary_fixture_failure(self):
        module=load('telemetry-runtime')
        primary=RuntimeError('primary telemetry failure')
        with patch.object(module,'command',side_effect=primary), \
             patch.object(module,'cleanup',side_effect=RuntimeError('cleanup incomplete')), \
             redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(RuntimeError) as failure:
                module.main()
        self.assertIs(failure.exception,primary)
        self.assertIn('cleanup incomplete',err.getvalue())


if __name__=='__main__':unittest.main()
