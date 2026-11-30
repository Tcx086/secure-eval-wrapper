import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('derivatives_launch', Path(__file__).with_name('launch.py'))
launch = importlib.util.module_from_spec(spec); spec.loader.exec_module(launch)


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.campaign = dict(campaign_id='fresh',state_root=str(self.root),profile=dict(mode='continuous'),
                             supplementary_derivatives=str(launch.CONFIG),template=dict(expected_commit='a'*40))
        base='/srv/microstructure/hot/supplementary-derivatives-v1/sessions/fresh'
        self.config=dict(version=1,mode='CONTINUOUS',campaign_id='fresh',source_sha='a'*40,
                         root=base+'/published',factual_root=base+'/factual',staging_root=base+'/staging',dataset_root=base+'/published',
                         python='/opt/microstructure-venvs/'+'a'*40+'/bin/python',minimum_free_bytes=53687091200,
                         historical_enabled=False,liquidation_enabled=False)

    def test_only_fresh_bound_continuous_profile_is_admitted(self):
        launch.validate(self.config,self.campaign)
        for k,v in [('root','/tmp/wrong'),('mode','BOUNDED'),('source_sha','b'*40),('historical_enabled',True),('liquidation_enabled',True),('minimum_free_bytes',1)]:
            with self.subTest(key=k),self.assertRaises(ValueError): launch.validate({**self.config,k:v},self.campaign)

    def test_parent_lease_invocation_expiry_and_review_are_all_required(self):
        window=dict(boot_id='boot',stop_monotonic=200,campaign_id='fresh',config_sha256='hash',invocation_id='guard')
        guard=dict(ActiveState='active',InvocationID='guard'); native=dict(ActiveState='active',MainPID='123')
        auth=dict(campaign_sha256='hash',maintenance_review=dict(boot_id='boot',until_monotonic=300))
        def check(w=window,g=guard,n=native,a=auth):
            with patch.object(launch.hashlib,'sha256',return_value=type('Hash',(),{'hexdigest':lambda s:'hash'})()),patch.object(Path,'read_bytes',return_value=b'campaign'):
                launch.live_parent(self.config,self.campaign,w,g,n,a,'boot',100)
        check()
        for w in [{**window,'stop_monotonic':100},{**window,'invocation_id':'other'},{**window,'config_sha256':'other'},None]:
            with self.assertRaises(ValueError):check(w=w)
        with self.assertRaises(ValueError):check(n={**native,'ActiveState':'inactive'})
        with self.assertRaises(ValueError):check(a={**auth,'maintenance_review':dict(boot_id='boot',until_monotonic=100)})
        (self.root/'SAFETY-STOP.json').write_text('{}')
        with self.assertRaises(ValueError):check()

    def test_service_is_independent_parent_bound_and_not_boot_enabled(self):
        unit=Path(__file__).with_name('microstructure-derivatives.service').read_text()
        for item in ['PartOf=microstructure-campaign.service','RuntimeMaxSec=infinity','Restart=no','MemoryMax=768M','CPUQuota=25%','TimeoutStopSec=150']:
            self.assertIn(item,unit)
        self.assertNotIn('[Install]',unit)
        self.assertNotIn('Requires=microstructure-collector.service',unit)


if __name__=='__main__':unittest.main()
