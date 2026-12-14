"""The local telemetry relay needs bounded writable receiver state."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('gateway_signals', (Path(__file__).resolve().parents[1] / 'gateway-signals.py'))
signals = importlib.util.module_from_spec(spec)
spec.loader.exec_module(signals)

class RelayRuntime(unittest.TestCase):
    def test_run_label_is_attached_to_the_praxis_scraper(self):
        config=signals.relay_configuration('this-run')
        jobs={job['job_name']:job['static_configs'][0] for job in
              config['receivers']['prometheus']['config']['scrape_configs']}
        self.assertEqual(jobs['praxis']['labels']['replica'],'this-run')
        self.assertEqual(jobs['praxis']['targets'],['127.0.0.1:9901'])
        self.assertEqual(jobs['pricetag-metering']['targets'],['127.0.0.1:9908'])

    def test_metrics_require_current_run_and_both_chains(self):
        def row(chain,run,value):return {'metric':{'cluster':chain,'replica':run},'value':[1,str(value)]}
        rows=[row('dashboard','current',10),row('metering','current',10)]
        self.assertTrue(signals.current_metrics(rows,'current'))
        for bad in ([],rows[:1],[row('dashboard','old',1000),row('metering','old',1000)],
                    rows+[row('metering','old',1000)],
                    [row('dashboard','current',9),rows[1]]):
            self.assertFalse(signals.current_metrics(bad,'current'))

    def test_offset_state_is_writable_and_bounded_without_host_mounts(self):
        args = signals.relay_runtime_options()
        self.assertIn('--read-only', args)
        self.assertIn('--cap-drop', args)
        self.assertIn('/positions:rw,noexec,nosuid,size=16m,mode=1777', args)
        self.assertNotIn('--volume', args)
        self.assertNotIn('--privileged', args)
        self.assertNotIn('--publish', args)

if __name__ == '__main__':
    unittest.main()
