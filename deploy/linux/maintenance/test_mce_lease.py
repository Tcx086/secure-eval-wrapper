"""Shared-helper compatibility only; no MCE source qualification or live acquisition."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_policy import policy


def unit(name, state='active'):
    return dict(Id=name, ActiveState=state, MainPID='123' if state=='active' else '0',
                InvocationID=name, Restart='no', RuntimeMaxUSec='infinity',
                ActiveEnterTimestampMonotonic='100000000', InactiveExitTimestampMonotonic='100000000')


class SharedCompatibility(unittest.TestCase):
    def setUp(self):
        self.m=policy.mce
        self.session={'contract':'MCE_CONTINUOUS_SESSION_V1','session_id':'compatibility'}
        self.state={'session':self.session,'stop':None,'authority':dict(
            contract='MCE_MAINTENANCE_LEASE_V1',session_hash=self.m.lease_digest(self.session),
            generation=1,boot_id='boot',issued_monotonic=100,issued_unix=1000,
            expires_monotonic=604900,expires_unix=605800,
            review_issued_monotonic=100,review_issued_unix=1000,
            review_until_monotonic=2419300,review_until_unix=2420200,
            owner_invocation=self.m.OWNER,guard_invocation=self.m.GUARD)}
        self.mce=[unit(self.m.OWNER),unit(self.m.GUARD)]
        self.factory=[unit('microstructure-collector.service')]
        self.lease=dict(version=1,units=list(policy.lease.UNITS),campaign_id='factory',config_sha256='f'*64,
                        boot_id='boot',issued_monotonic=100,stop_monotonic=700,expires_monotonic=1000,
                        issued_unix=1000,expires_unix=1900,reason='Independent Factory fixture')

    def decide(self, units, now=200):
        with patch.object(self.m,'read_state',return_value=copy.deepcopy(self.state)):
            return policy.decide({},units,None,'boot',now,now+900,self.lease)

    def test_canonical_source_pins_the_exact_independent_consumer(self):
        module=Path(__file__).with_name('mce_continuous_lease.py')
        self.assertEqual(policy.MCE_CONSUMER_SHA256,hashlib.sha256(module.read_bytes()).hexdigest())
        self.assertTrue(policy.MCE_AVAILABLE)
        self.assertEqual('0000000000000000000000000000000000000000',self.m.COMMIT)
        self.assertEqual(8*86400,self.m.MAX_LEASE)
        self.assertEqual(28*86400,self.m.MAX_REVIEW)

    def test_changed_host_module_rejected_before_any_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);marker=root/'EXECUTED';candidate=root/'module.py'
            candidate.write_text('from pathlib import Path\nPath('+repr(str(marker))+').touch()\n')
            with self.assertRaisesRegex(ValueError,'canonical release'):
                policy.load_mce_consumer(candidate)
            self.assertFalse(marker.exists())

    def test_factory_only_and_mce_only_use_separate_windows(self):
        self.assertEqual([1000],[w['deadline_monotonic'] for w in self.decide(self.factory)['windows']])
        self.assertEqual({604900},{w['deadline_monotonic'] for w in self.decide(self.mce)['windows']})

    def test_concurrent_windows_expire_independently(self):
        self.assertEqual(3,len(self.decide(self.factory+self.mce)['windows']))
        at_factory_expiry=self.decide(self.factory+self.mce,1000)
        self.assertEqual({self.m.OWNER,self.m.GUARD},{w['unit'] for w in at_factory_expiry['windows']})
        self.assertTrue(self.decide(self.factory+self.mce,604900)['allow_maintenance'])

    def test_mce_stop_drain_does_not_revoke_or_extend_factory_lease(self):
        self.state['stop']=dict(boot_id='boot',monotonic=190,authority_generation=1)
        result=self.decide(self.factory+self.mce)
        deadlines={w['unit']:w['deadline_monotonic'] for w in result['windows']}
        self.assertEqual(1000,deadlines['microstructure-collector.service'])
        self.assertEqual(340,deadlines[self.m.OWNER])
        self.assertEqual(['microstructure-collector.service'],[w['unit'] for w in self.decide(self.factory+self.mce,340)['windows']])

    def test_stopped_systems_and_rebooted_mce_never_resurrect_a_hold(self):
        self.assertTrue(self.decide([unit(u['Id'],'inactive') for u in self.factory+self.mce])['allow_maintenance'])
        self.state['authority']['boot_id']='previous-boot'
        self.assertEqual(['microstructure-collector.service'],[w['unit'] for w in self.decide(self.factory+self.mce)['windows']])

    def test_installer_backs_up_and_restores_the_shared_consumer(self):
        source=Path(__file__).with_name('install.py')
        spec=importlib.util.spec_from_file_location('compatibility_installer',source)
        installer=importlib.util.module_from_spec(spec);spec.loader.exec_module(installer)
        self.assertEqual('mce_continuous_lease.py',installer.FILES['/usr/local/libexec/mce_continuous_lease.py'])
        self.assertEqual('continuous_lease.py',installer.FILES['/usr/local/libexec/continuous_lease.py'])


if __name__=='__main__':unittest.main()
