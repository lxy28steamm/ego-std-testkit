import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,Mock
from mcap.writer import Writer
from umi_functional import run,validate_mcap,wait_capture_ready,Client,ApiError
import orangepi_inspection as engine

class FunctionalTests(unittest.TestCase):
    def test_http_error_keeps_device_reason(self):
        import io
        from urllib.error import HTTPError
        api=Client('192.0.2.1')
        api.opener=Mock()
        api.opener.open.side_effect=HTTPError(api.base,409,'Conflict',{},io.BytesIO(
            json.dumps({'detail':{'code':'camera_serial_unavailable','message':'相机序列号不可用'}}).encode()))
        with self.assertRaisesRegex(ApiError,'POST /api/v2/session/start: HTTP 409.*camera_serial_unavailable'):
            api.call('/api/v2/session/start',{'command_id':'test'})

    def readiness(self, ready=True):
        return {'selection': {'enabled_devices': ['ego-lite-01']},
                'storage': {'state': 'healthy', 'free_bytes': 100},
                'session': {'state': 'idle', 'error_code': 'calibration_required'},
                'devices': {'ego-lite-01': {'hardware_connected': ready,
                            'pipeline_state': 'ready' if ready else 'inactive',
                            'calibration_state': 'valid'}}}

    def test_readiness_retries_and_keeps_evidence(self):
        api=Mock(); api.call.side_effect=[self.readiness(False), self.readiness(), self.readiness()]
        cancel=Mock(); cancel.is_set.return_value=False
        samples=[]
        result=wait_capture_ready(api,['ego-lite-01'],cancel,samples.append)
        self.assertEqual(len(samples),3)
        self.assertEqual(result['devices']['ego-lite-01']['pipeline_state'],'ready')
        self.assertEqual(cancel.wait.call_count,2)

    def test_readiness_timeout_reports_actual_fields(self):
        api=Mock(); api.call.return_value=self.readiness(False)
        cancel=Mock(); cancel.is_set.return_value=False
        with self.assertRaisesRegex(RuntimeError,'hardware_connected.*pipeline_state'):
            wait_capture_ready(api,['ego-lite-01'],cancel,lambda sample:None,timeout=0)

    def test_readiness_never_waits_through_busy_storage_or_selection_change(self):
        for field,value in [('session',{'state':'recording'}),
                            ('storage',{'state':'fault','free_bytes':0}),
                            ('selection',{'enabled_devices':['dex']})]:
            with self.subTest(field=field):
                health=self.readiness(False);health[field]=value
                api=Mock();api.call.return_value=health
                cancel=Mock();cancel.is_set.return_value=False
                with self.assertRaises(RuntimeError):
                    wait_capture_ready(api,['ego-lite-01'],cancel,lambda sample:None)
                cancel.wait.assert_not_called()

    def test_busy_device_is_never_stopped_or_modified(self):
        api=Mock();api.call.return_value={'state':'recording','session_id':'other'}
        with tempfile.TemporaryDirectory() as tmp,patch('umi_functional.Client',return_value=api):
            result=run({'host':'192.0.2.1'},tmp)
            self.assertIn('已有采集任务',result['error'])
            self.assertEqual(api.call.call_count,1)
            self.assertEqual(api.call.call_args.args,('/api/v2/session',))
    def test_crc_valid_file_and_truncated_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'sample.mcap'
            with path.open('wb') as f:
                w=Writer(f);w.start();ch=w.register_channel(topic='/test',message_encoding='json',schema_id=0)
                w.add_message(channel_id=ch,log_time=1,publish_time=1,data=b'{}');w.finish()
            self.assertEqual(validate_mcap(path)['message_count'],1)
            path.write_bytes(path.read_bytes()[:-4])
            with self.assertRaises(ValueError):validate_mcap(path)
    def test_api_mode_merges_current_results_without_ssh_or_secrets(self):
        api=Mock();api.call.side_effect=[{'cloud':{'device_sn':'test-sn'}},{'info':{'version':'test-version'}},{}]
        with tempfile.TemporaryDirectory() as tmp,patch.object(engine,'BASE',Path(tmp)),patch('umi_functional.Client',return_value=api),patch('umi_functional.run',return_value={'session_id':'current','steps':[{'id':'ACC-record','status':'通过','detail':'current evidence'}]}),patch.object(engine.paramiko,'SSHClient') as ssh:
            cfg=engine.settings('192.0.2.1','tester');cfg.update(acceptance='umi',test_record=True)
            result=engine.inspect(cfg,password='unit-secret')
            ssh.return_value.connect.assert_not_called()
            record=next(r for r in result['cases'] if r['id']=='ACC-record')
            self.assertEqual(record['status'],'通过')
            self.assertEqual(result['device_info']['sn'],'test-sn')
            for p in Path(tmp).rglob('*'):
                if p.is_file():self.assertNotIn('unit-secret',p.read_text(encoding='utf-8-sig'))

if __name__=='__main__':unittest.main()
