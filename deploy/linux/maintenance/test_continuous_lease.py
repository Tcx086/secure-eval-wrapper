"""Bounded manual confirmations, real file locks/atomic state; no production services."""
from contextlib import ExitStack
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch
import continuous_lease as lease

source=Path(__file__).with_name('acquisition-maintenance-policy')
loader=importlib.machinery.SourceFileLoader('continuous_policy_test',str(source))
spec=importlib.util.spec_from_loader(loader.name,loader);policy=importlib.util.module_from_spec(spec);loader.exec_module(policy)

class Windows(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.path=self.root/'lease.json';self.config=self.root/'campaign.json'
        self.config.write_text(json.dumps(dict(campaign_id='test',config_path=str(self.config),state_root=str(self.root/'state'),profile=dict(mode='continuous'))))
        self.clock=types.SimpleNamespace(monotonic=lambda:1000.,time=lambda:100000.)
        self.boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        stack=ExitStack();self.addCleanup(stack.close)
        stack.enter_context(patch.object(lease,'trusted'))
        stack.enter_context(patch.object(lease.os,'geteuid',return_value=0))
    def issue(self,renew=False,hours=1):
        return lease.issue(self.config,hours,'explicit operator confirmation',renew=renew,path=self.path,clock=self.clock,inspect=lambda:dict(ActiveState='active',InvocationID='invocation'))
    def test_grant_has_finite_drain_and_does_not_renew_on_read(self):
        value=self.issue();before=self.path.read_bytes()
        self.assertEqual(value['stop_monotonic'],4300)
        self.assertEqual(value['expires_monotonic'],4600)
        self.assertEqual(lease.read_window(self.path,self.boot,1001),value)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(self.path.stat().st_mode&0o777,0o644)
    def test_manual_renewal_requires_same_live_invocation_and_keeps_audit(self):
        value=self.issue();value['invocation_id']='invocation';lease.save(self.path,value)
        self.clock.monotonic=lambda:1100.;self.clock.time=lambda:100100.
        renewed=self.issue(renew=True,hours=2)
        self.assertEqual(renewed['generation'],2)
        self.assertEqual(renewed['expires_monotonic'],8300)
        self.assertEqual(len(self.path.with_suffix('.confirmations.jsonl').read_text().splitlines()),2)
    def test_expired_or_changed_campaign_cannot_be_reanimated(self):
        value=self.issue();value['invocation_id']='invocation';lease.save(self.path,value)
        self.clock.monotonic=lambda:value['stop_monotonic']
        with self.assertRaisesRegex(ValueError,'Expired'):self.issue(renew=True)
        self.clock.monotonic=lambda:1100
        changed=json.loads(self.config.read_text());changed['campaign_id']='different';self.config.write_text(json.dumps(changed))
        with self.assertRaises(ValueError):self.issue(renew=True)
    def test_new_boot_never_resumes_old_maintenance_confirmation(self):
        value=self.issue()
        self.assertIsNone(lease.validate(value,'new-boot',1100))
        self.assertIsNone(lease.validate(value,self.boot,999))
    def test_ttl_invalid_data_and_unprivileged_confirmation_rejected(self):
        for hours in (0,193,True):
            with self.assertRaises(ValueError):self.issue(hours=hours)
        with patch.object(lease.os,'geteuid',return_value=1000),self.assertRaisesRegex(ValueError,'Root'):self.issue()
        value=self.issue()
        for delta in (dict(expires_monotonic=float('inf')),dict(units=['another.service']),dict(expires_monotonic=1e20)):
            with self.assertRaises(ValueError):lease.validate({**value,**delta},self.boot,1100)
    def test_infinite_controller_is_held_only_until_explicit_lease_expiry(self):
        value=self.issue()
        unit=dict(Id='microstructure-campaign.service',ActiveState='active',ActiveEnterTimestampMonotonic='1000000000',RuntimeMaxUSec='infinity')
        self.assertFalse(policy.decide({},[unit],None,self.boot,1100,100100,value)['allow_maintenance'])
        self.assertTrue(policy.decide({},[unit],None,self.boot,4600,103600,value)['allow_maintenance'])
        self.assertTrue(policy.decide({},[{**unit,'ActiveState':'inactive'}],None,self.boot,1100,100100,value)['allow_maintenance'])
    def test_finite_owner_window_is_capped_by_confirmation_even_while_stopping(self):
        value=self.issue()
        unit=dict(Id='microstructure-collector.service',ActiveState='deactivating',ActiveEnterTimestampMonotonic='1000000000',RuntimeMaxUSec='26h')
        result=policy.decide({},[unit],None,self.boot,1100,100100,value)
        self.assertEqual(result['windows'][0]['deadline_monotonic'],4600)


class ContinuousPreflight(unittest.TestCase):
    def setUp(self):
        from test_policy import PreflightTests, policy as original_policy, unit
        self.policy=original_policy
        fixture=PreflightTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.unit=unit
        boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self.window=dict(version=1,units=list(lease.UNITS),campaign_id='test',config_sha256='a'*64,
            reason='explicit confirmation',boot_id=boot,issued_monotonic=100,stop_monotonic=700,
            expires_monotonic=1000,issued_unix=900,expires_unix=1800)
    def test_missing_module_cannot_admit_capture_and_does_not_disable_updates_forever(self):
        with patch.object(self.policy,'LEASE_AVAILABLE',False):
            with self.assertRaisesRegex(ValueError,'module missing'):
                self.policy.preflight('microstructure-campaign.service',180,True)
            config={'installed_at_unix':900,'query_failure_defer_until_unix':1100}
            with patch.object(self.policy,'secure_read',return_value=config),patch.object(self.policy,'validate_config'):
                self.assertFalse(self.policy.evaluate()['allow_maintenance'])
                with patch.object(self.policy.time,'time',return_value=1100):
                    self.assertTrue(self.policy.evaluate()['allow_maintenance'])

    def test_only_explicit_lease_admits_infinite_controller_and_caps_hard_deadline(self):
        self.fixture.units=[self.unit('microstructure-campaign.service',limit='infinity')]
        with patch.object(self.policy.lease,'read_window',return_value=self.window):
            report=self.policy.preflight('microstructure-campaign.service',180,True)
            self.assertEqual(report['policy']['windows'][0]['deadline_monotonic'],1000)
        with patch.object(self.policy.lease,'read_window',return_value=None),self.assertRaisesRegex(ValueError,'finite'):
            self.policy.preflight('microstructure-campaign.service',180,True)
    def test_old_fixed_fallback_can_only_be_extended_by_current_explicit_confirmation(self):
        self.fixture.config['query_failure_defer_until_unix']=1050
        with patch.object(self.policy.lease,'read_window',return_value=self.window):
            self.assertEqual(self.policy.preflight('microstructure-collector.service',100,True)['result'],'PASS')
        with patch.object(self.policy.lease,'read_window',return_value=None),self.assertRaisesRegex(ValueError,'query-failure'):
            self.policy.preflight('microstructure-collector.service',100,True)

if __name__=='__main__':unittest.main()
