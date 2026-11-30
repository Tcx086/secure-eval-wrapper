"""Continuous campaign control tests; no production start or clock/network change."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import socket
import sys
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import Mock,patch
import collector_campaign as campaign
import linux_collector

class Continuous(unittest.TestCase):
    def setUp(self):
        campaign.STOP.clear();self.addCleanup(campaign.STOP.clear)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'evidence').mkdir()
        self.settings=dict(version=1,mode='continuous',duration_seconds=None,segment_seconds=86400,
            finalization_seconds=3600,shutdown_seconds=120,recovery_backoff_seconds=30,
            maximum_owner_recoveries=0,observation_seconds=10,minimum_evidence_free_bytes=53687091200,
            temperature_policy='MONITOR_ONLY_NO_SOFTWARE_TEMPERATURE_CUTOFF')
        self.config=dict(campaign_id='test',config_path=str(self.root/'config.json'),state_root=str(self.root),evidence=str(self.root/'evidence'),profile=self.settings,authorization=str(self.root/'auth.json'))
        (self.root/'config.json').write_text(json.dumps(self.config))
        (self.root/'state.json').write_text(json.dumps(dict(status='RUNNING',authorization_id='auth',end_utc_ms=None,segments=[])))
    def test_children_cannot_inherit_owner_notification_authority(self):
        address=str(self.root/'notify.sock')
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(address);server.settimeout(1)
            with patch.dict(os.environ, NOTIFY_SOCKET=address, WATCHDOG_PID=str(os.getpid()),
                            WATCHDOG_USEC='2000000', CAMPAIGN_TEST_VALUE='retained'):
                value=json.loads(campaign.execute([sys.executable,'-c',
                    'import os,json;print(json.dumps(dict(os.environ)))']))
                for key in ('NOTIFY_SOCKET','WATCHDOG_PID','WATCHDOG_USEC'):
                    self.assertNotIn(key,value)
                self.assertEqual(value['CAMPAIGN_TEST_VALUE'],'retained')
                campaign.notify('WATCHDOG=1')
                self.assertEqual(server.recv(1024),b'WATCHDOG=1')
                config={'template':{'service_user':'fixture','python':sys.executable},
                        'collector_config':'fixture.json'}
                with patch.object(campaign.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')) as run:
                    campaign.service_user(config,'preflight.py')
                    environment=run.call_args.kwargs['env']
                    self.assertNotIn('NOTIFY_SOCKET',environment)
                    self.assertEqual(environment['COLLECTOR_CONFIG'],'fixture.json')

    def test_continuous_business_lifetime_has_no_24h_or_7d_end_but_each_native_run_is_bounded(self):
        campaign.profile(self.settings)
        state=dict(end_utc_ms=None)
        for day in (0,1,7,8,365,36500):
            self.assertEqual(campaign.choose_segment(state,self.settings,'boot',day*86400,day*86400),86400)
        with self.assertRaises(ValueError):campaign.profile({**self.settings,'segment_seconds':86401})
        with self.assertRaises(ValueError):campaign.profile({**self.settings,'duration_seconds':604800})
    def test_last_native_window_reserves_full_certification_finalization_before_update_release(self):
        state=dict(end_utc_ms=None)
        with patch.object(campaign,'confirmed_window',return_value=dict(stop_monotonic=10000)):
            self.assertEqual(campaign.next_segment_seconds(self.config,state,'boot',0,100),6150)
            self.assertEqual(campaign.next_segment_seconds(self.config,state,'boot',0,9500),0)
        with patch.object(campaign,'confirmed_window',return_value=dict(stop_monotonic=100000)):
            self.assertEqual(campaign.next_segment_seconds(self.config,state,'boot',0,100),86400)

    def test_operator_stop_latches_before_service_commands_and_cannot_start_a_new_owner(self):
        calls=[]
        def execute(args,*_):
            self.assertTrue((self.root/'SAFETY-STOP.json').exists())
            self.assertEqual(json.loads((self.root/'state.json').read_text())['status'],'STOPPED')
            calls.append(args);return ''
        with patch.object(campaign.os,'geteuid',return_value=0),patch.object(campaign,'execute',side_effect=execute):campaign.stop(self.config)
        self.assertTrue(all('start' not in call for call in calls))
        self.assertIn(['systemctl','stop',campaign.TARGET],calls)
        self.assertEqual(json.loads((self.root/'SAFETY-STOP.json').read_text())['reason'],'OPERATOR_STOP')
    def test_expiry_drains_owned_fixture_and_records_maintenance_due_without_pass(self):
        marker=self.root/'drained'
        process=subprocess.Popen(['python3','-c',"import pathlib,signal,time,sys; p=pathlib.Path(sys.argv[1]);signal.signal(signal.SIGTERM,lambda *a:(p.write_text('durable'),sys.exit(0)));print('ready',flush=True);time.sleep(30)",str(marker)],stdout=subprocess.PIPE,text=True)
        self.assertEqual(process.stdout.readline().strip(),'ready')
        self.addCleanup(lambda: process.poll() is None and process.kill())
        auth=dict(campaign_sha256=campaign.digest(self.config['config_path']),authorization_id='auth')
        monitor=types.SimpleNamespace(sample=lambda *_:{},temperatures=lambda:[],topology={},fds={})
        def stop_child(args,**kwargs):
            self.assertNotIn('start',args)
            if args[:2]==['systemctl','stop'] and process.poll() is None:process.terminate();process.wait(timeout=5)
            return subprocess.CompletedProcess(args,0)
        with ExitStack() as stack:
            for target,name,value in [
                (campaign.os,'geteuid',lambda:0),(campaign,'trusted',lambda _:auth),
                (campaign,'properties',lambda _:dict(MainPID='0',ControlPID='0',ControlGroup='',InvocationID='invocation')),
                (campaign,'confirmed_window',lambda _:dict(stop_monotonic=0)),
                (campaign.lease,'bind',lambda *_:None),(campaign,'telemetry',lambda _:monitor),
                (campaign,'notify',lambda _:None),(campaign,'control',lambda *_:None),
                (campaign.subprocess,'run',stop_child)]:stack.enter_context(patch.object(target,name,value))
            campaign.guard(self.config)
        self.assertTrue(marker.exists());self.assertEqual(process.wait(timeout=2),0);process.stdout.close()
        self.assertEqual(json.loads((self.root/'state.json').read_text())['status'],'MAINTENANCE_DUE')
        self.assertEqual(json.loads((self.root/'SAFETY-STOP.json').read_text())['reason'],'MAINTENANCE_CONFIRMATION_EXPIRED')
    def test_stop_racing_admission_remains_a_controlled_stop_and_cannot_restart(self):
        state=json.loads((self.root/'state.json').read_text())
        state['boot_id']=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        (self.root/'state.json').write_text(json.dumps(state))
        (self.root/'SAFETY-STOP.json').write_text(json.dumps({'reason':'OPERATOR_STOP'}))
        errors=[]
        with patch.object(campaign,'properties',return_value=dict(MainPID='0',ControlPID='0',ActiveState='inactive')),patch.object(campaign,'next_segment_seconds',side_effect=ValueError('stop requested during admission')),patch.object(campaign.subprocess,'run') as commands:
            campaign.control(self.config,__import__('threading').Event(),errors)
        self.assertEqual(errors,[]);self.assertTrue(campaign.STOP.is_set());commands.assert_not_called()
        self.assertEqual(json.loads((self.root/'SAFETY-STOP.json').read_text())['reason'],'OPERATOR_STOP')

    def test_latched_stop_blocks_guard_before_any_native_start(self):
        (self.root/'SAFETY-STOP.json').write_text('{}')
        with patch.object(campaign.os,'geteuid',return_value=0),patch.object(campaign.subprocess,'run') as run,self.assertRaisesRegex(ValueError,'latched'):
            campaign.guard(self.config)
        run.assert_not_called()

    def test_streaming_owner_completion_is_maintenance_due_and_never_rotates(self):
        self.settings['streaming_runs']=True
        state=json.loads((self.root/'state.json').read_text())
        state['boot_id']=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        state['segments']=[dict(run_id='fixture',terminal=None)]
        (self.root/'state.json').write_text(json.dumps(state))
        def finish(_config,_state,entry,_service):entry['terminal']={'lifecycle':{'status':'COMPLETED','storage_failure':None,'forced':False,'remaining_group':False}}
        errors=[]
        with patch.object(campaign,'properties',return_value=dict(MainPID='0',ControlPID='0',ControlGroup='',ActiveState='inactive')),patch.object(campaign,'finish_segment',side_effect=finish),patch.object(campaign,'execute') as commands:
            campaign.control(self.config,__import__('threading').Event(),errors)
        self.assertEqual(errors,[]);commands.assert_not_called()
        self.assertEqual(json.loads((self.root/'state.json').read_text())['status'],'MAINTENANCE_DUE')
        self.assertEqual(json.loads((self.root/'SAFETY-STOP.json').read_text())['reason'],'MAINTENANCE_CONFIRMATION_EXPIRED')

    def test_actual_capture_gate_rejects_drain_late_confirmation_and_foreign_owner(self):
        native=dict(run_id='native',factual_root=str(self.root/'facts'))
        path=self.root/'collector.json';path.write_text(json.dumps(native));self.config['collector_config']=str(path)
        folder=self.root/'facts/native/trade-state';folder.mkdir(parents=True)
        snapshot=dict(schema_version='collector-source-telemetry-v1',run_id='native',state='RUNNING',observed_at=campaign.now())
        (folder/'source-telemetry.json').write_text(json.dumps(snapshot))
        state=dict(segments=[dict(started_at=campaign.now(),invocation_id='owner',config_sha256=campaign.digest(path),config=native)])
        window=dict(stop_monotonic=time.monotonic()+10000)
        with patch.object(campaign,'properties',return_value=dict(MainPID='123',ActiveState='active',InvocationID='owner')):
            campaign.renewal_capture_gate(self.config,state,window)
            snapshot['state']='DRAINING';(folder/'source-telemetry.json').write_text(json.dumps(snapshot))
            with self.assertRaisesRegex(ValueError,'finalizing'):campaign.renewal_capture_gate(self.config,state,window)
            snapshot['state']='RUNNING';(folder/'source-telemetry.json').write_text(json.dumps(snapshot))
            with self.assertRaisesRegex(ValueError,'cutoff'):campaign.renewal_capture_gate(self.config,state,dict(stop_monotonic=time.monotonic()+3600))
        with patch.object(campaign,'properties',return_value=dict(MainPID='123',ActiveState='active',InvocationID='foreign')):
            with self.assertRaisesRegex(ValueError,'invocation'):campaign.renewal_capture_gate(self.config,state,window)

class AutomaticRenewal(Continuous):
    def setup_automatic(self):
        self.settings['maintenance_renewal']=dict(enabled=True,hours=168,before_seconds=172800,retry_seconds=300,review_max_days=28)
        self.config['template']={'expected_commit':'a'*40}
        (self.root/'config.json').write_text(json.dumps(self.config))
        self.boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        (self.root/'auth.json').write_text(json.dumps(dict(campaign_sha256=campaign.digest(self.config['config_path']),maintenance_review=dict(boot_id=self.boot,until_monotonic=9999999))))
        self.window=dict(stop_monotonic=100000,expires_monotonic=100300,expires_unix=200000,generation=1)
        stack=ExitStack();self.addCleanup(stack.close)
        stack.enter_context(patch.object(campaign.lease,'PATH',self.root/'lease.json'))
        stack.enter_context(patch.object(campaign,'confirmed_window',return_value=self.window))
        stack.enter_context(patch.object(campaign.time,'monotonic',return_value=10000))
        stack.enter_context(patch.object(campaign,'trusted',side_effect=lambda p:json.loads(Path(p).read_text())))
        self.capture_gate=stack.enter_context(patch.object(campaign,'renewal_capture_gate'))
        self.gate=stack.enter_context(patch.object(campaign,'operational_gate'))
        stack.enter_context(patch.object(campaign,'execute',side_effect=lambda a,*_: 'a'*40 if 'rev-parse' in a else ''))
        stack.enter_context(patch('collector_build.verify',return_value={}))
        self.storage=stack.enter_context(patch.object(campaign,'service_user',return_value=dict(returncode=0,stdout='{"result":"PASS"}',stderr='')))
        self.admission=stack.enter_context(patch('linux_collector.maintenance_admission',return_value={'result':'PASS'}))
        self.issue=stack.enter_context(patch.object(campaign.lease,'issue',return_value=dict(generation=2,expires_monotonic=614800)))
        self.state={}
    def test_auto_renew_rechecks_admission_and_records_finite_generation(self):
        self.setup_automatic();campaign.profile(self.settings)
        campaign.automatic_renewal(self.config,self.state)
        self.gate.assert_called_once();self.admission.assert_called_once();self.issue.assert_called_once()
        self.assertEqual(self.issue.call_args.args[1],168)
        self.assertTrue(self.issue.call_args.kwargs['renew'])
        self.assertEqual(self.state['maintenance_renewal']['result'],'PASS')
        campaign.automatic_renewal(self.config,self.state)
        self.issue.assert_called_once() # Rate-limited; status publication does not renew.

    def test_storage_failure_never_issues_or_changes_lease(self):
        self.setup_automatic()
        for result in (dict(returncode=1,stdout='STORAGE_SERVICE_IDENTITY',stderr=''),
                       dict(returncode=0,stdout='not json',stderr=''),
                       dict(returncode=0,stdout='{"result":"FAIL"}',stderr=''),
                       dict(returncode=0,stdout='[]',stderr='')):
            with self.subTest(result=result):
                self.state.pop('renewal_attempt_monotonic',None)
                self.storage.return_value=result
                campaign.automatic_renewal(self.config,self.state)
                self.issue.assert_not_called()
                self.admission.assert_not_called()
                self.assertEqual(self.window['generation'],1)
                self.assertEqual(self.state['maintenance_renewal']['result'],'BLOCKED')
        self.state.pop('renewal_attempt_monotonic',None)
        self.storage.side_effect=subprocess.TimeoutExpired('storage',15)
        campaign.automatic_renewal(self.config,self.state)
        self.issue.assert_not_called()
        self.assertEqual(self.state['maintenance_renewal']['result'],'BLOCKED')

    def test_public_status_is_readable_at_atomic_publication(self):
        self.setup_automatic()
        replace=os.replace
        modes=[]
        def observe(source,target):
            if Path(target).name=='continuous-status.json':
                modes.append(Path(source).stat().st_mode & 0o777)
            return replace(source,target)
        with patch.object(campaign.lease.os,'replace',side_effect=observe):
            campaign.automatic_renewal(self.config,self.state)
        self.assertEqual(modes,[0o644])

    def test_storage_cli_uses_selected_config_without_write_probe(self):
        self.setup_automatic();campaign.automatic_renewal(self.config,self.state)
        self.storage.assert_called_once_with(self.config,str(campaign.REPO/'backtest/discovery/data/linux_storage.py'),timeout=15)

    def test_manual_renewal_cannot_skip_capture_or_maintenance_admission(self):
        self.setup_automatic()
        with patch.object(campaign.os,'geteuid',return_value=0):
            campaign.renew(self.config,168,'Explicit reviewed extension')
            self.capture_gate.assert_called_once();self.gate.assert_called_once();self.issue.assert_called_once()
            self.issue.reset_mock();self.capture_gate.side_effect=ValueError('receiver cutoff reached')
            with self.assertRaisesRegex(ValueError,'cutoff'):
                campaign.renew(self.config,168,'Cannot revive a draining owner')
            self.issue.assert_not_called()
            self.capture_gate.side_effect=None;self.gate.side_effect=ValueError('storage identity failed')
            with self.assertRaisesRegex(ValueError,'storage identity'):
                campaign.renew(self.config,168,'Cannot skip storage admission')
            self.issue.assert_not_called()
            (self.root/'SAFETY-STOP.json').write_text('{}')
            with self.assertRaisesRegex(ValueError,'stop prevents'):
                campaign.renew(self.config,168,'Cannot bypass operator stop')
    def test_failed_gate_preserves_old_deadline_and_publishes_warning(self):
        self.setup_automatic();self.gate.side_effect=ValueError('storage identity failed')
        campaign.automatic_renewal(self.config,self.state)
        self.issue.assert_not_called();self.assertEqual(self.window['generation'],1)
        self.assertEqual(self.state['maintenance_renewal']['result'],'BLOCKED')
        campaign.automatic_renewal(self.config,self.state)
        receipt=json.loads((self.root/'continuous-status.json').read_text())
        self.assertEqual(receipt['result'],'BLOCKED')
    def test_stop_and_stale_security_review_cannot_renew(self):
        self.setup_automatic();campaign.STOP.set();campaign.automatic_renewal(self.config,self.state)
        self.issue.assert_not_called();campaign.STOP.clear()
        auth=json.loads((self.root/'auth.json').read_text());auth['maintenance_review']['boot_id']='previous-boot'
        (self.root/'auth.json').write_text(json.dumps(auth))
        campaign.automatic_renewal(self.config,self.state)
        self.issue.assert_not_called();self.assertEqual(self.state['maintenance_renewal']['result'],'BLOCKED')

    def test_manual_security_review_does_not_grant_a_lease_or_restart(self):
        self.setup_automatic()
        old=self.window.copy()
        with patch.object(campaign.os,'geteuid',return_value=0):
            campaign.review_maintenance(self.config,28,'Reviewed security updates and agreed maintenance schedule')
        self.issue.assert_not_called()
        self.assertEqual(self.window,old)
        auth=json.loads((self.root/'auth.json').read_text())
        self.assertEqual(auth['maintenance_review']['until_monotonic'],10000+28*86400)
        with patch.object(campaign.os,'geteuid',return_value=0),self.assertRaises(ValueError):
            campaign.review_maintenance(self.config,29,'Too long')

    def test_capture_gate_blocks_renewal_when_receiver_is_draining_or_owner_changed(self):
        self.setup_automatic()
        self.capture_gate.side_effect=ValueError('receiver cutoff reached')
        campaign.automatic_renewal(self.config,self.state)
        self.issue.assert_not_called();self.assertEqual(self.state['maintenance_renewal']['result'],'BLOCKED')

class SupplementaryLifecycleTests(unittest.TestCase):
    def test_failure_is_isolated_and_request_is_once_per_boot(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);config=dict(state_root=temp,supplementary_derivatives='/etc/microstructure/derivatives.json')
            state={}
            campaign.STOP.clear()
            with patch.object(campaign,'execute',side_effect=RuntimeError('supplement unavailable')) as execute,patch.object(campaign,'event') as event:
                campaign.supplementary_start(config,state)
                campaign.supplementary_start(config,state)
                self.assertEqual(execute.call_count,1)
                self.assertEqual(event.call_args.kwargs['result'],'UNAVAILABLE')
                self.assertEqual(execute.call_args.args[0],['systemctl','start','microstructure-derivatives.service'])

    def test_stop_latch_prevents_supplementary_start(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);(root/'SAFETY-STOP.json').write_text('{}')
            config=dict(state_root=temp,supplementary_derivatives='/etc/microstructure/derivatives.json')
            with patch.object(campaign,'execute') as execute:
                campaign.supplementary_start(config,{})
                execute.assert_not_called()

class RenewalAdapterParity(unittest.TestCase):
    def test_public_renewal_retains_storage_identity_and_maintenance_gates(self):
        config=dict(template=dict(expected_commit='a'*40))
        with patch.object(campaign,'operational_gate'), patch.object(campaign,'execute',side_effect=['a'*40,'']), \
             patch('collector_build.verify') as build, patch('renewal_storage.storage_admission') as storage, \
             patch('linux_collector.maintenance_admission') as maintenance:
            campaign.renewal_admission(config)
            build.assert_called_once_with(campaign.REPO,'a'*40)
            storage.assert_called_once_with(config,campaign.service_user,campaign.REPO)
            self.assertTrue(maintenance.call_args.kwargs['active'])

    def test_public_renewal_storage_failure_stops_admission(self):
        config=dict(template=dict(expected_commit='a'*40))
        with patch.object(campaign,'operational_gate'), patch.object(campaign,'execute',side_effect=['a'*40,'']), \
             patch('collector_build.verify'), patch('renewal_storage.storage_admission',side_effect=ValueError('identity')), \
             patch('linux_collector.maintenance_admission') as maintenance:
            with self.assertRaisesRegex(ValueError,'identity'):
                campaign.renewal_admission(config)
            maintenance.assert_not_called()

if __name__=='__main__':unittest.main()
