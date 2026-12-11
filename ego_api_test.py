# -*- coding: utf-8 -*-
"""LivUmi-Ego-Std 设备 API 自动检查（零依赖，标准库 urllib）

用法：
    python ego_api_test.py --host 192.168.199.66                 # 只读体检（不动设备状态）
    python ego_api_test.py --host 192.168.199.66 --do-collect    # 额外实测一轮采集启停（会写文件）
    python ego_api_test.py --host 192.168.199.66 --model 235     # 按型号校验收分辨率
    python ego_api_test.py --host 192.168.199.66 --no-manual     # 跳过人工项
    python ego_api_test.py --host 192.168.199.66 --upload        # 结果回填飞书表格

只读模式不会启动/停止采集，也不会改任何配置。
"""
from __future__ import annotations

import argparse
import contextlib
import html
import http.client
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cases import CASES, FEISHU  # noqa: E402

def _fix_console() -> None:
    """Windows 中文控制台下避免 UnicodeEncodeError / 乱码头。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    if sys.platform == "win32":
        try:  # 把控制台代码页切到 UTF-8，解决 GBK 终端乱码
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:  # noqa: BLE001
            pass


_fix_console()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE_DIR, "out")

# 型号 -> 可接受的 (宽, 高) 集合。
#
# ⚠️ 不要再写死"型号 = 唯一分辨率"。实测（2026-10-03，Ego-Std-235 / SC235HGS 双目）：
#   相机 V4L2 真实能力 = 3200x1200 / 3840x1200（side_by_side 双目拼接）
#   但 /camera/settings 里配的是 1920x1080
#   而早期这张表写的是 1600x1200
# 三个值互不相符，且 1920x1080 采集完全正常（30fps 满帧、0 丢包）。
# 说明分辨率是**可配置的运行参数**，不是型号的固有属性。
# 所以改成"可接受集合"，并把实际在用的 1080p 收进去。
MODEL_RES = {
    "235": {(3200, 1200), (3840, 1200), (1920, 1080), (1600, 1200)},
    "233": {(1920, 1080), (3840, 1200), (3200, 1200)},
}

# 头环型号 → 设备侧相机槽位（device-selection 的 camera_device 枚举值）
#
# ⚠️ 槽位名和相机芯片型号对不上，别写死：
#   设备 OpenAPI 的 camera_device 枚举只有 ego-lite-01 / ego-std-235 / ego-plus / none，
#   **没有 233**。但 /api/v2/camera/settings 里能看到设备上曾同时配过两台相机：
#       ego_lite_01_device_path : .../usb-YCTC_YCTC_SC233HGS_...      ← 233 芯片
#       ego_std_235_device_path: .../usb-YCTC_YCTC_SC235HGS_MIC_...  ← 235 芯片
#   所以 233 走 `ego-lite-01` 槽位，235 走 `ego-std-235` 槽位。
#
# 认芯片型号不要靠猜，直接看设备上的 by-id 软链接（最权威）：
#   GET /api/v2/camera/settings → *_device_path 里的 SCxxxHGS
#   SSH ls -l /dev/v4l/by-id/  → 实际插着的那台
MODEL_SLOT = {"233": "ego-lite-01", "235": "ego-std-235"}


class Api:
    def __init__(self, host: str, port: int, timeout: float = 8.0):
        self.base = f"http://{host}:{port}"
        self.timeout = timeout
        self.trace: list[str] = []

    def get(self, path: str, raw: bool = False):
        req = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read()
                return r.status, (body if raw else json.loads(body.decode("utf-8", "replace")))
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")[:300]
        except Exception as e:  # noqa: BLE001
            return 0, f"{type(e).__name__}: {e}"

    def post(self, path: str, payload: dict | None = None):
        return self._send("POST", path, payload)

    def put(self, path: str, payload: dict | None = None):
        return self._send("PUT", path, payload)

    def delete(self, path: str, payload: dict | None = None):
        return self._send("DELETE", path, payload)

    def _send(self, method: str, path: str, payload: dict | None = None):
        data = json.dumps(payload if payload is not None else {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read()
                try:
                    return r.status, json.loads(body.decode("utf-8", "replace"))
                except Exception:  # noqa: BLE001
                    return r.status, body.decode("utf-8", "replace")[:300]
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")[:300]
        except Exception as e:  # noqa: BLE001
            return 0, f"{type(e).__name__}: {e}"


# ------------------------------------------------------------------ 检查项

# 分组定义：给三套来源混杂的 ID 一个统一的展示分类。
# 背景：历史上存在三套并行编号 —— ①飞书用例号 E-D-xxx / E-E-xxx / E-L-xxx
#      ②功能名 CAM-SEL / IMU-CFG / QUEUE-HIST   ③DQ-xxx（数据质量增强）
# 三套混排导致报告难读，这里按「测什么」重新归组，原始 ID 保留在 ref 里可追溯。
GROUPS = [
    ("device",  "设备与硬件"),
    ("network", "网络与连接"),
    ("storage", "存储"),
    ("power",   "供电与资源"),
    ("stream",  "数据流质量"),
    ("product", "产品与云端"),
]

# ID → 分组。取不到就归 product。
GROUP_OF = {
    "E-D-003": "device", "E-D-004": "device", "E-D-006": "storage",
    "E-D-007": "network", "E-D-002": "network", "E-D-005": "stream",
    "CAM-SEL": "device",
    "E-E-009": "device", "E-L-017": "device", "E-L-011": "product",
    "IMU-CFG": "device", "IMU-SENSOR": "device",
    "QUEUE-HIST": "stream",
    "E-D-001": "power", "E-E-008": "device",     # 画面检查本质是相机能力
    "E-L-012": "product", "E-L-014": "product", "E-L-016": "product",
}


def group_of(cid: str) -> str:
    """归组规则。

    DQ-xxx 按百位取组：1xx 产物 / 2xx 供电 / 3xx 状态 / 4xx 数据流 / 5xx 接口。
    5xx 里设备类（相机枚举/就绪）归device，其余接口类归 product——
    所以不能整段映射，要单独列。
    """
    if cid.startswith("DQ-"):
        if cid in ("DQ-500", "DQ-501"):      # 相机枚举/就绪 = 硬件能力
            return "device"
        return {"1": "stream", "2": "power", "3": "device",
                "4": "stream", "5": "product"}.get(cid[3:4], "product")
    return GROUP_OF.get(cid, "product")


class R:
    def __init__(self, hide_skip: bool = True):
        self.items: list[dict] = []
        self.meta: dict = {}   # 版本/状态/profile/相机数等，批量汇总时直接取用
        self.hide_skip = hide_skip   # SKIP 不进 items（进 meta.skipped），报告只列实检项
        self._seq = 0              # 执行顺序序号，1 起；控制台/GUI/报告/JSON 共用同一个号

    def add(self, cid, name, status, detail, src=""):
        rec = {"id": cid, "name": name, "status": status,
               "detail": detail, "src": src,
               "group": group_of(cid)}
        if status == "SKIP" and self.hide_skip:
            # 跳过项只记数量，不进清单 —— 报告里不刷屏
            self.meta["skipped"] = self.meta.get("skipped", 0) + 1
            self.meta.setdefault("skipped_ids", []).append(f"{cid} {name}")
            return
        # 只给"真的会显示出来"的项编号，跳过的项不占号 —— 这样清单里 1..N 连续无空洞
        self._seq += 1
        rec["seq"] = self._seq
        self.items.append(rec)
        flag = {"PASS": "+", "FAIL": "x", "WARN": "!", "SKIP": "-"}[status]
        # 现场沟通直接说「第 12 项」——原始 ID（E-D-003 / DQ-401）挪进 JSON 和报告小字，
        # 不再占控制台最显眼的那一列。
        print(f"  [{flag}] {self._seq:>3}. {name:<14} {status:<4} {detail}")

    def numbered(self) -> list[dict]:
        """按执行顺序编号，供表格、报告与 JSON 共用。

        2026-10-08 起不再按分组重排：分组排序会让报告序号和控制台/GUI 的
        实时流水号对不上，现场对号入座时就懵了。group/group_name 仍照常带上，
        需要分组视图时再按它渲染即可。
        """
        out = []
        for it in self.items:
            it = dict(it)
            it["no"] = it.get("seq", len(out) + 1)
            it["group_name"] = dict(GROUPS).get(it.get("group"), "其他")
            out.append(it)
        return out


# ---- 状态文字标识（报告 / GUI / 导出通用）---------------------------------
# 只看颜色区分不了——黑白打印、截图压缩、色觉障碍三种场景都会翻车。
# 所以每处状态一律「符号 + 中文 + 英文缩写」三重标识，颜色降级为辅助信息。
ST_ICON = {"PASS": "✔", "FAIL": "✘", "WARN": "!", "SKIP": "-"}
ST_CN = {"PASS": "通过", "FAIL": "失败", "WARN": "告警", "SKIP": "跳过"}
ST_LABEL = {k: f"{ST_ICON[k]} {ST_CN[k]}" for k in ST_ICON}          # 表格里显示
ST_LABEL_FULL = {k: f"{ST_ICON[k]} {ST_CN[k]} {k}" for k in ST_ICON}  # 图例里显示


def summarize(r) -> dict:
    """把检查项压成一份计数 + 判定，批量表格和退出码都用它。

    SKIP 项默认已由 R.add 拦在items 之外（只记进 meta.skipped），
    因此这里的 SKIP 计数恒为 0，保留字段只为兼容旧调用方。
    """
    from collections import Counter
    c = Counter(i["status"] for i in r.items)
    s = {k: int(c.get(k, 0)) for k in ("PASS", "FAIL", "WARN", "SKIP")}
    s["skipped"] = int(r.meta.get("skipped", 0))
    s["total"] = len(r.items)          # 实检项数（不含跳过）
    s["total_all"] = s["total"] + s["skipped"]
    s["verdict"] = "FAIL" if s["FAIL"] else ("WARN" if s["WARN"] else "PASS")
    return s


def identity_lines(r) -> list[str]:
    """控制台结尾要带的「这是哪台、什么版本」两行。

    现场对接/交付时对方第一句就是「设备 SN 多少、软件什么版本」——原来这两项
    只写在 HTML 报告头里，跑完控制台看不到，得再翻报告。这里直接并进结尾清单。
    取值全部复用 meta（auto_checks 里从 /api/v2/health 与 /openapi.json 收的），
    设备不可达时 meta 里是空串，就显示「未取到」，不编造。
    """
    m = r.meta or {}

    def pick(*keys) -> str:
        for k in keys:
            v = str(m.get(k) or "").strip()
            if v:
                return v
        return "未取到"

    sn = pick("sn", "serial")          # 整机 SN（pi-<hostname>）；取不到退短写法
    ver = pick("version")              # 软件版本，来自 /openapi.json 的 info.version
    ldp = pick("ldp_id")               # 平台侧设备 ID，交付单上用这个
    cam = str(m.get("camera_sn") or "").strip()    # 相机芯片 SN（返修要）
    model = str(m.get("model") or "").strip()      # 用户口径 233/235，没给 --model 时为空
    cam_txt = (f"{model} · {cam}" if model and cam else (cam or model)) or "未取到"

    # 标签按「显示宽度」对齐：设备SN/平台ID 都是 6 列，软件版本/相机SN 补到 10 列，
    # 这样两行的两个值都从同一列起，扫一眼不会串行。
    return [f"设备SN  {sn:<26} 软件版本  {ver}",
            f"平台ID  {ldp:<26} 相机SN    {cam_txt}"]


def print_grouped_summary(r, s: dict, show_pass: bool = False) -> None:
    """巡检结尾在控制台重列一遍「分组清单」：失败 → 告警 → 通过。

    现场反馈：跑完一屏 30 多行流水，真正有问题的只有 3~8 行，夹在中间
    得一行行翻。这里把需要关注的挑出来重列（失败在前、告警在后），
    通过项默认只给计数（`--show-pass` 才展开）—— 控制台不变长，问题一眼可见。

    抬头先顶两行设备身份（SN / 版本 / 平台ID / 相机）：交付时最先被问的就是这个。

    实时流水（R.add 逐条打印）保持原样不动：GUI 和 batch_check 都按行解析它。
    这里新增的行不是 `[+] 12. 名称 PASS` 形态，GUI 的 RESULT_RE 不会误抓成检查项。
    """
    bar = "─" * 88
    n_bad, n_warn, n_pass = s["FAIL"], s["WARN"], s["PASS"]
    print()
    print(bar)
    for _ln in identity_lines(r):
        print(_ln)
    print(bar)
    head = f"需要关注 {n_bad + n_warn} 项"
    if n_bad:
        head += f"    {ST_ICON['FAIL']} 失败 {n_bad}"
    if n_warn:
        head += f"    {ST_ICON['WARN']} 告警 {n_warn}"
    print(head)
    print(bar)
    if n_bad or n_warn:
        for st in ("FAIL", "WARN"):
            for i in r.items:
                if i["status"] != st:
                    continue
                print(f" {ST_ICON[st]} {i.get('seq', '?'):>3}. "
                      f"{i['name']:<16} {st:<4} {i['detail']}")
    else:
        print("  没有需要关注的项目。")
    print(bar)
    if show_pass:
        print(f"{ST_ICON['PASS']} 通过 {n_pass} 项")
        for i in r.items:
            if i["status"] == "PASS":
                print(f" {ST_ICON['PASS']} {i.get('seq', '?'):>3}. "
                      f"{i['name']:<16} PASS {i['detail']}")
    else:
        print(f"{ST_ICON['PASS']} 通过 {n_pass} 项"
              f"（默认折叠，加 --show-pass 展开）")
    if s.get("skipped"):
        print(f"{ST_ICON['SKIP']} 跳过 {s['skipped']} 项"
              f"（加 --show-skip 展开）")
    print(bar)
    v = s["verdict"]
    print(f"结论：{ST_LABEL_FULL[v]}")


def auto_checks(api: Api, r: R, model: str, do_collect: bool,
                device_id: str = "", account: str = "", password: str = "",
                require_ssd: bool = False) -> None:
    """Use the same execution and acceptance engine as the Orange Pi panel."""
    from urllib.parse import urlsplit
    from orangepi_modular import inspect
    target = urlsplit(api.base)
    if model:
        status, session = api.get('/api/v2/session')
        if status != 200 or session.get('state') in ('preparing', 'recording', 'stopping', 'finalizing'):
            r.add('ACC-selection', '相机选型', 'FAIL', '设备会话未确认空闲，无法切换型号')
            return
        slot = {'233': 'ego-lite-01', '235': 'ego-std-235'}[model]
        status, result = api.put('/api/v2/device-selection', {'camera_device': slot})
        if status != 200:
            r.add('ACC-selection', '相机选型', 'FAIL', '设备槽位切换未完成')
            return
        time.sleep(3)
        device_id = slot
    config = dict(host=target.hostname, api_port=target.port or 18000,
                  acceptance=device_id or 'auto', test_scope='all',
                  test_record=do_collect, capture_preview=do_collect,
                  record_seconds=15, require_ssd=require_ssd,
                  test_login=bool(account and password),
                  login_account=account, login_password=password)
    session = inspect(config)
    r.meta.update(session.get('device_info') or {})
    r.meta['acceptance_device'] = session.get('acceptance_device', '')
    r.meta['shared_report'] = session['report']
    statuses = {'通过': 'PASS', '失败': 'FAIL', '待确认': 'WARN', '未测': 'SKIP', '未执行': 'SKIP'}
    for row in session['cases']:
        r.add(row['id'], row['title'], statuses[row['status']], row.get('detail', ''), 'shared-inspection')
        if r.items and r.items[-1]['id'] == row['id']:
            module = row.get('module', '')
            group = next((value for word, value in (
                ('存储', 'storage'), ('网络', 'network'), ('供电', 'power'),
                ('账号', 'account')) if word in module), 'device' if row.get('scope') == 'peripheral' else 'product')
            r.items[-1]['group'] = group
    if session.get('error'):
        r.add('ACC-engine', '巡检执行', 'FAIL', session['error'])


def _queue_history(api: Api, r: R) -> None:
    """读上一轮采集残留在 /api/v2/session 里的队列与丢帧指标。

    这是判定"队列溢出"最直接的证据，且不需要真的启一轮采集：
      queue_high_watermark / queue_capacity  -> 队列峰值水位
      drop_count / writer_rejected_count     -> 丢弃数
      streams[].missing_count / actual_rate_hz / max_gap_ns -> 单流掉帧与抖动
    """
    st, s = api.get("/api/v2/session")
    if st != 200 or not isinstance(s, dict):
        r.add("QUEUE-HIST", "上轮队列指标", "WARN", f"读取失败 HTTP {st}", "/api/v2/session")
        return
    rec = s.get("recorder") or {}
    if not rec:
        r.add("QUEUE-HIST", "上轮队列指标", "SKIP", "无历史采集记录，需先跑一轮 --do-collect", "/api/v2/session")
        return

    cap = rec.get("queue_capacity") or 0
    hwm = rec.get("queue_high_watermark") or 0
    pct = (hwm / cap * 100) if cap else 0.0
    drop = rec.get("drop_count") or 0
    rej = rec.get("writer_rejected_count") or 0
    lat = rec.get("disk_latency_ms") or 0.0

    ok = (drop == 0 and rej == 0 and (pct < 50 if cap else True))
    r.add("QUEUE-HIST", "上轮队列指标",
          "PASS" if ok else "FAIL",
          f"水位 {hwm}/{cap} ({pct:.2f}%) drop={drop} rejected={rej} "
          f"磁盘延迟={lat:.1f}ms session={rec.get('session_id', '-')}",
          "/api/v2/session")

    # 逐条数据流：掉帧与频率稳定性
    for topic, v in (rec.get("streams") or {}).items():
        miss = v.get("missing_count") or 0
        hz = v.get("actual_rate_hz")
        gap = v.get("max_gap_ns")
        gap_ms = (gap / 1e6) if gap else 0.0
        short = topic.rsplit("/", 1)[-1]
        sok = miss == 0 and (gap_ms < 50 if gap else True)
        r.add(f"STREAM-{short}", f"数据流 {short}",
              "PASS" if sok else "FAIL",
              f"{v.get('message_count')} 条 掉帧={miss} 实测={hz}Hz 最大间隔={gap_ms:.1f}ms",
              "/api/v2/session")


def _file_index(api: Api) -> dict:
    """/api/v2/files 的 {path: 文件信息} 索引，用于比对采集前后新增了哪个文件。"""
    st, j = api.get("/api/v2/files")
    if st == 200 and isinstance(j, list):
        return {f.get("path"): f for f in j if isinstance(f, dict)}
    return {}


# /api/v2/session/stop 的 body 里 command_id 是**必填**（实测 2026-10-03）：
#   不带 body -> 422 {"loc":["body"],"msg":"Field required"}
#   带 {}     -> 422 {"loc":["body","command_id"],"msg":"Field required"}
# 这个坑很阴险：stop 失败设备不会报错，只是**继续录**，于是 message_count 一路涨，
# 下一轮 DATA-* 全判"条数超预期 262%"，看起来像数据异常，其实是上轮没停干净。
def _stop_session(api: Api, command_id: str, tries: int = 3) -> tuple[int, object]:
    """停采并确认真的停了。返回 (最后一次 HTTP 码, 响应体)。"""
    last: tuple[int, object] = (0, "")
    for i in range(tries):
        last = api.post("/api/v2/session/stop",
                        {"command_id": command_id, "reason": "operator_request"})
        if last[0] < 400:
            break
        time.sleep(1.5)
    if last[0] < 400:
        # 落盘要时间，轮询等它真的离开 recording
        for _ in range(12):
            st, s = api.get("/api/v2/session")
            if st == 200 and isinstance(s, dict) and s.get("state") != "recording":
                break
            time.sleep(1)
    return last


def _collect_round(api: Api, r: R, seconds: float = 8.0,
                   expect_imu_hz: float = 0.0, expect_cam_hz: float = 0.0) -> None:
    """真的采一轮：启采 -> 计时 -> 停采 -> 校验落盘文件与各数据流实际条数。

    这是脚本里唯一做"动作"的部分，判定不看配置、只看结果：
      1. /api/v2/files 里必须出现新文件，且 size_bytes > 100KB、时长 ≈ seconds
      2. IMU 流 message_count 必须 ≈ 频率 × **设备自报时间跨度**，missing_count == 0
      3. 相机流同理
      4. 队列水位 < 50% 且 drop_count == 0

    ⚠️ 期望条数**不能拿本地秒表 elapsed 去乘频率**。踩过的坑：stop 失败设备会继续录，
    下一轮 message_count 是"录了多久就累计多少"，用秒表算会报偏差 262%，
    看起来像数据异常其实是上轮没停干净。设备每条流都带 first_time_ns/last_time_ns，
    用它算跨度才是这台设备自己的口径（实测 cnt 与 hz×span 误差 ≤2 条）。
    """
    # 可用于"再开一轮"的空闲态。注意设备停采后是 complete（不是 idle），
    # 实测 idle 几乎不会出现，只在刚重启时才是。只认 idle 会永远判"非空闲"。
    IDLE_STATES = ("idle", "complete", "", None)

    st, cur = api.get("/api/v2/session")
    if st == 200 and isinstance(cur, dict) and cur.get("state") not in IDLE_STATES:
        # 设备还在录（常见于上一轮跑完没停干净）。直接判 FAIL 会让人以为设备坏了，
        # 其实只是脏状态。先尝试停掉再继续测；停不掉才报 FAIL。
        s_st, s_res = _stop_session(api, f"autotest-cleanup-{int(time.time())}")
        if s_st >= 400:
            r.add("E-D-005", "采集启停", "FAIL",
                  f"设备非空闲且停止失败 HTTP {s_st}: {str(s_res)[:150]}", "/api/v2/session")
            return
        st2, cur2 = api.get("/api/v2/session")
        if st2 == 200 and isinstance(cur2, dict) and cur2.get("state") in IDLE_STATES:
            print(f"  ... 已清理残留采集（原 state={cur.get('state')}）")
        else:
            r.add("E-D-005", "采集启停", "FAIL",
                  f"设备非空闲且无法停止 state={(cur2 or {}).get('state') if isinstance(cur2, dict) else cur2}，"
                  f"请手动停止后再测", "/api/v2/session")
            return

    before = _file_index(api)

    cmd_id = f"autotest-{int(time.time())}"
    st, res = api.post("/api/v2/session/start", {"command_id": cmd_id})
    if st >= 400:
        r.add("E-D-005", "采集启停", "FAIL", f"启动失败 HTTP {st}: {str(res)[:150]}", "/api/v2/session/start")
        return
    t0 = time.time()
    try:
        print(f"  ... 采集中 {seconds}s")
        time.sleep(seconds)

        st, s = api.get("/api/v2/session")
        rec = (s or {}).get("recorder") or {}
        print(f"  ... 采集中队列 depth={rec.get('queue_depth')}/{rec.get('queue_capacity')} "
              f"峰值={rec.get('queue_high_watermark')} 丢帧={rec.get('drop_count')}")
    finally:
        # ⚠️ 必须兜住：任何异常/中断都要停采，否则设备会一直留在 recording，
        # 下一轮体检就会误报"当前非空闲"，而且计数还会污染下一轮 DATA-* 判据。实测踩过。
        st2, res2 = _stop_session(api, cmd_id)
        print(f"  ... 已停采 HTTP {st2} {str(res2)[:120]}")

    elapsed = time.time() - t0

    # 等落盘：轮询 /api/v2/files，最多 20s
    new_file = None
    for _ in range(20):
        time.sleep(1)
        after = _file_index(api)
        added = [f for p, f in after.items() if p not in before]
        added = [f for f in added if not str(f.get("name", "")).endswith(".partial")]
        if added:
            new_file = max(added, key=lambda f: f.get("modified_time_ns") or 0)
            break
    if new_file is None:
        after = _file_index(api)
        added = [f for p, f in after.items() if p not in before]
        if added:
            new_file = max(added, key=lambda f: f.get("modified_time_ns") or 0)

    st3, s3 = api.get("/api/v2/session")
    r3 = (s3 or {}).get("recorder") or {}
    end_state = (s3 or {}).get("state") if isinstance(s3, dict) else None
    stop_txt = f"停采HTTP={st2} 末态state={end_state}"

    # --- 断言 1：真的落盘了新文件，且大小、时长对得上
    if not new_file:
        r.add("E-D-005", "采集启停", "FAIL",
              f"停采后 /api/v2/files 未出现新文件（{stop_txt}）"
              + (f" 停采返回={str(res2)[:120]}" if st2 >= 400 else ""),
              "/api/v2/files")
    else:
        size = new_file.get("size_bytes") or 0
        dur = new_file.get("duration_seconds") or 0.0
        size_ok = size > 100 * 1024
        dur_ok = (0.5 * seconds) <= dur <= (2.0 * seconds + 2)
        r.add("E-D-005", "采集启停", "PASS" if (size_ok and dur_ok) else "FAIL",
              f"新文件 {new_file.get('name')} 大小={size/1048576:.1f}MB 时长={dur:.1f}s "
              f"(期望≈{seconds}s) {stop_txt}", "/api/v2/files")
        # 原来这里还挂了一条 E-L-018「采集启停(Livstudio)」，判据、文件、详情
        # 与 E-D-005 完全相同，纯重复，已删。

    # --- 断言 2/3：各数据流实际采到多少条（这才是在"测"IMU，而不是看配置）
    streams = r3.get("streams") or {}
    if not streams:
        r.add("DATA-STREAMS", "数据流实测", "FAIL", "停采后无任何数据流记录", "/api/v2/session")

    # 设备自报总时长，用于交叉核对"停采真的生效了"
    rec_span = 0.0
    g_st, g_s = api.get("/api/v2/session")
    if g_st == 200 and isinstance(g_s, dict):
        a, b = g_s.get("start_time_ns"), g_s.get("stop_time_ns")
        if a and b:
            rec_span = (b - a) / 1e9

    for topic, v in streams.items():
        if not isinstance(v, dict):
            continue
        cnt = v.get("message_count") or 0
        miss = v.get("missing_count") or 0
        hz = v.get("actual_rate_hz")
        ft, lt = v.get("first_time_ns"), v.get("last_time_ns")
        # ⚠️ 用设备自己的时间跨度，不用本地秒表。理由见函数 docstring。
        span = (lt - ft) / 1e9 if (ft and lt and lt > ft) else elapsed
        short = topic.rsplit("/", 1)[-1]
        exp_hz = expect_imu_hz if "imu" in topic.lower() else expect_cam_hz
        hz_txt = f"{hz}Hz" if hz else "未知"
        if exp_hz:
            exp_cnt = exp_hz * span
            dev = abs(cnt - exp_cnt) / exp_cnt if exp_cnt else 1.0
            hz_dev = abs((hz or 0) - exp_hz) / exp_hz
            ok = miss == 0 and dev <= 0.25 and hz_dev <= 0.05
            r.add(f"DATA-{short}", f"实测 {short}",
                  "PASS" if ok else "FAIL",
                  f"实测 {cnt} 条 / 期望≈{exp_cnt:.0f} ({exp_hz}Hz×{span:.1f}s 设备自报时长) "
                  f"偏差{dev*100:.0f}% 掉帧={miss} 实测频率={hz_txt}"
                  + (f" 频率偏差{hz_dev*100:.1f}%" if hz_dev > 0.05 else ""),
                  "/api/v2/session")
        else:
            r.add(f"DATA-{short}", f"实测 {short}", "PASS" if cnt > 0 and miss == 0 else "FAIL",
                  f"{cnt} 条 掉帧={miss} 实测={hz_txt} 时长={span:.1f}s（未给期望频率，只校验非零）",
                  "/api/v2/session")

    # 停采时长自检：设备说它录了远超我们要求的时间，说明前面有残留采集没清干净，
    # 或者 stop 没生效。这条是给 DATA-* 兜底的 —— 不然条数超标会误导成"数据异常"。
    if rec_span:
        dur_ok = (0.5 * seconds) <= rec_span <= (2.0 * seconds + 3)
        r.add("E-D-008", "采集时长", "PASS" if dur_ok else "WARN",
              f"设备自报 start→stop={rec_span:.1f}s（本地计时 {elapsed:.1f}s，要求 {seconds}s）",
              "/api/v2/session")

    # --- 断言 4：队列没有溢出
    cap = r3.get("queue_capacity") or 0
    hwm = r3.get("queue_high_watermark") or 0
    drop = r3.get("drop_count") or 0
    pct = (hwm / cap * 100) if cap else 0.0
    r.add("IMU-QUEUE", "队列溢出", "PASS" if (drop == 0 and pct < 50) else "FAIL",
          f"本次实测 水位 {hwm}/{cap} ({pct:.2f}%) drop={drop} 磁盘延迟={r3.get('disk_latency_ms', 0):.1f}ms",
          "/api/v2/session")


# ------------------------------------------------------------------ 人工项


MANUAL = ["E-D-001", "E-D-002", "E-E-008", "E-L-012", "E-L-014", "E-L-016"]


def manual_checks(r: R, skip: bool) -> None:
    appeared = {i["id"] for i in r.items}
    # 自动检查已给出结论的（非 SKIP）不再问人工；--no-manual 时只要出现过就不重复记
    covered = appeared if skip else {i["id"] for i in r.items if i["status"] != "SKIP"}
    todo = [c for c in MANUAL if c not in covered]
    if skip:
        for cid in todo:
            r.add(cid, next((c["func"] for c in CASES if c["id"] == cid), cid), "SKIP", "已跳过", "")
        return
    if not todo:
        print("\n--- 人工确认项 ---（已全部被自动检查覆盖）")
        return
    print("\n--- 人工确认项 ---")
    idx = {c["id"]: c for c in CASES}
    for cid in todo:
        c = idx.get(cid)
        if not c:
            continue
        print(f"\n{cid}  {c['module']} / {c['func']}")
        print(f"  步骤: {c['steps']}")
        print(f"  标准: {c['crit']}")
        print(f"  要点: {c.get('hint','')}")
        try:
            while True:
                v = input("  [P]通过 [F]失败 [B]阻塞 [S]跳过 > ").strip().upper()
                if v and v[0] in "PFBS":
                    break
            note = input("  备注(可留空) > ").strip()
            if v[0] == "F" and not note:
                note = input("  [失败必填] 现象 > ").strip() or "(未填写)"
        except EOFError:
            print("\n(输入中断，剩余人工项标记为跳过)")
            for rest in todo[todo.index(cid):]:
                rc = idx.get(rest)
                r.add(rest, rc["func"] if rc else rest, "SKIP", "输入中断未确认", "人工")
            return
        st = {"P": "PASS", "F": "FAIL", "B": "WARN", "S": "SKIP"}[v[0]]
        r.add(cid, c["func"], st, note or "(无备注)", "人工")


# ------------------------------------------------------------------ 报告


def write_report(r: R, host: str, device: str) -> str:
    tally = {k: 0 for k in ("PASS", "FAIL", "WARN", "SKIP")}
    for it in r.items:
        tally[it["status"]] += 1
    color = {"PASS": ("#27500A", "#EAF3DE"), "FAIL": ("#791F1F", "#FCEBEB"),
             "WARN": ("#633806", "#FAEEDA"), "SKIP": ("#666", "#F1F1EF")}
    # 报告主体用 numbered()：序号 = 执行顺序的 1..N，和控制台/GUI/JSON 完全同号。
    # 原始 ID（E-D-003 / DQ-401）降级成序号下面的灰色小字 —— 现场沟通直接说
    # 「第 12 项」，要回查飞书用例表时再看那行小字，不用在一串 ID 里找。
    # 分区排版：把「需要关注」（失败 + 告警）提到最前，通过项沉到后面。
    # 之前 30 多行混排，2 个失败夹在中间，现场要一行行找 —— 分区后打开
    # 报告第一眼就是问题项。序号仍是执行顺序的 1..N（不重编），所以
    # 「第 14 项」在报告/控制台/GUI 里还是同一条。
    numbered = r.numbered()
    buckets = {"FAIL": [], "WARN": [], "PASS": [], "SKIP": []}
    for i in numbered:
        buckets[i["status"]].append(i)

    def grp_row(key: str, title: str, note: str) -> str:
        return (f"<tr class='grp {key}' data-grp='{key}'><td colspan='5'>"
                f"{title}<span class='cnt'>{note}</span></td></tr>")

    def row_html(i: dict, gkey: str) -> str:
        c = color[i["status"]]
        return (f"<tr class='row' data-st='{i['status']}' data-grp='{gkey}'>"
                f"<td class='no'><b>{i['no']}</b><i>{html.escape(i['id'])}</i></td>"
                f"<td><span class='st' style='background:{c[1]};color:{c[0]}'>"
                f"{ST_LABEL[i['status']]}"
                f"<span class='en'>{i['status']}</span></span></td>"
                f"<td>{html.escape(i['name'])}</td><td>{html.escape(i['detail'])}</td>"
                f"<td><code>{html.escape(i['src'])}</code></td></tr>")

    parts: list[str] = []
    need = buckets["FAIL"] + buckets["WARN"]     # 失败在前，同组按序号
    if need:
        parts.append(grp_row("need", "⚠ 需要关注", " %d 项 · 失败 %d · 告警 %d"
                             % (len(need), len(buckets["FAIL"]), len(buckets["WARN"]))))
        parts += [row_html(i, "need") for i in need]
    if buckets["PASS"]:
        parts.append(grp_row("ok", "✔ 通过", " %d 项" % len(buckets["PASS"])))
        parts += [row_html(i, "ok") for i in buckets["PASS"]]
    if buckets["SKIP"]:
        parts.append(grp_row("skip", "- 跳过", " %d 项" % len(buckets["SKIP"])))
        parts += [row_html(i, "skip") for i in buckets["SKIP"]]
    rows = "".join(parts)
    doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>Ego-Std API 检查 {html.escape(device)}</title><style>
body{{font:14px/1.6 system-ui,'Segoe UI',sans-serif;margin:0;padding:28px;color:#222;background:#fff}}
h1{{font-size:18px;font-weight:500;margin:0 0 4px}}
.meta{{color:#666;font-size:12px;margin-bottom:14px}}
.cards{{display:flex;gap:12px;margin:0 0 16px}}
.card{{flex:1;border:1px solid #d8d6cf;border-radius:10px;padding:12px 14px}}
.card b{{display:block;font-size:22px;font-weight:500}}
.bar{{margin:0 0 14px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}}
.bar button{{font:13px/1 system-ui,'Segoe UI',sans-serif;padding:6px 12px;border-radius:7px;
border:1px solid #c9c6bd;background:#fff;color:#333;cursor:pointer}}
.bar button:hover{{background:#f3f1ec}}
.bar button.on{{background:#27500A;color:#fff;border-color:#27500A}}
.bar .hint{{color:#666;font-size:12px;margin-left:4px}}
table{{width:100%;border-collapse:collapse;border:1px solid #d8d6cf;border-radius:10px;overflow:hidden}}
th{{background:#f5f3ee;text-align:left;font-weight:500;padding:9px 10px;border-bottom:1px solid #d8d6cf;font-size:13px}}
td{{padding:9px 10px;border-bottom:1px solid #eee;vertical-align:top;font-size:13px}}
code{{font-family:ui-monospace,Consolas,monospace;font-size:12px;background:#f3f1ec;padding:1px 5px;border-radius:4px}}
tr.hide{{display:none}}
.idbar{{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 16px}}
.idbox{{flex:1;min-width:170px;border:1px solid #d8d6cf;border-radius:9px;padding:9px 12px;background:#fbfaf7}}
.idbox .k{{color:#666;font-size:11px;margin-bottom:3px}}
.idbox .v{{font-family:ui-monospace,Consolas,monospace;font-size:14px;font-weight:600;color:#14181f;
word-break:break-all}}
/* 状态标识：符号+中文是主判据，底色只是辅助；.en 是给对号入座用的英文缩写 */
.st{{display:inline-block;white-space:nowrap;border-radius:5px;padding:2px 8px;
font-weight:600;font-size:12px}}
.st .en{{opacity:.55;font-size:10px;margin-left:5px;font-weight:500}}
.legend{{margin:0 0 14px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;
font-size:12px;color:#666}}
.legend b{{color:#333;font-weight:600}}
/* 序号列：大号数字是主引用（「第 12 项」），下面灰色小字是原始用例号 */
td.no{{width:74px;text-align:center;line-height:1.25}}
td.no b{{display:block;font-size:15px;font-weight:600;color:#14181f}}
td.no i{{display:block;font-style:normal;font-size:10px;color:#b3afa6;
font-family:ui-monospace,Consolas,monospace;word-break:break-all}}
/* 分区标题行：把「需要关注」和「通过」隔开，定位问题时不用逐行翻 */
tr.grp td{{background:#eceae4;font-weight:600;font-size:12.5px;color:#4a4941;
padding:7px 10px}}
tr.grp .cnt{{font-weight:400;color:#8d8878;margin-left:6px}}
tr.grp.need td{{background:#fbece7;color:#9c3a24}}
tr.grp.ok td{{background:#eaf2e4;color:#3f6b2a}}
tr.grp.skip td{{background:#f1f1ef;color:#6b7280}}
</style></head><body>
<h1>LivUmi-Ego-Std 设备体检报告</h1>
<div class="meta">主机 {html.escape(host)} ·
{html.escape(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))}</div>
<div class="idbar">
<div class="idbox"><div class="k">设备 SN</div><div class="v">{html.escape(r.meta.get("sn") or "未取到")}</div></div>
<div class="idbox"><div class="k">软件版本</div><div class="v">{html.escape(r.meta.get("version") or "未取到")}</div></div>
<div class="idbox"><div class="k">平台设备 ID</div><div class="v">{html.escape(r.meta.get("ldp_id") or "未取到")}</div></div>
<div class="idbox"><div class="k">相机型号 / 芯片 SN</div><div class="v">{html.escape((r.meta.get("model") or device) + (" · " + r.meta["camera_sn"] if r.meta.get("camera_sn") else ""))}</div></div>
</div>
<div class="cards">
<div class="card"><b>{len(r.items)}</b>检查项</div>
<div class="card"><b style="color:#27500A">{tally['PASS']}</b>{ST_LABEL_FULL['PASS']}</div>
<div class="card"><b style="color:#A32D2D">{tally['FAIL']}</b>{ST_LABEL_FULL['FAIL']}</div>
<div class="card"><b style="color:#BA7517">{tally['WARN']}</b>{ST_LABEL_FULL['WARN']}</div>
<div class="card"><b style="color:#666">{tally['SKIP']}</b>{ST_LABEL_FULL['SKIP']}</div>
</div>
<div class="legend">
<b>结果标识：</b>
{''.join(f"<span class='st' style='background:{color[k][1]};color:{color[k][0]}'>"
         f"{ST_LABEL_FULL[k]}</span>" for k in ('PASS', 'WARN', 'FAIL', 'SKIP'))}
<span>（符号与文字为准，颜色仅作辅助）</span>
</div>
<div class="legend" style="margin-top:-6px">
<span>共 {len(r.items)} 项，分两区读：上面<b>「需要关注」</b>是失败和告警，
下面<b>「通过」</b>是没问题的，不用逐行翻。序号 1…{len(r.items)}
对控制台/表格同一行；序号下的灰色小字是原始用例号（对飞书用例表用）。</span>
</div>
<div class="bar">
<button data-f="ALL" class="on">全部</button>
<button data-f="NEED">只看需要关注</button>
<button data-f="PASS">只看 {ST_LABEL['PASS']}</button>
<button data-f="FAIL">只看 {ST_LABEL['FAIL']}</button>
<button data-f="WARN">只看 {ST_LABEL['WARN']}</button>
<button data-f="SKIP">只看 {ST_LABEL['SKIP']}</button>
<span class="hint">点按钮筛选表格行</span>
</div>
<table><thead><tr><th>序号</th><th>结果</th><th>项目</th><th>详情</th><th>来源</th></tr></thead>
<tbody>{rows}</tbody></table>
<script>
var bs=[].slice.call(document.querySelectorAll('.bar button'));
var rows=[].slice.call(document.querySelectorAll('tr.row'));
var grps=[].slice.call(document.querySelectorAll('tr.grp'));
var NEED=['FAIL','WARN'];
function match(tr,f){{
  if(f==='ALL') return true;
  if(f==='NEED') return NEED.indexOf(tr.dataset.st)>=0;
  return tr.dataset.st===f;
}}
bs.forEach(function(b){{b.onclick=function(){{
  var f=b.dataset.f;
  bs.forEach(function(x){{x.classList.toggle('on',x===b)}});
  rows.forEach(function(tr){{tr.classList.toggle('hide',!match(tr,f))}});
  // 分区标题跟着自己那一区一起显隐，空了就藏起来
  grps.forEach(function(g){{
    var n=rows.filter(function(tr){{
      return tr.dataset.grp===g.dataset.grp && !tr.classList.contains('hide');
    }}).length;
    g.classList.toggle('hide', n===0);
  }});
}}}});
</script></body></html>"""
    os.makedirs(OUT, exist_ok=True)
    p = os.path.join(OUT, f"apicheck_{device}.html")
    with open(p, "w", encoding="utf-8") as f:
        f.write(doc)
    return p


