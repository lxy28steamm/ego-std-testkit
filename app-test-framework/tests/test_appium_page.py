from unittest.mock import Mock
import pytest
from pages.livflow import LivFlowPage

def test_ambiguous_control_never_clicks():
    driver=Mock()
    driver.find_elements.return_value=[Mock(),Mock()]
    with pytest.raises(AssertionError,match='数量=2'):
        LivFlowPage(driver).tap('任务')
    for node in driver.find_elements.return_value:node.click.assert_not_called()

def test_busy_page_never_navigates():
    driver=Mock()
    driver.page_source='<hierarchy><node text="结束采集" clickable="true" /></hierarchy>'
    with pytest.raises(AssertionError,match='正在采集'):
        LivFlowPage(driver).home()
    driver.find_elements.assert_not_called()

def test_inputs_are_not_exposed_as_labels():
    driver=Mock()
    driver.page_source='<hierarchy><node text="任务"/><node class="android.widget.EditText" text="private"/><node password="true" text="secret"/></hierarchy>'
    assert LivFlowPage(driver).labels()==['', '任务']
