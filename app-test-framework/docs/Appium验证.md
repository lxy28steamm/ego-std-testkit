# LivFlow Appium 基础验证

工作台的 LivFlow 基础巡检和业务流程通过 Appium 操作界面。ADB 用于设备识别及读取系统信息。使用 Appium 3 + UiAutomator2，验证前台包名、任务页控件及设备/我的/任务导航，不登录、退出账号、采集、上传或修改参数。

## 运行

1. 手机连接 USB，开启并授权 USB 调试；首次允许安装 Appium Settings、UiAutomator2 Server 及测试组件。
2. 在 app-test-framework 目录执行 `./start-appium.ps1`。此脚本复用本机 out/appium-trial-tools 中已安装的运行时；不自动下载依赖。其他电脑按 README 安装 Appium 服务和 UiAutomator2 驱动。
3. 重开工作台，APP 巡检中选择“LivFlow Appium 基础验证 · 3 项”，选择手机，确认没有进行中的采集或上传，再执行。

也可运行：

```powershell
$env:ANDROID_UDID = 'adb devices 显示的序列号'
./.venv/Scripts/python.exe -m pytest tests/test_livflow_appium.py --device --app-config config/livflow.yaml -q
```

Appium 服务器地址默认 http://127.0.0.1:4723，可用 APPIUM_URL 覆盖。Appium 服务由启动脚本在后台运行，关闭测试工作台不自动关闭它。

## 实现和边界

- `pages/livflow.py`：通过 Appium page_source 读取控件，通过元素定位和 click 操作；没有 ADB 点击或 OCR 兜底。
- 重名或不可见控件不随意点击。账号及输入框内容不加入标签输出；失败页面存在输入框、密码或设备日志时省略截图/XML。
- 保留 APP 数据和登录态；若停在登录入口，可使用“暂不登录”进入主页。不会自动关闭其他业务、处理权限弹窗或绕过系统安装确认。
- 限制页面空闲等待，设置 HTTP/驱动请求超时，避免动态页面无限等待。
- 本入口仅验证 Appium 基础可行性，不代表原有采集、上传等全部业务已迁移或验收。