def upload(r: R, dry: bool) -> None:
    by_id = {i["id"]: i for i in r.items}
    first, last = FEISHU["first_row"], FEISHU["first_row"] + len(CASES) - 1
    rng = f"{FEISHU['sheet_id']}!{FEISHU['result_col']}{first}:{FEISHU['note_col']}{last}"
    mp = {"PASS": "P", "FAIL": "F", "WARN": "B", "SKIP": "S"}
    values = [[mp.get(by_id[c["id"]]["status"], ""),
               by_id[c["id"]]["detail"][:200] if c["id"] in by_id else ""]
              for c in CASES]
    payload = json.dumps({"valueRange": {"range": rng, "values": values}}, ensure_ascii=False)
    if dry:
        print("将写入", rng)
        print(json.dumps(values, ensure_ascii=False, indent=1))
        return
    import subprocess
    r2 = subprocess.run(["lark-cli", "api", "PUT",
                         f"/open-apis/sheets/v2/spreadsheets/{FEISHU['sheet_token']}/values",
                         "--data", payload], capture_output=True, text=True, encoding="utf-8")
    print(r2.stdout or r2.stderr)


# ------------------------------------------------------------------ main


def main() -> None:
    ap = argparse.ArgumentParser(description="Ego-Std 设备 API 自动体检")
    ap.add_argument("--host", default=None,
                    help="设备 IP；省略则读 device_ip.txt，没有就自动扫描本机网段")
    ap.add_argument("--port", type=int, default=18000)
    ap.add_argument("--device", "-d", default="DUT")
    ap.add_argument("--model", default="", choices=["", "233", "235"],
                    help="相机型号：233→设备槽位 ego-lite-01，235→ego-std-235。"
                         "会先切槽位再自检（采集中会自动先停采），并按型号校验收分辨率")
    ap.add_argument("--device-id", default="auto",
                    help="目标逻辑设备 id，用于门禁检查（默认 ego-std-235）")
    ap.add_argument("--account", default="", help="Livstudio 账号，给了才测登录")
    ap.add_argument("--password", default="", help="Livstudio 密码")
    ap.add_argument("--do-collect", action="store_true", help="实测一轮采集启停（会写文件）")
    ap.add_argument("--no-manual", action="store_true", help="跳过人工确认项")
    ap.add_argument("--show-skip", action="store_true",
                    help="报告里列出被跳过的项（默认只列实检项）")
    ap.add_argument("--show-pass", action="store_true",
                    help="控制台结尾的分组清单里展开通过项（默认只给计数）")
    ap.add_argument("--require-ssd", action="store_true",
                    help="强制要求外挂 SSD（出厂验收场景）。"
                         "默认没插外挂盘也判PASS，仅说明当前测试范围")
    ap.add_argument("--upload", action="store_true", help="回填飞书表格")
    ap.add_argument("--dry-run", action="store_true")
    # --- 下面三个是给 batch_check.py 批量调度用的，人工单台跑不需要 ---
    ap.add_argument("--json-only", action="store_true",
                    help="只把结果 JSON 打到 stdout，不写 HTML/JSON 报告文件（批量用）")
    ap.add_argument("--quiet", action="store_true",
                    help="吞掉逐项日志并收进 JSON 的 log 字段（批量用）")
    ap.add_argument("--exit-code", action="store_true",
                    help="有 FAIL 项时以退出码 1 结束（批量用）")
    args = ap.parse_args()
    import devip
    args.host = devip.resolve_host(args.host)

    if args.quiet:
        # redirect_stdout 是进程级的，所以只能整体包住检查流程。
        # 批量并发跑时不能靠这个，必须靠子进程隔离（见 batch_check.py）。
        cap = io.StringIO()
        with contextlib.redirect_stdout(cap):
            payload = _run_checks(args)
        payload["log"] = cap.getvalue()
    else:
        payload = _run_checks(args)

    if args.json_only:
        # 保证 stdout 干净：批量端直接 json.loads 这段
        print(json.dumps(payload, ensure_ascii=False))
    else:
        r = _LAST_R[0]
        # 跑完先给一份分组清单（失败→告警→通过），省得在一屏流水里翻问题项
        print_grouped_summary(r, payload["summary"], show_pass=args.show_pass)
        os.makedirs(OUT, exist_ok=True)
        jp = os.path.join(OUT, f"apicheck_{args.device}.json")
        with open(jp, "w", encoding="utf-8") as f:
            # ⚠️ 原来只写 host/device/at/items，把 meta 整块丢了 ——
            # 也就是说"读 JSON 的人"拿不到 SN 和版本号，只有看 stdout 才有。
            # 报告要的设备身份字段必须落盘。
            json.dump({"host": args.host, "device": args.device,
                       "at": payload["at"], "summary": payload["summary"],
                       "meta": r.meta, "items": r.numbered()},
                      f, ensure_ascii=False, indent=2)
        p = write_report(r, args.host, args.device)
        print(f"\nJSON -> {jp}")
        print(f"报告 -> {p}")
        if args.upload or args.dry_run:
            upload(r, args.dry_run)

    if args.exit_code and payload["summary"]["FAIL"]:
        sys.exit(1)


_LAST_R: list = [None]


def _run_checks(args) -> dict:
    """跑一遍全部检查并返回可 JSON 序列化的结果。拆出来是为了让 main 便于包 redirect_stdout。"""
    api = Api(args.host, args.port)
    print(f"目标 {args.host}:{args.port}  只读体检{'' if args.do_collect else '（不启停采集）'}")
    # 默认隐藏 SKIP 项（报告只列实检项）；--show-skip 可把跳过项也列出来
    r = R(hide_skip=not args.show_skip)
    auto_checks(api, r, args.model, args.do_collect, args.device_id, args.account,
                   args.password, require_ssd=args.require_ssd)
    manual_checks(r, args.no_manual)
    _LAST_R[0] = r
    return {"host": args.host, "port": args.port, "device": args.device,
            "at": datetime.now().isoformat(timespec="seconds"),
            "summary": summarize(r), "meta": r.meta, "items": r.numbered()}


if __name__ == "__main__":
    main()
