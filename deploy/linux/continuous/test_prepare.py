"""Fresh preparation is isolated on a temporary host tree and grants no authority."""
from contextlib import redirect_stdout
import io,json
from pathlib import Path
import tempfile,types,unittest
from unittest.mock import patch
import prepare

class PrepareTests(unittest.TestCase):
    def test_only_prepares_fresh_roots_and_entrypoints_without_authorization_or_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ['var/lib/microstructure/campaigns','hot/campaigns','etc/microstructure','etc/systemd/system/microstructure-collector.service.d','etc/systemd/system/microstructure-campaign.service.d']:(root/name).mkdir(parents=True,exist_ok=True)
            for name in ['microstructure-collector.service','microstructure-campaign.service','microstructure-campaign.service.d/zz-release-maintenance-admission.conf','microstructure-collector.service.d/zz-release-maintenance-admission.conf']:(root/'etc/systemd/system'/name).write_text('original')
            baseline=dict(template=dict(hot_root=str(root/'hot')),power_baseline={})
            def output(args,**kwargs):
                if args[0].endswith('acquisition-maintenance-policy'):return '{}'
                if 'rev-parse' in args:return 'a'*40
                return ''
            with patch.object(prepare,'HOST',root),patch.object(prepare.os,'geteuid',return_value=0),patch.object(prepare.os,'chown'),patch.object(prepare.pwd,'getpwnam',return_value=types.SimpleNamespace(pw_uid=1000)),patch.object(prepare.grp,'getgrnam',return_value=types.SimpleNamespace(gr_gid=1000)),patch.object(prepare.subprocess,'check_output',side_effect=output),patch.object(prepare.subprocess,'run') as commands,redirect_stdout(io.StringIO()):
                prepare.prepare('continuous-test',baseline)
                state=root/'var/lib/microstructure/campaigns/continuous-test'
                self.assertFalse((state/'authorization.json').exists());self.assertFalse((state/'state.json').exists())
                self.assertEqual(list((state/'segments').iterdir()),[])
                self.assertFalse((root/'hot/campaigns/continuous-test/factual/continuous-test-0001').exists())
                profile=json.loads((root/'etc/microstructure/campaign.json').read_text())['profile']
                self.assertEqual(profile['mode'],'continuous');self.assertIsNone(profile['duration_seconds'])
                self.assertEqual(commands.call_args.args[0],['systemctl','daemon-reload'])
                with self.assertRaisesRegex(ValueError,'single-use'):prepare.prepare('continuous-test',baseline)

if __name__=='__main__':unittest.main()
