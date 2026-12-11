import unittest
from unittest.mock import patch

import ego_api_test


class SharedInspectionTests(unittest.TestCase):
    def test_device_entry_uses_shared_engine_and_preserves_results(self):
        session = {
            'report': 'shared.html', 'acceptance_device': 'dex',
            'device_info': {'sn': 'test-sn', 'version': 'test-version'},
            'cases': [
                {'id': 'ACC-storage', 'title': '存储', 'status': '通过', 'detail': 'mounted'},
                {'id': 'ACC-calibration', 'title': '标定', 'status': '待确认', 'detail': 'review'},
                {'id': 'ACC-preview', 'title': '预览', 'status': '未测', 'detail': 'not run'},
            ],
        }
        result = ego_api_test.R(hide_skip=False)
        with patch('orangepi_modular.inspect', return_value=session) as inspect:
            ego_api_test.auto_checks(ego_api_test.Api('192.0.2.1', 18001), result,
                                    '', True, 'dex', require_ssd=True)
        config = inspect.call_args.args[0]
        self.assertEqual(config['acceptance'], 'dex')
        self.assertEqual(config['api_port'], 18001)
        self.assertTrue(config['test_record'])
        self.assertTrue(config['require_ssd'])
        self.assertEqual([row['status'] for row in result.items], ['PASS', 'WARN', 'SKIP'])
        self.assertEqual(result.meta['sn'], 'test-sn')

    def test_model_change_refuses_busy_session(self):
        from unittest.mock import Mock
        api = Mock()
        api.base = 'http://192.0.2.1:18000'
        api.get.return_value = (200, {'state': 'recording'})
        result = ego_api_test.R()
        with patch('orangepi_modular.inspect') as inspect:
            ego_api_test.auto_checks(api, result, '235', False)
        api.put.assert_not_called()
        inspect.assert_not_called()
        self.assertEqual(result.items[0]['status'], 'FAIL')
