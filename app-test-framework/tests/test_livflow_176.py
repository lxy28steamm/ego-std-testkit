"""Build 176 device discovery page smoke test."""
import pytest

@pytest.mark.device
def test_device_discovery_entry_176(pytestconfig, livflow_ui):
    if pytestconfig.getoption('--release-230-build') != 176:
        pytest.skip('Run with --release-230-build 176')
    ui = livflow_ui
    ui.wait(lambda text: any(label in text.splitlines() for label in ('设备', '我的设备')),
            message='等待 APP 设备入口')
    if '我的设备' not in ui.text():
        ui.tap('设备')
    ui.wait(lambda text: '我的设备' in text and any(
        label in text.splitlines() for label in ('开始扫描', '重新扫描', '连接设备')),
        message='等待设备发现页与扫描或连接入口')
