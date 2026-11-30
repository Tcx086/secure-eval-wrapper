import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('mce_observer',Path(__file__).parents[1]/'mce_observer.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/m.DEFAULT_ROOT.name;self.root.mkdir()
        self.write('manifest.json',{'state_root':str(self.root),'instance':self.root.name,'storage_uuid':'expected'})
        self.write('control/session.json',{'session_id':'test-session','release_hash':'a'*40})
        self.write('config.json',{'sources':[{'source_id':'public','canonical_name':'Public source','enabled':True,'source_url':'SECRET_CONTACT','refresh_seconds':60},{'source_id':'blocked','enabled':False}]})

    def write(self,name,data):
        path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(data))

    def run_command(self,args):
        if args[0]=='systemctl':return 'Id=mce-continuous-v1-owner.service\nMainPID=0\nActiveState=inactive\nMemoryCurrent=18446744073709551615\n\nId=mce-continuous-v1-guard.service\nMainPID=0\nActiveState=inactive\n'
        return json.dumps({'filesystems':[{'target':str(self.root.parent),'uuid':'wrong','fstype':'ext4'}]})

    def test_prepared_is_not_live_and_storage_identity_is_required(self):
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['state'],'AWAITING_AUTHORIZATION')
        self.assertEqual(value['source_enabled'],1);self.assertIsNone(value['resources']['memory_current'])
        self.assertEqual(value['storage']['state'],'UNKNOWN');self.assertNotIn('available_bytes',value['storage'])
        self.assertEqual(value['sources'][0]['last_cycle_status'],'NOT_STARTED')

    def test_private_values_are_never_projected(self):
        self.write('control/authority.json',{'reason':'SECRET_CONTACT','token':'SECRET_CONTACT'})
        self.write('control/STOP.json',{'reason':'SECRET_CONTACT'})
        self.write('runs/status.json',{'session_id':'test-session','at':'test','error':'SECRET_CONTACT','source_checks':[{'source_id':'public','status':'SUCCESS','added':0,'error':'SECRET_CONTACT'}],'publication':{'snapshot_id':'state-1','status':'NO_STATE_CHANGE','raw':'SECRET_CONTACT'}})
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['state'],'STOPPED');self.assertNotIn('SECRET_CONTACT',json.dumps(value))
        self.assertEqual(value['last_cycle_added'],None)
        self.assertEqual(value['sources'][0]['last_cycle_added'],0)

    def test_symlink_and_oversized_metadata_rejected(self):
        path=self.root/'guard/status.json';path.parent.mkdir();path.symlink_to('/etc/passwd')
        with self.assertRaisesRegex(ValueError,'LINKED'):m.read(self.root,'guard/status.json')
        path.unlink();path.write_text('x'*20)
        with self.assertRaisesRegex(ValueError,'LIMIT'):m.read(self.root,'guard/status.json',limit=10)

    def test_new_session_does_not_inherit_previous_runtime(self):
        self.write('runs/status.json',{'session_id':'old-session','observations_added':999,'source_checks':[{'source_id':'public','status':'SUCCESS'}]})
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertIsNone(value['last_cycle_added']);self.assertEqual(value['sources'][0]['last_cycle_status'],'NOT_STARTED')

    def test_cpu_rate_requires_same_invocation_and_bounded_sample_interval(self):
        def run(args):
            if args[0]=='systemctl':return 'Id=mce-continuous-v1-owner.service\nMainPID=7\nActiveState=active\nInvocationID=new\nCPUUsageNSec=3000000000\n'
            return self.run_command(args)
        old={'invocation':'old','at':999,'cpu_ns':0}
        value,previous=m.observe(self.root,old,run=run,now=1000);self.assertIsNone(value['resources']['cpu_percent'])
        previous.update(at=999,cpu_ns=2000000000)
        value,_=m.observe(self.root,previous,run=run,now=1000);self.assertEqual(value['resources']['cpu_percent'],100)

    def receipts(self, rows, *, contract_hash=None, trailing=''):
        session=json.loads((self.root/'control/session.json').read_text())
        key=hashlib.sha256(json.dumps(session,sort_keys=True,ensure_ascii=False,separators=(',', ':')).encode()).hexdigest()
        self.write('runs/days/1970-01-01/contract.json',{'session_id':session['session_id'],'session_hash':contract_hash or key,'utc_day':'1970-01-01'})
        (self.root/'runs/days/1970-01-01/receipts.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows)+trailing)

    def cycle(self, *, at='1970-01-01T00:15:00Z', status='SUCCESS', **check):
        return {'session_id':'test-session','at':at,'source_checks':[{'source_id':'public','status':status,'attempted':True,'added':3,**check}]}

    def idle(self, *, status='RUNNING', count=1):
        self.write('runs/status.json',{'session_id':'test-session','status':status,'outcomes':{'NOT_DUE':count},'source_checks':[]})

    def test_idle_cycle_recovers_real_attempt_and_survives_observer_restart(self):
        self.receipts([self.cycle()]);self.idle()
        value,cache=m.observe(self.root,None,run=self.run_command,now=1000)
        row=value['sources'][0]
        self.assertEqual(row['last_cycle_status'],'NOT_DUE')
        self.assertEqual(row['last_attempt_status'],'SUCCESS')
        self.assertEqual(row['last_attempt_recorded_at'],'1970-01-01T00:15:00Z')
        self.assertEqual(row['last_attempt_added'],3)
        self.receipts([])
        # The real observer persists this exact cache as JSON between processes.
        value,_=m.observe(self.root,json.loads(json.dumps(cache)),run=self.run_command,now=1030)
        self.assertEqual(value['sources'][0]['last_attempt_status'],'SUCCESS')

    def test_new_failure_replaces_retained_success_without_private_diagnostics(self):
        self.receipts([self.cycle(),self.cycle(at='1970-01-01T00:16:00Z',status='RATE_LIMITED',added=0,error='SECRET_CONTACT')]);self.idle()
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['sources'][0]['last_attempt_status'],'RATE_LIMITED')
        self.assertEqual(value['sources'][0]['last_attempt_added'],0)
        self.assertNotIn('SECRET_CONTACT',json.dumps(value))

    def test_no_attempt_is_not_success_and_pause_is_not_not_due(self):
        self.idle(status='PAUSED')
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['sources'][0]['last_cycle_status'],'PAUSED')
        self.assertEqual(value['sources'][0]['last_attempt_status'],'NO_RECORDED_ATTEMPT')
        self.idle(status='STOPPED_WITH_EVIDENCE')
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['sources'][0]['last_cycle_status'],'STOPPED')
        self.idle(count=2)
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['sources'][0]['last_cycle_status'],'NOT_CHECKED')

    def test_new_session_identity_rejects_old_cache_and_contract(self):
        self.receipts([self.cycle()]);self.idle()
        _,cache=m.observe(self.root,None,run=self.run_command,now=1000)
        self.write('control/session.json',{'session_id':'test-session','prepared_at':'new-session','release_hash':'a'*40})
        value,_=m.observe(self.root,cache,run=self.run_command,now=1030)
        self.assertEqual(value['sources'][0]['last_attempt_status'],'NO_RECORDED_ATTEMPT')
        self.assertTrue(value['source_history_limited'])

    def test_foreign_future_partial_and_not_due_records_never_become_attempts(self):
        self.receipts([{**self.cycle(),'session_id':'foreign'},self.cycle(at='1970-01-01T01:00:00Z'),self.cycle(status='NOT_DUE',attempted=False)],trailing=json.dumps(self.cycle()))
        self.idle()
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertEqual(value['sources'][0]['last_attempt_status'],'NO_RECORDED_ATTEMPT')

    def test_receipt_tail_is_bounded_and_symlink_refused_without_losing_cycle(self):
        self.receipts([self.cycle()]);self.idle()
        path=self.root/'runs/days/1970-01-01/receipts.jsonl'
        path.write_text('x'*600000+'\n'+json.dumps(self.cycle())+'\n')
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertTrue(value['source_history_limited'])
        self.assertEqual(value['sources'][0]['last_attempt_status'],'SUCCESS')
        path.unlink();path.symlink_to('/etc/passwd')
        value,_=m.observe(self.root,None,run=self.run_command,now=1000)
        self.assertTrue(value['source_history_limited'])
        self.assertEqual(value['sources'][0]['last_attempt_status'],'NO_RECORDED_ATTEMPT')


if __name__=='__main__':unittest.main()
