#!/usr/bin/env python3
"""The gateway agent must not expose receivers or send telemetry without TLS."""
import importlib.util
import json
from pathlib import Path
import tempfile
import shlex
import unittest
from unittest.mock import patch
import yaml

spec=importlib.util.spec_from_file_location('agent',(Path(__file__).resolve().parents[1] / 'telemetry-agent.py'))
agent=importlib.util.module_from_spec(spec);spec.loader.exec_module(agent)

class Agent(unittest.TestCase):
    def test_installed_gateway_selects_its_metrics_listener(self):
        # prepare.py selects this admin setting from image provenance, including
        # digest-pinned overrides. Legacy experimental images omit it.
        for admin, expected in (({'metrics_address':'127.0.0.1:9902'},'127.0.0.1:9902'),
                                ({},'127.0.0.1:9901')):
            with self.subTest(admin=admin), tempfile.TemporaryDirectory() as d:
                root=Path(d);(root/'gateway').mkdir()
                (root/'gateway/gateway.json').write_text(json.dumps({'admin':admin}))
                output=root/'relay'
                argv=['telemetry-agent.py','--observability-private-ip','10.0.0.20',
                      '--gateway-directory',str(root),'--output',str(output)]
                with patch('sys.argv',argv):agent.main()
                jobs=yaml.safe_load((output/'collector.yaml').read_text())['receivers']['prometheus']['config']['scrape_configs']
                self.assertEqual(jobs[0]['static_configs'][0]['targets'],[expected])
                self.assertEqual(jobs[1]['static_configs'][0]['targets'],['pricetag-metering:9902'])

    def test_invalid_installed_gateway_creates_no_relay_inputs(self):
        for config in (None,'not-json','[]','{"admin":null}',
                       '{"admin":{"metrics_address":"0.0.0.0:9902"}}',
                       '{"admin":{"metrics_address":"169.254.169.254:80"}}'):
            with self.subTest(config=config), tempfile.TemporaryDirectory() as d:
                root=Path(d);(root/'gateway').mkdir()
                if config is not None:(root/'gateway/gateway.json').write_text(config)
                output=root/'relay'
                with patch('sys.argv',['telemetry-agent.py','--observability-private-ip','10.0.0.20',
                                      '--gateway-directory',str(root),'--output',str(output)]):
                    with self.assertRaises((ValueError,OSError)):agent.main()
                self.assertFalse(output.exists())

    def test_validation_has_bounded_storage_without_network_or_persistent_mounts(self):
        script=(Path(__file__).resolve().parents[1]/'install-telemetry-agent').read_text()
        command=script.split('as_service podman run ',1)[1].split('>/dev/null',1)[0]
        args=shlex.split(command.replace('\\\n',' '))
        self.assertIn('--read-only',args)
        self.assertEqual(args[args.index('--network')+1],'none')
        self.assertEqual(args[args.index('--cap-drop')+1],'all')
        self.assertEqual(args[args.index('--security-opt')+1],'no-new-privileges')
        self.assertNotIn('--volume',args)
        self.assertNotIn('-v',args)
        self.assertEqual(args[args.index('--tmpfs')+1],
                         '/positions:rw,noexec,nosuid,nodev,size=1m,mode=0755')
        self.assertIn('validate',args)

    def test_unique_host_alias_propagates_to_scrapes_and_host_sampler(self):
        for alias in ('gateway-1','gateway-2'):
            with tempfile.TemporaryDirectory() as d:
                root=Path(d);agent.configure(root,'10.0.0.20',alias)
                config=yaml.safe_load((root/'collector.yaml').read_text())
                for job in config['receivers']['prometheus']['config']['scrape_configs']:
                    self.assertEqual(job['static_configs'][0]['labels'],{'host':alias})
                self.assertIn('--host-id '+alias,(root/'systemd/enmaas-host-metrics.service').read_text())
        for alias in ('', 'private.example', 'a'*41, 'a\nExecStart=bad'):
            with self.assertRaises(ValueError):agent.configuration('10.0.0.20',alias)

    def test_private_receivers_and_verified_client_identity(self):
        config=agent.configuration('10.0.0.20')
        self.assertEqual(config['receivers']['otlp']['protocols']['grpc']['endpoint'],'127.0.0.1:4317')
        export=config['exporters']['otlphttp/remote']
        self.assertEqual(export['endpoint'],'https://10.0.0.20:24443')
        self.assertNotIn('insecure',export['tls'])
        self.assertNotIn('insecure_skip_verify',export['tls'])
        self.assertEqual(export['sending_queue']['queue_size'],256)
        self.assertEqual(set(config['service']['pipelines']),{'metrics','traces','logs'})
        statements=str(config['processors']['transform']['metric_statements'])
        for label in ('cluster','route','listener','endpoint','method','status_class','filter','phase','quantile'):
            self.assertIn(chr(34)+label+chr(34),statements)
        jobs=config['receivers']['prometheus']['config']['scrape_configs']
        self.assertEqual([j['static_configs'][0]['targets'] for j in jobs],
                         [['127.0.0.1:9902'],['pricetag-metering:9902']])

    def test_log_access_and_size_are_explicitly_bounded(self):
        config=agent.configuration('10.0.0.20')
        receivers=config['service']['pipelines']['logs']['receivers']
        self.assertEqual(len(receivers),3)
        for receiver in receivers:
            settings=config['receivers'][receiver]
            self.assertEqual(settings['max_log_size'],'64KiB')
            self.assertEqual(settings['start_at'],'end')
            self.assertFalse(settings['include_file_path'])
            self.assertIs(settings['operators'][0]['add_metadata_from_filepath'],False)
            self.assertNotIn('*',settings['include'][0])
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);agent.configure(root,'10.0.0.20')
            for name in ('pricetag-gateway','pricetag-metering','pricetag-maas'):
                dropin=(root/(name+'-logs.conf')).read_text()
                self.assertIn('LogOpt=max-size=10mb',dropin)
                self.assertIn(name+'.log',dropin)
            self.assertFalse((root/'systemd/enmaas-journal-logs.service').exists())

    def test_no_arbitrary_endpoint_or_cleartext_transport(self):
        for value in ('http://example.test','example.test','10.0.0.20:443','127.0.0.1','0.0.0.0','224.0.0.1','169.254.1.2','192.0.2.20'):
            with self.assertRaises(ValueError):agent.configuration(value)

    def test_rootless_unit_shares_only_gateway_network(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);agent.configure(root,'10.0.0.20')
            unit=(root/'quadlets/lab-gateway-telemetry.container').read_text()
            self.assertIn('Network=container:pricetag-gateway',unit)
            self.assertIn('DropCapability=all',unit)
            self.assertIn('NoNewPrivileges=true',unit)
            self.assertNotIn('PublishPort',unit)
            self.assertIn('Volume=%h/.local/share/enmaas-telemetry-logs:/logs:ro,z',unit)
            self.assertIn('User=0:0',unit)
            self.assertNotIn('/var/log/journal',unit)
            self.assertNotIn('privileged',unit.lower())
            dropin=(root/'gateway-telemetry.conf').read_text()
            self.assertNotIn('OTEL_EXPORTER_OTLP_ENDPOINT',dropin)
            sampler=(root/'systemd/enmaas-host-metrics.service').read_text()
            self.assertIn('User=praxis-svc',sampler)
            self.assertIn('LoadCredential=client.key:',sampler)
            self.assertIn('IPAddressDeny=any',sampler)
            self.assertIn('IPAddressAllow=10.0.0.20/32',sampler)
            self.assertNotIn('Environment=PASSWORD',sampler)
            self.assertEqual(yaml.safe_load((root/'collector.yaml').read_text()),agent.configuration('10.0.0.20'))

if __name__=='__main__':unittest.main()
