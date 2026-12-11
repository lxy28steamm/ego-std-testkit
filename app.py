# -*- coding: utf-8 -*-
"""Ego-Std 测试工作台（桌面版）

把 ego-std-test 目录下的一堆命令行脚本，包成一个大窗口：
    左边选功能 → 右边填参数 → 点开始 → 实时输出 + 红绿灯结论。

设计原则（给团队新人用）：
    1. 不需要记任何命令，也不用手敲 --host
    2. 跑完直接给「能不能交」的结论，不靠人读日志
    3. 危险操作（写文件、真采集）默认不勾，要手动打开

运行：  python app.py
截图：  python app.py --screenshot out.png     （渲染主窗口后退出）
"""
from __future__ import annotations

import os
import re
import sys
import json
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import (
    Qt, QProcess, QProcessEnvironment, QObject, Signal, QSize, QThread, QTimer, QEvent)
from PySide6.QtGui import QFont, QColor, QTextCursor, QPixmap, QPainter
from PySide6.QtWidgets import (
    QApplication, QWidget, QMainWindow, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QLineEdit, QPushButton, QCheckBox, QComboBox, QSpinBox, QDoubleSpinBox,
    QPlainTextEdit, QTableWidget, QTableWidgetItem, QListWidget, QListWidgetItem,
    QStackedWidget, QSplitter, QGroupBox, QFrame, QFileDialog, QMessageBox,
    QHeaderView, QStatusBar, QSizePolicy, QAbstractItemView, QProgressBar,
)

BASE = Path(__file__).resolve().parent
from app_patrol_panel import AppPatrolPanel
from orangepi_panel import OrangePiPanel
PYEXE = sys.executable
DEVICE_FILE = BASE / "device_ip.txt"
EXPORT_DIR = BASE / "out"          # 与 ego_api_test.py 的报告目录保持一致

# 结果行形如：  [+]   3. 采集控制台        PASS  state=healthy
# 第 2 段是执行顺序序号（1..N），和报告/JSON 里是同一个号
RESULT_RE = re.compile(
    r"^\s*\[([+x!\-])\]\s+(\d+)\.\s+(.*?)\s+(PASS|FAIL|WARN|SKIP)\b\s*(.*)$"
)
# 旧格式（编号改造前的 `[+] E-D-003 采集控制台 PASS ...`）留作兜底：
# 万一调的是别的 checkout 里的老引擎，也不至于整张表解析不出来。
RESULT_RE_LEGACY = re.compile(
    r"^\s*\[([+x!\-])\]\s+(\S+)\s+(.*?)\s+(PASS|FAIL|WARN|SKIP)\b\s*(.*)$"
)
FLAG2STATUS = {"+": "PASS", "x": "FAIL", "!": "WARN", "-": "SKIP"}

# 结尾两行设备身份（ego_api_test.py 的 identity_lines() 打的），GUI 顺手抓下来放进
# 结论横幅：跑完一眼看到「这是哪台、什么版本、平台 ID」，不用再翻日志或报告。
# 列之间是 ≥2 个空格，所以用 \s{2,} 切，别用单个空格（值本身可能含空格）。
IDENT_RE = re.compile(r"^设备SN\s+(.+?)\s{2,}软件版本\s+(.+?)\s*$")
IDENT2_RE = re.compile(r"^平台ID\s+(.+?)\s{2,}相机SN\s+(\S+)\s*$")

C_OK, C_BAD, C_WARN, C_SKIP = "#1a7f37", "#c62828", "#b26a00", "#6b7280"
BG_OK, BG_BAD, BG_WARN, BG_SKIP = "#e8f5e9", "#fdecea", "#fff5e5", "#f2f3f5"

# 状态文字标识：不能只靠颜色区分（黑白截图/压缩/色觉障碍都会失效）。
# 每个状态一律「符号 + 中文」，颜色只当辅助。
ST_LABEL = {"PASS": "✔ 通过", "FAIL": "✘ 失败", "WARN": "! 告警", "SKIP": "- 跳过"}
ST_LABEL_EN = {"PASS": "✔ PASS", "FAIL": "✘ FAIL", "WARN": "! WARN", "SKIP": "- SKIP"}

MONO = "Consolas"


# --------------------------------------------------------------------- 设备 IP

def load_device_ip() -> str:
    """优先级：device_ip.txt > 环境变量 EGO_HOST > 空。"""
    for p in (DEVICE_FILE, BASE / "device_ip.txt"):
        try:
            for ln in p.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    return ln
        except Exception:  # noqa: BLE001
            pass
    return os.environ.get("EGO_HOST", "")


def save_device_ip(ip: str) -> None:
    try:
        DEVICE_FILE.write_text(
            "# ego 设备 IP —— 由测试台自动维护\n" + ip.strip() + "\n",
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001
        pass


def probe_host(ip: str, port: int = 18000, timeout: float = 1.5) -> bool:
    """拉一次 /api/v2/health，通了才算真设备（端口开着不代表是设备）。"""
    import socket
    import urllib.request
    try:
        with urllib.request.urlopen(
            f"http://{ip}:{port}/api/v2/health", timeout=timeout
        ) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _probe(ip: str, port: int = 18000, timeout: float = 2.0) -> bool:
    """IP 范围探测用：拉一次 /api/v2/health，通了才算设备。"""
    import urllib.request
    try:
        with urllib.request.urlopen(
                f"http://{ip}:{port}/api/v2/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ 进程封装

class Runner(QObject):
    """跑一个子进程（调用同目录下的 .py 脚本），把 stdout 按行抛出来。"""

    line = Signal(str)
    finished = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.setWorkingDirectory(str(BASE))
        # 子进程的 stdin 接到空设备：万一有脚本想交互式读输入（input/getpass），
        # 会立刻读到 EOF 报错，而不是永久阻塞等一个永远不会来的输入。
        # 这个 bug 现场出现过 —— 采传缺密码时界面「卡住不动」，没有任何提示。
        try:
            self.proc.setStandardInputFile(QProcess.nullDevice())
        except Exception:
            pass   # 老版本 Qt 没有 nullDevice()，不影响主流程
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._done)
        self.proc.errorOccurred.connect(self._error)
        self._buf = b""

    def start(self, args: list[str], extra_env: dict | None = None) -> bool:
        if self.running:
            return False
        script = BASE / args[0]
        if not script.exists():
            self.line.emit(f"[错误] 找不到脚本 {script}")
            self.finished.emit(-1)
            return False
        self._buf = b""
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("PYTHONUTF8", "1")
        # GUI 起的子进程统一打上「没有终端」标记：脚本里任何交互式读取都要
        # 立刻失败，不能停在那等输入 —— 否则界面表现是「卡住不动」。
        # 注意不能只靠 sys.stdin.isatty() 判断：Windows 的 NUL 设备（QProcess
        # 的 nullDevice）会让它返回 True，见 collect_and_upload.stdin_is_real_tty。
        env.insert("EGO_NONINTERACTIVE", "1")
        for k, v in (extra_env or {}).items():
            env.insert(k, v)
        self.proc.setProcessEnvironment(env)
        self.line.emit(f"$ {PYEXE} {' '.join(args)}")
        self.line.emit("-" * 68)
        self.proc.setProgram(PYEXE)
        self.proc.setArguments(args)
        self.proc.start()
        return True

    def stop(self) -> None:
        if self.running:
            self.line.emit("[已手动停止]")
            self.proc.kill()

    @property
    def running(self) -> bool:
        return self.proc.state() != QProcess.NotRunning

    def _read(self) -> None:
        self._buf += bytes(self.proc.readAllStandardOutput())
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            self.line.emit(raw.decode("utf-8", "replace").rstrip("\r"))

    def _done(self, code: int, _status) -> None:
        if self._buf:
            self.line.emit(self._buf.decode("utf-8", "replace").rstrip("\r"))
            self._buf = b""
        self.finished.emit(code)

    def _error(self, err) -> None:
        if err == QProcess.FailedToStart:
            self.line.emit("[错误] 子进程启动失败")


# ------------------------------------------------------------------ 基础面板

class Panel(QWidget):
    """一个功能页：标题 + 参数行 + 按钮 + 输出区。子类只需描述参数与命令。"""

    title = "功能"
    desc = ""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.runner = Runner(self)
        self.runner.line.connect(self.append)
        self.runner.finished.connect(self.on_finished)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        h = QLabel(self.title)
        h.setStyleSheet("font-size:17px;font-weight:600;color:#14181f")
        root.addWidget(h)
        if self.desc:
            d = QLabel(self.desc)
            d.setWordWrap(True)
            d.setStyleSheet("color:#5b6472;font-size:12px")
            root.addWidget(d)

        self.ctrl = QWidget()
        self.ctrl_layout = QGridLayout(self.ctrl)
        self.ctrl_layout.setContentsMargins(0, 4, 0, 0)
        self.ctrl_layout.setHorizontalSpacing(10)
        self.ctrl_layout.setVerticalSpacing(8)
        root.addWidget(self.ctrl)
        self.build_controls()

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_run = QPushButton("开始")
        self.btn_run.setFixedHeight(34)
        self.btn_run.setMinimumWidth(110)
        self.btn_run.setStyleSheet(
            "QPushButton{background:#1f6feb;color:#fff;border:none;border-radius:6px;"
            "font-size:14px;font-weight:600;padding:0 18px}"
            "QPushButton:hover{background:#1a63d4}"
            "QPushButton:disabled{background:#b9c2cf}"
        )
        self.btn_run.clicked.connect(self.on_run)
        btn_row.addWidget(self.btn_run)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setFixedHeight(34)
        self.btn_stop.setEnabled(False)
        self.btn_stop.setStyleSheet(
            "QPushButton{background:#fff;color:#c62828;border:1px solid #e0b4b0;"
            "border-radius:6px;font-size:14px;padding:0 16px}"
            "QPushButton:hover{background:#fdecea}"
            "QPushButton:disabled{color:#b9c2cf;border-color:#e3e6ea}"
        )
        self.btn_stop.clicked.connect(self.runner.stop)
        btn_row.addWidget(self.btn_stop)

        self.btn_clear = QPushButton("清空输出")
        self.btn_clear.setFixedHeight(34)
        self.btn_clear.setStyleSheet(
            "QPushButton{background:#fff;color:#3c4553;border:1px solid #d9dee6;"
            "border-radius:6px;font-size:14px;padding:0 16px}"
            "QPushButton:hover{background:#f5f7fa}"
        )
        self.btn_clear.clicked.connect(lambda: self.out.clear())
        btn_row.addWidget(self.btn_clear)
        btn_row.addStretch(1)

        root.addLayout(btn_row)

        self.build_middle(root)

        self.out = QPlainTextEdit()
        self.out.setReadOnly(True)
        self.out.setFont(QFont(MONO, 9))
        self.out.setStyleSheet(
            "QPlainTextEdit{background:#0f1419;color:#d7dde5;border:1px solid #263041;"
            "border-radius:8px;padding:10px;selection-background-color:#264f78}"
        )
        self.out.setPlaceholderText("点「开始」后，这里实时显示运行输出…")
        root.addWidget(self.out, 1)

    # --- 子类可覆写 -------------------------------------------------
    def build_controls(self) -> None:
        hint = QLabel("此功能无参数。")
        hint.setStyleSheet("color:#8b93a1;font-size:12px")
        self.ctrl_layout.addWidget(hint, 0, 0)

    def build_middle(self, root) -> None:
        """可覆写：在按钮行与输出框之间插入自定义控件（如结果表）。"""
        return

    def build_args(self) -> list[str]:
        return []

    def build_env(self) -> dict:
        """给子进程注入的额外环境变量（如云账号密码）。默认无。"""
        return {}

    def on_finished(self, code: int) -> None:
        self.btn_run.setEnabled(True)
        self.btn_stop.setEnabled(False)
        color = "#1a7f37" if code == 0 else "#c62828"
        self.append(f"<b style='color:{color}'>—— 结束（退出码 {code}）——</b>")

    def on_run(self) -> None:
        args = self.build_args()
        if not args:
            return
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.out.clear()
        if not self.runner.start(args, self.build_env()):
            self.on_finished(-1)

    # --- 输出辅助 ---------------------------------------------------
    def append(self, text: str) -> None:
        """colorize 返回带 <span>/<b> 标签时按 HTML 渲染，否则按纯文本。"""
        rendered = self.colorize(text)
        if "<span" in rendered or "<b " in rendered or "<br" in rendered:
            self.out.appendHtml(rendered)
        else:
            self.out.appendPlainText(rendered)
        self.out.moveCursor(QTextCursor.End)

    @staticmethod
    def colorize(line: str) -> str:
        return line


# ================================================================== 各功能面板

class CheckupPanel(Panel):
    title = "设备检查"
    desc = ("对整机做一轮自动巡检：设备在线、相机/存储/网络/登录、IMU 配置与传感器、"
            "可选的采集启停测试。结果仅覆盖本次已执行项目，告警和跳过项需复核。")

    def build_controls(self) -> None:
        g = self.ctrl_layout

        g.addWidget(QLabel("相机型号"), 0, 0)
        self.model = QComboBox()
        # 这两个值不只是"比对分辨率"，还会先 PUT /device-selection 把设备
        # 的相机槽位切成对应那个，再判硬件 —— 233 → ego-lite-01，235 → ego-std-235
        self.model.addItem("不指定（按当前槽位）", "")
        self.model.addItem("233（ego-std）", "233")
        self.model.addItem("235（ego-std235）", "235")
        self.model.setCurrentIndex(0)
        self.model.setFixedWidth(190)
        self.model.setToolTip(
            "会先把设备切到对应相机槽位再自检：\n"
            "  233 → 设备槽位 ego-lite-01\n"
            "  235 → 设备槽位 ego-std-235\n"
            "（切换只改生效槽位，不动已采的数据文件）")
        self.model.currentIndexChanged.connect(lambda _i: self._sync_sel_hint())
        g.addWidget(self.model, 0, 1)

        self.sel_hint = QLabel()
        self.sel_hint.setStyleSheet("color:#8b93a1;font-size:12px")
        g.addWidget(self.sel_hint, 1, 0, 1, 2)

        g.addWidget(QLabel("Livstudio 账号"), 0, 2)
        self.acct = QLineEdit()
        self.acct.setPlaceholderText("留空则不测登录功能")
        g.addWidget(self.acct, 0, 3)

        g.addWidget(QLabel("密码"), 1, 2)
        self.pwd = QLineEdit()
        self.pwd.setEchoMode(QLineEdit.Password)
        self.pwd.setPlaceholderText("可留空")
        g.addWidget(self.pwd, 1, 3)

        self.do_collect = QCheckBox("实测一轮采集（会往设备写文件，约 30 秒）")
        g.addWidget(self.do_collect, 2, 0, 1, 2)

        # 型号列固定宽，把多余空间让给输入框
        g.setColumnStretch(1, 0)
        g.setColumnStretch(3, 1)
        g.setColumnMinimumWidth(2, 90)
        self._sync_sel_hint()

    def _sync_sel_hint(self) -> None:
        m = self.model.currentData()
        slot = {"233": "ego-lite-01", "235": "ego-std-235"}.get(m, "")
        self.sel_hint.setText(
            f"将切到设备槽位 {slot} 后自检" if slot else "不切槽位，按设备当前生效相机检查")

    def build_middle(self, root) -> None:
        self.identity = QLabel("本轮设备信息：等待测试")
        self.identity.setTextFormat(Qt.PlainText)
        self.identity.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.identity.setWordWrap(True)
        self.identity.setStyleSheet(
            "background:#f6f7f9;color:#1f2530;border-radius:6px;padding:10px;font-size:13px")
        root.addWidget(self.identity)
        self.banner = QLabel("")
        self.banner.setVisible(False)
        self.banner.setWordWrap(True)
        root.addWidget(self.banner)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["结果", "序号", "检查项", "详情"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 74)
        # 序号列定宽即可，不然 ResizeToContents 会因为表头文字把它撑开
        hh.setSectionResizeMode(1, QHeaderView.Fixed)
        self.table.setColumnWidth(1, 48)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        # 全混在一张表里，30 多行中找那几个失败要一行行翻。
        # 勾上就只留失败/告警，定位问题直接看最上面几行。
        self.only_problems = QCheckBox("只看问题项（隐藏通过 / 跳过）")
        self.only_problems.toggled.connect(self._apply_filter)
        root.addWidget(self.only_problems)
        self.table.setMaximumHeight(0)  # 先藏着，有结果再展开
        root.addWidget(self.table)

    def _apply_filter(self) -> None:
        on = self.only_problems.isChecked()
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            st = it.data(Qt.UserRole) if it else ""
            self.table.setRowHidden(r, bool(on and st in ("PASS", "SKIP")))
        self._fit_height()

    def _fit_height(self) -> None:
        """按可见行数收表格高度，免得隐藏后留一大片空白。"""
        n = sum(1 for r in range(self.table.rowCount())
                if not self.table.isRowHidden(r))
        self.table.setMaximumHeight(min(240, 34 * n + 8) if n else 0)

    def reset_table(self) -> None:
        self.table.setRowCount(0)
        self.table.setMaximumHeight(0)
        self.banner.setVisible(False)

    def build_args(self) -> list[str]:
        self.reset_table()
        self._tally = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
        self._ident = {}
        self.identity.setText("本轮设备信息：正在读取…")
        args = ["ego_api_test.py", "--no-manual"]
        host = WINDOW.device_ip()
        if host:
            args += ["--host", host]
        m = self.model.currentData()
        if m:
            args += ["--model", m]
        if self.acct.text().strip():
            args += ["--account", self.acct.text().strip(),
                     "--password", self.pwd.text()]
        if self.do_collect.isChecked():
            args.append("--do-collect")
        return args

    def colorize(self, line: str) -> str:
        # 先认设备身份那两行（不是检查项，不进表格，只留给结论横幅用）
        mi = IDENT_RE.match(line)
        if mi:
            self._ident["sn"], self._ident["version"] = mi.group(1), mi.group(2)
            return line
        mi2 = IDENT2_RE.match(line)
        if mi2:
            self._ident["ldp"], self._ident["camera"] = mi2.group(1), mi2.group(2)
            return line
        m = RESULT_RE.match(line)
        if not m:
            m = RESULT_RE_LEGACY.match(line)
        if not m:
            return line
        flag, no, name, status, detail = m.groups()
        self._add_row(status, no, name.strip(), detail.strip())
        col = {"PASS": C_OK, "FAIL": C_BAD, "WARN": C_WARN, "SKIP": C_SKIP}[status]
        return f"  [{flag}] {no:>5} {name.strip():<14} {status:<4} {detail.strip()}"

    def _add_row(self, status: str, no: str, name: str, detail: str) -> None:
        bg = {"PASS": BG_OK, "FAIL": BG_BAD, "WARN": BG_WARN, "SKIP": BG_SKIP}[status]
        col = {"PASS": C_OK, "FAIL": C_BAD, "WARN": C_WARN, "SKIP": C_SKIP}[status]
        r = self.table.rowCount()
        self.table.insertRow(r)
        # 原来这里只放一个「●」，绿的黄的红的全靠颜色认——截图一压就分不清了。
        # 现在直接写「✔ 通过 / ! 告警 / ✘ 失败」，颜色退成辅助。
        st = QTableWidgetItem(ST_LABEL[status])
        st.setData(Qt.UserRole, status)   # 供「只看问题项」筛选判断
        st.setForeground(QColor(col))
        f = st.font()
        f.setBold(True)
        st.setFont(f)
        st.setTextAlignment(Qt.AlignCenter)
        # 「编号」列 = 执行顺序序号（1..N），和报告/JSON 同号，不再显示 E-D-003 那套
        noit = QTableWidgetItem(str(no))
        noit.setTextAlignment(Qt.AlignCenter)
        cells = [st, noit, QTableWidgetItem(name), QTableWidgetItem(detail)]
        for c, it in enumerate(cells):
            it.setBackground(QColor(bg))
            if c in (1, 2, 3):
                it.setForeground(QColor("#1f2530"))
            self.table.setItem(r, c, it)
        self._tally[status] += 1
        if self.only_problems.isChecked() and status in ("PASS", "SKIP"):
            self.table.setRowHidden(r, True)

    def on_finished(self, code: int) -> None:
        super().on_finished(code)
        self._fit_height()
        t = self._tally
        total = sum(t.values())
        d = getattr(self, "_ident", {})
        bits = [f"设备 SN：{d.get('sn') or '未获取'}",
                f"软件版本：{d.get('version') or '未获取'}"]
        if d.get("ldp"):
            bits.append(f"平台 ID：{d['ldp']}")
        self.identity.setText("本轮测试设备　" + "　 | 　".join(bits))
        self.append("本轮测试设备：" + "；".join(bits))
        ident = ""
        if total == 0:
            self._banner("未取得检查结果，请查看运行日志。", BG_WARN, C_WARN)
            return
        summary = (f"共 {total} 项：{t['PASS']} 通过 / {t['FAIL']} 失败 / "
                   f"{t['WARN']} 告警 / {t['SKIP']} 跳过")
        if code != 0:
            self._banner(f"! 检查异常结束，请查看日志　{summary}{ident}", BG_BAD, C_BAD)
        elif t["FAIL"]:
            self._banner(f"✘ 存在未通过项　{summary}{ident}", BG_BAD, C_BAD)
        elif t["WARN"] or t["SKIP"]:
            self._banner(f"! 检查完成，存在待复核项　{summary}{ident}", BG_WARN, C_WARN)
        else:
            self._banner(f"✔ 本次检查通过　{summary}{ident}", BG_OK, C_OK)

    def _banner(self, text: str, bg: str, fg: str) -> None:
        self.banner.setText(text)
        self.banner.setStyleSheet(
            f"background:{bg};color:{fg};border-radius:8px;padding:12px 16px;"
            f"font-size:15px;font-weight:600"
        )
        self.banner.setVisible(True)


class BatchWorker(QObject):
    """在后台线程里跑批量巡检，通过信号把进度抛回界面。"""

    progress = Signal(int, int, str, str, str)   # done, total, ip, verdict, 秒数
    done = Signal(list)                          # 全部结果
    failed = Signal(str)                         # 出错信息

    def __init__(self, ips, workers, timeout, do_collect, model, device_id):
        super().__init__()
        self.ips, self.workers, self.timeout = ips, workers, timeout
        self.do_collect, self.model, self.device_id = do_collect, model, device_id

    def run(self) -> None:
        try:
            import batch_check

            def cb(done: int, total: int, rec: dict) -> None:
                self.progress.emit(done, total, rec["ip"],
                                   rec["verdict"], str(rec["secs"]))

            recs = batch_check.run_batch(
                self.ips, self.workers, self.timeout,
                self.do_collect, self.model, self.device_id, on_progress=cb)
            self.done.emit(recs)
        except Exception as e:  # noqa: BLE001
            self.failed.emit(f"{type(e).__name__}: {e}")


class BatchPanel(Panel):
    title = "批量检查"
    desc = ("对多台设备执行相同检查，支持并发运行。"
            "完成后查看汇总、定位问题并导出报告。")

    def build_controls(self) -> None:
        g = self.ctrl_layout

        g.addWidget(QLabel("设备来源"), 0, 0)
        self.src = QComboBox()
        self.src.addItem("自动扫描本机网段", "discover")
        self.src.addItem("IP 范围（如 192.168.195.20-30）", "range")
        self.src.addItem("指定网段（如 192.168.199）", "net")
        self.src.addItem("设备清单文件（每行一个 IP）", "file")
        self.src.addItem("手动输入（逗号分隔）", "manual")
        self.src.setToolTip(
            "「IP 范围」最快：设备连号时只探这一段，不会扫全网段 254 个地址。\n"
            "「指定网段」用于设备不在本机网段的情况（比如接了交换机/另一个 WiFi）。")
        g.addWidget(self.src, 0, 1)

        g.addWidget(QLabel("头环型号"), 0, 2)
        self.model = QComboBox()
        self.model.addItem("不指定", "")
        self.model.addItem("233（ego-std）", "233")
        self.model.addItem("235（ego-std235）", "235")
        self.model.setCurrentIndex(0)
        self.model.setFixedWidth(170)
        self.model.setToolTip("每台都会先切到对应相机槽位再自检：\n"
                              "233 → ego-lite-01，235 → ego-std-235")
        g.addWidget(self.model, 0, 3)

        g.addWidget(QLabel("并发数"), 1, 0)
        self.workers = QSpinBox()
        self.workers.setRange(1, 20)
        self.workers.setValue(5)
        self.workers.setToolTip("同时测几台。网口/交换机扛得住可以调到 8-10；\n"
                                 "WiFi 环境建议 3-5，太高会互相抢带宽反而变慢。")
        g.addWidget(self.workers, 1, 1)

        g.addWidget(QLabel("单台超时（秒）"), 1, 2)
        self.timeout = QSpinBox()
        self.timeout.setRange(30, 1800)
        self.timeout.setValue(180)
        self.timeout.setToolTip("超时就跳过这台，不让一台卡死拖住整批。")
        g.addWidget(self.timeout, 1, 3)

        # 手动输入 / 文件路径 / 网段 / 范围
        self.path = QLineEdit()
        self.path.setVisible(False)
        g.addWidget(self.path, 2, 0, 1, 4)
        self.src.currentIndexChanged.connect(self._sync_src)

        self.do_collect = QCheckBox("实测一轮采集（会往设备写文件，约 30 秒/台）")
        g.addWidget(self.do_collect, 3, 0, 1, 2)

        self.chk_fail_only = QCheckBox("仅导出未通过设备明细")
        self.chk_fail_only.setToolTip("交付场景常用：只列需要跟进的机器。")
        g.addWidget(self.chk_fail_only, 3, 2)

        g.setColumnStretch(1, 0)
        g.setColumnStretch(3, 1)
        g.setColumnMinimumWidth(2, 90)

    def build_middle(self, root) -> None:
        # 批量页的「停止」要停自己的 QThread，不是基类那个单进程 Runner
        self.btn_stop.clicked.disconnect()
        self.btn_stop.clicked.connect(self._stop)

        # --- 汇总 banner ---
        self.banner = QLabel("")
        self.banner.setVisible(False)
        self.banner.setWordWrap(True)
        root.addWidget(self.banner)

        # --- 设备清单（带复选框）---
        list_row = QHBoxLayout()
        list_row.setSpacing(8)
        list_row.addWidget(QLabel("设备清单"))
        self.list = QListWidget()
        self.list.setMaximumHeight(120)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setStyleSheet(
            "QListWidget{border:1px solid #d9dee6;border-radius:6px;background:#fff;font-size:13px}"
            "QListWidget::item{height:26px;padding-left:6px}"
        )
        list_row.addWidget(self.list, 1)

        btns = QVBoxLayout()
        btns.setSpacing(4)
        b_scan = QPushButton("扫描")
        b_scan.setFixedHeight(28)
        b_scan.setToolTip("扫描本机网段，把所有 ego 设备加进清单（全量，不是只找一台）")
        b_scan.clicked.connect(self.scan_devices)
        btns.addWidget(b_scan)
        b_all = QPushButton("全选")
        b_all.setFixedHeight(28)
        b_all.clicked.connect(lambda: self._check_all(True))
        btns.addWidget(b_all)
        b_none = QPushButton("全不选")
        b_none.setFixedHeight(28)
        b_none.clicked.connect(lambda: self._check_all(False))
        btns.addWidget(b_none)
        list_row.addLayout(btns)
        root.addLayout(list_row)

        # --- 进度条 ---
        self.prog = QProgressBar()
        self.prog.setFixedHeight(16)
        self.prog.setTextVisible(False)
        self.prog.setStyleSheet(
            "QProgressBar{background:#eef0f3;border:none;border-radius:8px}"
            "QProgressBar::chunk{background:#1f6feb;border-radius:8px}"
        )
        root.addWidget(self.prog)
        self.prog_text = QLabel("待开始")
        self.prog_text.setStyleSheet("color:#5b6472;font-size:12px")
        root.addWidget(self.prog_text)

        # --- 结果表 ---
        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels(
            ["IP", "结论", "设备 SN", "软件版本", "状态", "相机",
             "✔通过", "✘失败", "!告警", "耗时"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setShowGrid(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 128)
        for c in range(1, 10):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.setMaximumHeight(0)
        root.addWidget(self.table)

        # --- 导出按钮 ---
        exp = QHBoxLayout()
        exp.setSpacing(8)
        b_html = QPushButton("导出 HTML 报告")
        b_html.setFixedHeight(30)
        b_html.clicked.connect(lambda: self._export("html"))
        exp.addWidget(b_html)
        b_xlsx = QPushButton("导出 Excel")
        b_xlsx.setFixedHeight(30)
        b_xlsx.clicked.connect(lambda: self._export("xlsx"))
        exp.addWidget(b_xlsx)
        b_csv = QPushButton("导出 CSV")
        b_csv.setFixedHeight(30)
        b_csv.clicked.connect(lambda: self._export("csv"))
        exp.addWidget(b_csv)
        b_open = QPushButton("打开输出目录")
        b_open.setFixedHeight(30)
        b_open.clicked.connect(self._open_out)
        exp.addWidget(b_open)
        exp.addStretch(1)
        root.addLayout(exp)

        self._recs: list[dict] = []
        self._summary: dict = {}
        self._thread: QThread | None = None
        self._worker: BatchWorker | None = None

        # 启动即扫一次，省得每次都点
        # 用户主动扫描，避免打开工作台即探测网络。

    # --- 参数区联动 -------------------------------------------------
    PLACEHOLDERS = {
        "discover": "",
        "range": "IP 范围，如 192.168.195.20-30（设备连号时最快，只探这一段）",
        "net": "网段前缀，如 192.168.199（设备不在本机网段时用）",
        "file": "清单文件路径，每行一个 IP，# 开头是注释",
        "manual": "逗号分隔的 IP，如 192.168.195.21,192.168.195.44",
    }

    def _sync_src(self, _idx: int) -> None:
        kind = self.src.currentData()
        self.path.setText("")           # 换来源就清掉上次的输入，免得串味
        self.path.setPlaceholderText(self.PLACEHOLDERS.get(kind, ""))
        self.path.setVisible(kind != "discover")

    # --- 设备清单 ---------------------------------------------------
    def _check_all(self, on: bool) -> None:
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.Checked if on else Qt.Unchecked)

    def _set_devices(self, ips: list[str]) -> None:
        self.list.clear()
        for ip in ips:
            it = QListWidgetItem(ip)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked)
            self.list.addItem(it)
        self.prog_text.setText(
            f"清单 {len(ips)} 台，全部勾选" if ips else "清单是空的，先点「扫描」")

    def _checked_ips(self) -> list[str]:
        out = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.checkState() == Qt.Checked:
                out.append(it.text().strip())
        return out

    def _resolve_src(self) -> tuple[list[str], str]:
        """按当前「设备来源」解析出待测 IP 列表。返回 (ips, 错误信息)，出错时 ips 为空。"""
        import batch_check
        kind = self.src.currentData()
        p = self.path.text().strip()

        if kind == "discover":
            if self.list.count() > 0:
                return [], ""            # 已有扫描结果，直接用清单
            return self._scan_sync(), ""

        if not p:
            return [], f"请在右侧填「{self.src.currentText()}」"

        try:
            if kind == "range":
                cand = batch_check.parse_range(p)
                alive = [ip for ip in cand if _probe(ip)]
                msg = f"范围 {p}：{len(cand)} 个地址，探出 {len(alive)} 台设备"
                return alive, "" if alive else f"{msg}\n没探到设备，确认地址段写对了"
            if kind == "net":
                devices, _, _, nets = __import__("devip").discover(
                    nets=[batch_check.parse_net(p)], timeout=0.3)
                ips = [d["ip"] for d in devices]
                return ips, "" if ips else f"网段 {nets} 里没找到 ego 设备"
            if kind == "file":
                ips = batch_check.read_ip_file(p)
                return ips, "" if ips else f"{p} 里没读到 IP"
            # manual
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", p) and "," not in p:
                return [p], ""
            ips = [x.strip() for x in p.replace("，", ",").split(",") if x.strip()]
            bad = [x for x in ips if not re.match(r"^\d+\.\d+\.\d+\.\d+$", x)]
            if bad:
                return [], f"这些不像 IP：{', '.join(bad[:5])}"
            return ips, ""
        except ValueError as e:
            return [], f"参数写错了：{e}"
        except Exception as e:  # noqa: BLE001
            return [], f"{type(e).__name__}: {e}"

    def _scan_sync(self) -> list[str]:
        code, out = run_sync(["find_device.py", "--list", "--timeout", "0.3"])
        return [l.strip() for l in out.splitlines()
                if l.strip() and re.match(r"^\d+\.\d+\.\d+\.\d+$", l.strip())]

    def scan_devices(self) -> None:
        """扫描本机网段，把设备加进清单。"""
        self.prog_text.setText("正在扫描本机网段…")
        QApplication.processEvents()
        ips = self._scan_sync()
        self._set_devices(ips)
        if not ips:
            self.prog_text.setText("没扫到设备。确认设备和电脑在同一网段，"
                                   "或在上方改用「IP 范围」/「指定网段」")
        else:
            n0 = load_device_ip()
            if n0 and n0 not in ips:
                self.prog_text.setText(
                    f"扫到 {len(ips)} 台。注意：当前设备栏的 {n0} 不在其中")
            else:
                self.prog_text.setText(f"扫到 {len(ips)} 台，已全部勾选")

    # --- 运行 -------------------------------------------------------
    def on_run(self) -> None:
        if self.src.currentData() != "discover" or not self.list.count():
            # 非自动扫描模式，或自动扫描但清单空 —— 先按来源解析出设备
            ips, err = self._resolve_src()
            if err:
                self.prog_text.setText(err)
                self.append(f"<b style='color:#c62828'>{err}</b>")
                return
            if not ips:
                self.prog_text.setText("没解析出可测设备")
                return
            self._set_devices(ips)
            if len(ips) <= 20:
                self.append(f"按「{self.src.currentText()}」解析出 {len(ips)} 台："
                            f"{', '.join(ips)}")

        ips = self._checked_ips()
        if not ips:
            self.prog_text.setText("一台都没勾 —— 请先扫描并勾选设备")
            return

        self.out.clear()
        self.table.setRowCount(0)
        self.table.setMaximumHeight(0)
        self.banner.setVisible(False)
        self._recs, self._summary = [], {}
        self.prog.setRange(0, len(ips))
        self.prog.setValue(0)

        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.append(f"批量巡检 {len(ips)} 台，并发 {min(self.workers.value(), len(ips))}，"
                    f"单台超时 {self.timeout.value()}s，"
                    f"{'含实测采集' if self.do_collect.isChecked() else '只读不启停采集'}")

        self._thread = QThread(self)
        self._worker = BatchWorker(
            ips, self.workers.value(), self.timeout.value(),
            self.do_collect.isChecked(), self.model.currentData(), "")
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._thread.start()

    def build_args(self) -> list[str]:
        # 批量页自己管线程（run_batch 要并发 + 进度回调），不走基类的 QProcess 路径。
        # 这里返回空列表，避免基类的 on_run 被误用。
        return []

    def _stop(self) -> None:
        if self._thread and self._thread.isRunning():
            self.append("<b style='color:#c62828'>[已请求停止] 已在测的设备跑完就收工</b>")
            self._thread.quit()
            self._thread.wait(3000)
        self._restore()

    def _restore(self) -> None:
        self.btn_run.setEnabled(True)
        self.btn_stop.setEnabled(False)

    def _banner(self, text: str, bg: str, fg: str) -> None:
        self.banner.setText(text)
        self.banner.setStyleSheet(
            f"background:{bg};color:{fg};border-radius:8px;padding:12px 16px;"
            f"font-size:15px;font-weight:600"
        )
        self.banner.setVisible(True)

    def _on_progress(self, done: int, total: int, ip: str, verdict: str, secs: str) -> None:
        self.prog.setValue(done)
        color = {"PASS": C_OK, "WARN": C_WARN}.get(verdict, C_BAD)
        self.append(f"  <span style='color:{color}'>[{done}/{total}] {verdict:<4}</span> "
                    f"{ip}  {secs}s")
        self.prog_text.setText(f"进行中 {done}/{total}　最近：{ip} → {verdict}")

    def _on_done(self, recs: list) -> None:
        import batch_check
        # 不合格排最前 —— 一连 17 台时，先看到的就是要处理的
        recs = batch_check.order_recs(recs)
        self._recs = recs
        self._summary = batch_check.summarize_batch(recs)
        self._fill_table(recs)
        self.table.setMaximumHeight(250)
        self.prog.setValue(len(recs))

        s = self._summary
        self.prog_text.setText(
            f"完成 {s['total']} 台：通过 {s['PASS']} / 告警 {s['WARN']} / 未通过 {s['FAIL']}")

        skipped = sum(r.get("SKIP", 0) for r in recs)
        if not recs:
            self._banner("未取得设备检查结果，请查看运行日志。", BG_WARN, C_WARN)
        elif not s["FAIL"] and skipped:
            self._banner(f"! 检查完成，存在 {skipped} 个跳过项，请结合告警复核报告。", BG_WARN, C_WARN)
        elif s["FAIL"] == 0 and s["WARN"] == 0:
            self._banner(f"✔ 全部通过　{s['total']} 台检查通过，请结合报告确认检查范围",
                         BG_OK, C_OK)
        elif s["FAIL"] == 0:
            self._banner(f"! 存在待复核项　{s['total']} 台中 {s['PASS']} 台通过、"
                         f"{s['WARN']} 台有告警，请复核后判断", BG_WARN, C_WARN)
        else:
            self._banner(f"✘ {s['FAIL']} 台未通过　（共 {s['total']} 台）"
                         f"　—— 选择设备查看失败项，可导出明细",
                         BG_BAD, C_BAD)

        color = C_BAD if s["FAIL"] else C_OK
        self.append(f"\n<b style='color:{color}'>—— 批量巡检结束："
                    f"通过 {s['PASS']} / 告警 {s['WARN']} / 未通过 {s['FAIL']} ——</b>")
        for rec in recs:
            self.append(escape(
                f"本轮测试设备：IP {rec['ip']}；设备 SN：{rec.get('sn') or rec.get('serial') or '未获取'}；"
                f"软件版本：{rec.get('version') or '未获取'}"))
        if s["FAIL"]:
            self.append("下一步：点「导出 Excel」拿到失败明细，按 IP 对号入座。")
        else:
            self.append("下一步：点「导出 HTML 报告」存档，作为交付记录。")

        if self._thread:
            self._thread.quit()
            self._thread.wait(5000)
        self._restore()

    def _on_failed(self, msg: str) -> None:
        self.append(f"<b style='color:#c62828'>[批量巡检异常] {msg}</b>")
        if self._thread:
            self._thread.quit()
            self._thread.wait(3000)
        self._restore()

    def _fill_table(self, recs: list) -> None:
        self.table.setRowCount(len(recs))
        for r, rec in enumerate(recs):
            verdict = rec["verdict"]
            bg = {"PASS": BG_OK, "WARN": BG_WARN}.get(verdict, BG_BAD)
            fg = {"PASS": C_OK, "WARN": C_WARN}.get(verdict, C_BAD)
            cells = [
                rec["ip"],
                # 结论列带上符号，别只靠底色 —— 截图/黑白打印时底色会丢
                ST_LABEL_EN.get(verdict, verdict),
                rec.get("sn") or rec.get("serial") or "未获取",
                rec.get("version") or "未获取",
                str(rec.get("state") or "-")[:12],
                str(rec.get("cameras", "")),
                rec["PASS"], rec["FAIL"], rec["WARN"],
                f"{rec['secs']}s",
            ]
            for c, v in enumerate(cells):
                it = QTableWidgetItem(str(v))
                it.setBackground(QColor(bg))
                it.setForeground(QColor(fg if c in (0, 1) else "#1f2530"))
                if c in (0, 1, 6, 7, 8, 9):
                    it.setTextAlignment(Qt.AlignCenter)
                f = it.font()
                if c == 1:
                    f.setBold(True)
                    it.setFont(f)
                self.table.setItem(r, c, it)

    # --- 导出 -------------------------------------------------------
    def _open_out(self) -> None:
        import subprocess
        import os
        d = EXPORT_DIR
        d.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(d))  # noqa: S606
            else:
                subprocess.Popen(["xdg-open", str(d)])
        except Exception as e:  # noqa: BLE001
            self.append(f"打开目录失败：{e}")

    def _export(self, kind: str) -> None:
        if not self._recs:
            self.append("还没有结果可导出 —— 先点「开始」跑一轮")
            return
        import batch_check
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        s = self._summary
        recs = self._recs
        if self.chk_fail_only.isChecked():
            recs = [r for r in recs if r["verdict"] != "PASS"]

        try:
            if kind == "html":
                p = batch_check.export_html(
                    recs, str(EXPORT_DIR / f"batch_{ts}.html"), s)
            elif kind == "csv":
                p = batch_check.export_csv(recs, str(EXPORT_DIR / f"batch_{ts}.csv"))
            else:
                p = batch_check.export_xlsx(
                    recs, str(EXPORT_DIR / f"batch_{ts}.xlsx"), s)
                if not p:
                    self.append("导出 Excel 失败：这个 Python 环境没装 openpyxl。"
                                "去「安装依赖」页装一下，或改用 CSV。")
                    return
        except Exception as e:  # noqa: BLE001
            self.append(f"导出失败：{type(e).__name__}: {e}")
            return
        self.append(f"报告已导出 -> <b>{p}</b>")
        QMessageBox.information(self, "导出完成",
                                f"已导出 {len(recs)} 台明细：\n\n{p}\n\n"
                                f"目录：{EXPORT_DIR}")


class FindPanel(Panel):
    title = "设备发现"
    desc = "不知道设备 IP 时用这个。扫描本机所在网段，只有能拉通 API 的才算设备。"

    def build_controls(self) -> None:
        g = self.ctrl_layout
        g.addWidget(QLabel("额外网段"), 0, 0)
        self.extra = QLineEdit()
        self.extra.setPlaceholderText("如 192.168.199（留空只扫本机网段）")
        g.addWidget(self.extra, 0, 1, 1, 2)
        self.save = QCheckBox("找到后记入设备栏（下次自动填）")
        self.save.setChecked(True)
        g.addWidget(self.save, 0, 3)
        g.setColumnStretch(1, 1)

    def build_args(self) -> list[str]:
        args = ["find_device.py", "--timeout", "0.3"]
        e = self.extra.text().strip()
        if e:
            args += ["--extra", e]
        args.append("--ssh")
        return args

    def colorize(self, line: str) -> str:
        if "18000" in line or "设备" in line:
            return f"<span style='color:#7ee787'>{line}</span>"
        return line

    def on_finished(self, code: int) -> None:
        super().on_finished(code)
        if self.save.isChecked():
            WINDOW.scan_and_fill()


class WatchPanel(Panel):
    title = "IMU 监控"
    desc = "查看录制队列水位和数据流频率，辅助排查采集异常。"

    def build_controls(self) -> None:
        g = self.ctrl_layout
        g.addWidget(QLabel("时长（秒）"), 0, 0)
        self.secs = QDoubleSpinBox()
        self.secs.setRange(0, 3600)
        self.secs.setValue(60)
        self.secs.setDecimals(0)
        self.secs.setSpecialValueText("持续监测")
        g.addWidget(self.secs, 0, 1)

        g.addWidget(QLabel("采样间隔（秒）"), 0, 2)
        self.interval = QDoubleSpinBox()
        self.interval.setRange(0.5, 10)
        self.interval.setValue(1.0)
        self.interval.setSingleStep(0.5)
        g.addWidget(self.interval, 0, 3)
        g.setColumnStretch(1, 1)

    def build_args(self) -> list[str]:
        args = ["imu_watch.py", "--interval", str(self.interval.value()),
                "--seconds", str(self.secs.value())]
        h = WINDOW.device_ip()
        if h:
            args += ["--host", h]
        return args


class CollectPanel(Panel):
    title = "采集与上传"
    desc = ("选任务 → 采集 → 验盘 → 上传云端 → 校验，一条命令跑完。"
            "对应设备 /remote 页面上人工点的那套动作。"
            "⚠ 上传默认会删设备上的本地 mcap（避免同目录反复重传），要留底先在设备侧拷走。")

    def build_controls(self) -> None:
        g = self.ctrl_layout

        g.addWidget(QLabel("云账号"), 0, 0)
        self.acct = QLineEdit()
        self.acct.setPlaceholderText("采集员手机号，留空=只采集不上传")
        g.addWidget(self.acct, 0, 1, 1, 3)

        g.addWidget(QLabel("采集秒数"), 1, 0)
        self.secs = QSpinBox()
        self.secs.setRange(1, 3600)
        self.secs.setValue(5)
        self.secs.setSuffix(" 秒")
        g.addWidget(self.secs, 1, 1)

        g.addWidget(QLabel("方式"), 1, 2)
        self.mode = QComboBox()
        self.mode.addItem("完整：采集 + 上传", "full")
        self.mode.addItem("只读检查（不采集不传）", "dry")
        self.mode.addItem("只采集，不上传", "collect")
        g.addWidget(self.mode, 1, 3)

        self.chk_keep = QCheckBox("上传后保留设备上的本地 mcap")
        self.chk_keep.setToolTip(
            "默认不保留。勾选后文件将继续占用设备存储空间。\n"
            "后续上传可能包含同目录的历史文件，请按需备份。"
        )
        g.addWidget(self.chk_keep, 2, 0, 1, 2)

        # 原来这里写的是「密码在启动后于命令行输入」—— 但 GUI 用 QProcess 起
        # 子进程，根本没有可供输入的终端，脚本里的 getpass 会永久阻塞，
        # 现场表现就是「点开始后卡住不动」。改成 GUI 里直接填，
        # 经环境变量注入子进程（不进命令行、不进 shell 历史）。
        g.addWidget(QLabel("云账号密码"), 2, 2)
        self.pwd = QLineEdit()
        self.pwd.setEchoMode(QLineEdit.Password)
        self.pwd.setPlaceholderText("采集 + 上传必填；只采集可留空")
        self.pwd.setToolTip(
            "只在内存里经环境变量传给子进程，不写进命令行、不留 shell 历史。\n"
            "选「完整：采集 + 上传」时必须填，否则点开始会被拦下。")
        g.addWidget(self.pwd, 2, 3)

        # 现场反馈：选了「完整：采集 + 上传」但没填云账号，命令却变成 --skip-upload，
        # 界面上没有任何交代（静默降级）。这里把「本次实际会怎么跑」显式写出来，
        # 并与 build_args 共用 _effective()，不搞两套判定。
        self.mode_hint = QLabel()
        self.mode_hint.setWordWrap(True)
        self.mode_hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        g.addWidget(self.mode_hint, 3, 0, 1, 4)
        self.acct.textChanged.connect(self._sync_mode_hint)
        self.pwd.textChanged.connect(self._sync_mode_hint)
        self.mode.currentIndexChanged.connect(self._sync_mode_hint)
        self._sync_mode_hint()

        g.setColumnStretch(1, 1)

    def _effective(self) -> tuple[str, str]:
        """算出「本次实际会怎么跑」——用户选的方式可能因缺云账号被降级。

        返回 (实际方式, 一句人话说明)。界面提示与 build_args 共用这一套判定，
        避免「提示说上传、命令却 --skip-upload」这种两处逻辑漂移。

        为什么账号为空要降级而不是直接报错：上传必须带账号，没账号只能采。
        但降级必须让用户看得见——静默降级会让人以为传了、其实没传，
        白采一轮数据。
        """
        acct = self.acct.text().strip()
        mode = self.mode.currentData()
        if mode == "dry":
            return "dry", "只读检查：不采集、不上传"
        if mode == "collect":
            return "collect", "只采集，不上传"
        # mode == "full"
        if not acct:
            return "collect", ("选了「采集 + 上传」但云账号为空 —— "
                               "会自动降级成「只采集，不上传」")
        if not self.pwd.text():
            return "full", (f"采集并上传到云账号 {acct} —— "
                            "但密码为空，点开始会被拦下")
        return "full", f"采集并上传到云账号 {acct}"

    def _missing_pwd(self) -> bool:
        """选了上传、账号也填了，但密码还空着 —— 开跑前要拦下。"""
        return self._effective()[0] == "full" and not self.pwd.text()

    def build_env(self) -> dict:
        """把密码经环境变量交给子进程。

        脚本侧读 EGO_CLOUD_PASSWORD（见 collect_and_upload.ENV_PASSWORD）。
        不走 --password 是因为命令行参数会出现在进程列表里。
        """
        pwd = self.pwd.text()
        return {"EGO_CLOUD_PASSWORD": pwd} if pwd else {}

    def _sync_mode_hint(self) -> None:
        eff, why = self._effective()
        if self._missing_pwd():
            # 方向是上传、只差密码 —— 用告警色，别让人以为已经齐活了
            self.mode_hint.setStyleSheet(f"color:{C_WARN};font-size:12px")
            self.mode_hint.setText(f"! 本次实际执行：{why}")
            return
        color = {"full": C_OK, "collect": C_WARN, "dry": "#5b6472"}[eff]
        icon = {"full": "✔ ", "collect": "! ", "dry": "- "}[eff]
        self.mode_hint.setStyleSheet(f"color:{color};font-size:12px")
        self.mode_hint.setText(f"{icon}本次实际执行：{why}")

    def build_args(self) -> list[str]:
        args = ["collect_and_upload.py", "--seconds", str(self.secs.value())]
        h = WINDOW.device_ip()
        if h:
            args += ["--host", h]
        acct = self.acct.text().strip()
        eff, _ = self._effective()
        if eff == "dry":
            args += ["--dry-run"]
            # dry-run 也需要账号才能查任务/目录
            if acct:
                args += ["--account", acct]
        elif eff == "collect":
            args += ["--skip-upload"]
        else:
            args += ["--account", acct]
        if self.chk_keep.isChecked():
            args += ["--keep-local"]
        return args

    def on_run(self) -> None:
        """采集会真写数据、上传会真连云端，开跑前确认一次。"""
        args = self.build_args()
        if not args:
            return
        if "--dry-run" in args:
            super().on_run()
            return
        # 缺密码时在 GUI 里就说清楚。以前是让脚本去 getpass —— GUI 子进程没有
        # 终端，会直接卡死不动，现场就是这么踩的。
        if self._missing_pwd():
            QMessageBox.warning(
                self, "还差一步：云账号密码",
                "「完整：采集 + 上传」需要云账号密码。\n\n"
                "请在参数区「云账号密码」框里填好后重新点开始。\n"
                "（密码只在内存里经环境变量传给子进程，不进命令行、不留 shell 历史）",
            )
            return
        eff, _ = self._effective()
        need_acct = eff == "full"
        acct = self.acct.text().strip()
        what = (f"采集并上传到云端（账号 {acct}）" if need_acct
                else f"采集 {self.secs.value()} 秒（不上传）")
        # 选了「采集 + 上传」却因账号空被降级：单独给一行醒目警告。
        # 这种情况用户最可能没意识到，等事后才发现数据没进云端就晚了。
        warn = ""
        if not need_acct and self.mode.currentData() == "full":
            warn = ("\n⚠ 注意：你选的是「采集 + 上传」，但云账号没填，\n"
                    "   本次会降级成「只采集，不上传」——数据不会进云端。\n"
                    "   要上传请先填云账号再开始。\n")
        yes = QMessageBox.question(
            self, "确认开始采传",
            f"将对设备执行：{what}\n"
            + warn
            + "\n· 采集期间请勿拔相机、勿断电\n"
            + ("· 上传完成后设备上的本地 mcap 会被删除\n" if need_acct and not self.chk_keep.isChecked() else "")
            + ("· 密码将在命令行里输入，不会写进代码\n" if need_acct else ""),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if yes != QMessageBox.Yes:
            return
        self.btn_run.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.out.clear()
        if not self.runner.start(args, self.build_env()):
            self.on_finished(-1)

    @staticmethod
    def colorize(line: str) -> str:
        """把 [OK] / [!] / [X] 上色，扫一眼就知道哪步出了问题。"""
        t = line.rstrip()
        if t.startswith("[OK]"):
            return f"<span style='color:{C_OK}'>{escape(t)}</span>"
        if t.startswith("[!]"):
            return f"<span style='color:{C_WARN}'>{escape(t)}</span>"
        if t.startswith("[X]"):
            return f"<span style='color:{C_BAD}'>{escape(t)}</span>"
        if t.startswith("===") or t.strip() == "":
            return f"<b style='color:#5b6472'>{escape(t)}</b>"
        if re.match(r"^\s+\d+\.", t):        # 步骤序号行
            return f"<b style='color:#1a5fd0'>{escape(t)}</b>"
        return escape(t)


class SerialPanel(Panel):
    title = "串口诊断"
    desc = ("直接读头环 IMU 串口，统计真实字节率与帧率。用来判断设备实际输出频率是不是"
            "偏离配置值，辅助分析采集异常。")

    def build_controls(self) -> None:
        g = self.ctrl_layout
        g.addWidget(QLabel("串口"), 0, 0)
        self.dev = QLineEdit("/dev/ttyACM0")
        g.addWidget(self.dev, 0, 1)

        g.addWidget(QLabel("采样秒数"), 0, 2)
        self.secs = QDoubleSpinBox()
        self.secs.setRange(1, 120)
        self.secs.setValue(3)
        g.addWidget(self.secs, 0, 3)
        g.setColumnStretch(1, 1)

    def build_args(self) -> list[str]:
        args = ["imu_serial_probe.py", "--device", self.dev.text().strip() or "/dev/ttyACM0",
                "--seconds", str(self.secs.value())]
        h = WINDOW.device_ip()
        if h:
            args += ["--host", h]
        return args


class BatteryPanel(Panel):
    title = "电池监测"
    desc = ("连续采样电池电压/电流/电量，提供充电状态的排查线索"
            "（电量计未校准 / 充不进去 / 净放电）。")

    def build_controls(self) -> None:
        g = self.ctrl_layout
        g.addWidget(QLabel("时长（分钟）"), 0, 0)
        self.mins = QDoubleSpinBox()
        self.mins.setRange(0, 1440)
        self.mins.setValue(60)
        self.mins.setSpecialValueText("持续监测")
        g.addWidget(self.mins, 0, 1)

        g.addWidget(QLabel("采样间隔（秒）"), 0, 2)
        self.interval = QDoubleSpinBox()
        self.interval.setRange(6, 600)
        self.interval.setValue(30)
        g.addWidget(self.interval, 0, 3)

        self.csv = QCheckBox("同时存 CSV 到 out/")
        self.csv.setChecked(True)
        g.addWidget(self.csv, 1, 0, 1, 2)
        g.setColumnStretch(1, 1)

    def build_args(self) -> list[str]:
        args = ["battery_watch.py", "--interval", str(self.interval.value()),
                "--minutes", str(self.mins.value())]
        h = WINDOW.device_ip()
        if h:
            args += ["--host", h]
        if self.csv.isChecked():
            EXPORT_DIR.mkdir(exist_ok=True)
            args += ["--csv", str(EXPORT_DIR / "battery.csv")]
        return args


class SrcPanel(Panel):
    title = "源码查看"
    desc = ("不装 docker、不要 sudo，直接读设备上正在跑的容器源码。"
            "升级前后对比关键代码，可当验收依据。")

    def build_controls(self) -> None:
        g = self.ctrl_layout
        g.addWidget(QLabel("动作"), 0, 0)
        self.action = QComboBox()
        for k, v in [("版本与路径信息", "info"), ("列目录", "ls"),
                     ("全仓搜索关键字", "grep"), ("读文件片段", "cat"),
                     ("按名字找文件", "find")]:
            self.action.addItem(k, v)
        self.action.currentIndexChanged.connect(self._sync)
        g.addWidget(self.action, 0, 1)

        self.lbl_target = QLabel("关键字")
        g.addWidget(self.lbl_target, 0, 2)
        self.target = QLineEdit()
        self.target.setPlaceholderText("如 _queue_overflow_active")
        g.addWidget(self.target, 0, 3)

        self.lbl_lines = QLabel("行范围")
        self.lines = QLineEdit()
        self.lines.setPlaceholderText("如 280,300")
        g.addWidget(self.lbl_lines, 1, 2)
        g.addWidget(self.lines, 1, 3)

        self.lines.setVisible(False)
        self.lbl_lines.setVisible(False)
        g.setColumnStretch(1, 1)
        g.setColumnStretch(3, 1)

    def _sync(self) -> None:
        v = self.action.currentData()
        self.lbl_target.setText({"cat": "文件路径", "find": "文件名匹配"}.get(v, "关键字"))
        show_lines = v == "cat"
        self.lines.setVisible(show_lines)
        self.lbl_lines.setVisible(show_lines)

    def build_args(self) -> list[str]:
        v = self.action.currentData()
        args = ["container_src.py", v]
        t = self.target.text().strip()
        if t:
            args.append(t)
        if v == "cat" and self.lines.text().strip():
            args += ["--lines", self.lines.text().strip()]
        h = WINDOW.device_ip()
        if h:
            args += ["--host", h]
        return args


class LogPanel(Panel):
    title = "运行日志"
    desc = "探测设备上日志都放在哪（systemd / 应用目录 / 容器 stdout），并列出最近内容。"

    def build_controls(self) -> None:
        hint = QLabel("点击“开始”读取近期日志。需要设备 SSH 访问权限。")
        hint.setStyleSheet("color:#8b93a1;font-size:12px")
        self.ctrl_layout.addWidget(hint, 0, 0)

    def build_args(self) -> list[str]:
        args = ["_probe_logs.py"]
        h = WINDOW.device_ip()
        if h:
            args.append(h)
        return args


class CmdPanel(Panel):
    """命令台：直接敲命令跑。不想为一次性排查再写一个脚本时用这里。

    三种模式：
      api  —— 调设备 HTTP 接口（GET/POST/PUT/DELETE），{path} 会被替换成当前设备 IP
      ssh  —— 在设备上执行 shell 命令
      py   —— 用本机 python 跑（可以跟 .py 脚本名 + 参数）
    历史记录存在 QSettings 里，翻 up/down 能翻到上次敲的。
    """
    title = "命令调试"
    desc = ("临时敲命令排查用，不用为一次性动作再写脚本。"
            "api 模式里的 {ip} 会自动替换成上面填的设备 IP；"
            "历史命令按 ↑↓ 翻，Tab 补全脚本名。")

    SCRIPTS = ["ego_api_test.py", "batch_check.py", "collect_and_upload.py",
               "devip.py", "_probe_src.py", "_probe_logs.py", "_probe_serial.py"]

    def build_controls(self) -> None:
        g = self.ctrl_layout

        g.addWidget(QLabel("模式"), 0, 0)
        self.mode = QComboBox()
        for k, v in [("设备 API", "api"), ("设备 SSH", "ssh"), ("本机 Python", "py")]:
            self.mode.addItem(k, v)
        self.mode.currentIndexChanged.connect(self._sync_hint)
        g.addWidget(self.mode, 0, 1)

        self.lbl_cmd = QLabel("命令")
        g.addWidget(self.lbl_cmd, 0, 2)
        self.cmd = QLineEdit()
        self.cmd.setPlaceholderText("如 /api/v2/session")
        self.cmd.returnPressed.connect(self.on_run)      # 回车直接跑
        self.cmd.installEventFilter(self)
        g.addWidget(self.cmd, 0, 3)

        self.lbl_body = QLabel("Body")
        g.addWidget(self.lbl_body, 1, 0)
        self.body = QLineEdit()
        self.body.setPlaceholderText('JSON，如 {"command_id":"cli-1","reason":"operator_request"}'
                                     '（GET/DELETE 一般留空）')
        g.addWidget(self.body, 1, 2, 1, 2)

        self.hint = QLabel()
        self.hint.setStyleSheet("color:#8b93a1;font-size:12px")
        self.hint.setWordWrap(True)
        g.addWidget(self.hint, 2, 0, 1, 4)

        self._hist: list[str] = []
        self._hist_i = 0
        self._sync_hint()

    def build_middle(self, root) -> None:
        # ⚠️ 基类的控件创建顺序：build_controls → btn_row(含 btn_run) → build_middle → out。
        # 所以这里只能碰 btn_*，碰 self.out 会 AttributeError。占位文字放到 on_run 里设。
        self.btn_run.setText("执行")
        self.btn_run.setMinimumWidth(96)

    # --- 输入历史 / Tab 补全 -----------------------------------------
    def eventFilter(self, obj, ev):
        if obj is self.cmd and ev.type() == QEvent.KeyPress:
            if ev.key() in (Qt.Key_Up, Qt.Key_Down):
                self._walk_history(-1 if ev.key() == Qt.Key_Up else 1)
                return True
            if ev.key() == Qt.Key_Tab:
                self._complete()
                return True
        return super().eventFilter(obj, ev)

    def _walk_history(self, step: int) -> None:
        if not self._hist:
            return
        self._hist_i = max(0, min(len(self._hist), self._hist_i + step))
        self.cmd.setText("" if self._hist_i >= len(self._hist) else self._hist[self._hist_i])

    def _complete(self) -> None:
        t = self.cmd.text().strip()
        if not t or " " in t:
            return
        for s in self.SCRIPTS:
            if s.startswith(t):
                self.cmd.setText(s)
                return

    # --- 提示 ---------------------------------------------------------
    def _sync_hint(self) -> None:
        m = self.mode.currentData()
        h = WINDOW.device_ip() if WINDOW else ""
        if m == "api":
            self.lbl_cmd.setText("路径")
            self.cmd.setPlaceholderText("如 /api/v2/session")
            self.hint.setText(f"设备 {h or '未填'} · 实际请求 http://{h or '<IP>'}:18000"
                              f"{self.cmd.text() or '/…'}    方法可用 GET/POST/PUT/DELETE 前缀覆盖，"
                              f"如 POST /api/v2/session/stop")
            self.lbl_body.setVisible(True)
            self.body.setVisible(True)
        elif m == "ssh":
            self.lbl_cmd.setText("Shell")
            self.cmd.setPlaceholderText("如 df -h /media/ls/TSD302")
            self.hint.setText(f"设备 {h or '未填'} · 用 ls/ls 登录，执行完自动打印输出")
            self.lbl_body.setVisible(False)
            self.body.setVisible(False)
        else:
            self.lbl_cmd.setText("脚本")
            self.cmd.setPlaceholderText("如 ego_api_test.py --host " + (h or "192.168.x.x") + " --model 235")
            self.hint.setText("回车运行。Tab 补全脚本名，↑↓ 翻历史。本机解释器 "
                              + Path(PYEXE).name)
            self.lbl_body.setVisible(False)
            self.body.setVisible(False)

    def build_args(self) -> list[str]:
        return ["_cli.py", self.mode.currentData(), self.cmd.text().strip(),
                self.body.text().strip()]

    def on_run(self) -> None:
        t = self.cmd.text().strip()
        if not t:
            QMessageBox.information(self, "命令为空", "先在上面填一条命令。")
            return
        if t not in self._hist:
            self._hist.append(t)
        self._hist_i = len(self._hist)
        # 写操作二次确认：api 非 GET / ssh 任意命令都可能有副作用
        m = self.mode.currentData()
        risky = (m == "ssh") or (m == "api" and not t.upper().startswith(("GET", "HEAD")))
        if risky:
            yes = QMessageBox.question(
                self, "确认执行写操作",
                f"模式：{self.mode.currentText()}\n命令：{t}\n\n"
                "这会真实改变设备状态（启停采集 / 改配置 / 删文件…）。\n"
                "确认执行？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if yes != QMessageBox.Yes:
                return
        self._sync_hint()
        super().on_run()

    @staticmethod
    def colorize(line: str) -> str:
        t = line.rstrip()
        if t.startswith("[OK]"):
            return f"<span style='color:{C_OK}'>{escape(t)}</span>"
        if t.startswith("[!]"):
            return f"<span style='color:{C_WARN}'>{escape(t)}</span>"
        if t.startswith("[X]"):
            return f"<span style='color:{C_BAD}'>{escape(t)}</span>"
        if t.startswith("===") or t.strip() == "":
            return f"<b style='color:#5b6472'>{escape(t)}</b>"
        return escape(t)


class ExportPanel(QWidget):
    title = "报告与文件"

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)
        h = QLabel("报告与文件")
        h.setStyleSheet("font-size:17px;font-weight:600;color:#14181f")
        root.addWidget(h)
        d = QLabel("查看已生成的检查报告和采样文件，打开文件夹以预览或导出。")
        d.setStyleSheet("color:#5b6472;font-size:12px")
        root.addWidget(d)

        row = QHBoxLayout()
        b1 = QPushButton("打开报告文件夹")
        b2 = QPushButton("打开项目文件夹")
        for b in (b1, b2):
            b.setFixedHeight(34)
            b.setStyleSheet(
                "QPushButton{background:#1f6feb;color:#fff;border:none;border-radius:6px;"
                "font-size:14px;font-weight:600;padding:0 18px}"
                "QPushButton:hover{background:#1a63d4}"
            )
        b1.clicked.connect(lambda: open_path(EXPORT_DIR))
        b2.clicked.connect(lambda: open_path(BASE))
        row.addWidget(b1)
        row.addWidget(b2)
        row.addStretch(1)
        root.addLayout(row)

        self.listbox = QPlainTextEdit()
        self.listbox.setReadOnly(True)
        self.listbox.setFont(QFont(MONO, 9))
        self.listbox.setStyleSheet(
            "QPlainTextEdit{background:#0f1419;color:#d7dde5;border:1px solid #263041;"
            "border-radius:8px;padding:10px}"
        )
        root.addWidget(self.listbox, 1)
        self.refresh()

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        self.refresh()

    def refresh(self) -> None:
        EXPORT_DIR.mkdir(exist_ok=True)
        files = sorted(EXPORT_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            self.listbox.setPlainText("（out 目录还是空的，跑一次体检或电池采样就会生成）")
            return
        lines = [f"{'时间':<18} {'大小':>10}  文件" for _ in [0]]
        lines.append("-" * 66)
        for f in files[:200]:
            import datetime
            ts = datetime.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            kb = f.stat().st_size / 1024
            lines.append(f"{ts:<18} {kb:>9.1f}K  {f.name}")
        self.listbox.setPlainText("\n".join(lines))


def open_path(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(p))  # noqa: S606  (Windows)
    except Exception:  # noqa: BLE001
        QMessageBox.information(None, "路径", str(p))


# ================================================================== 主窗口

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ego-Std 测试工作台")
        self.resize(1180, 760)
        self.setMinimumSize(1040, 700)
        self.setStyleSheet("""
            QWidget { font-family: 'Microsoft YaHei UI'; font-size: 12px; }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
                min-height: 28px; border: 1px solid #d9dee6; border-radius: 5px;
                padding: 2px 8px; background: white; }
            QLineEdit:focus, QComboBox:focus { border-color: #1f6feb; }
            QPushButton { min-height: 28px; padding: 2px 12px; }
            QTableWidget { border: 1px solid #e3e6ea; gridline-color: #eef1f5; }
            QHeaderView::section { background: #f6f7f9; padding: 7px; border: none; }
            QCheckBox { spacing: 7px; padding: 4px; }
        """)

        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_header())

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.nav = QListWidget()
        self.nav.setFixedWidth(178)
        self.nav.setStyleSheet(
            "QListWidget{background:#f6f7f9;border:none;border-right:1px solid #e3e6ea;"
            "outline:none;padding:8px 0}"
            "QListWidget::item{height:40px;padding-left:16px;color:#3c4553;font-size:14px}"
            "QListWidget::item:selected{background:#e4eefc;color:#1a5fd0;"
            "border-left:3px solid #1f6feb;font-weight:600}"
            "QListWidget::item:hover{background:#eef1f5}"
        )
        body.addWidget(self.nav)

        self.stack = QStackedWidget()
        self.stack.setStyleSheet("background:#ffffff")
        body.addWidget(self.stack, 1)
        outer.addLayout(body, 1)

        self.app_patrol = AppPatrolPanel()
        self.orangepi = OrangePiPanel()
        self.panels = [self.orangepi, CollectPanel(), BatchPanel(), WatchPanel(),
                       BatteryPanel(), LogPanel(), ExportPanel(), self.app_patrol, SerialPanel(), SrcPanel(), CmdPanel()]
        self._advanced_start = self.panels.index(self.app_patrol) + 1
        for p in self.panels:
            title = getattr(p, "title", "")
            it = QListWidgetItem(title)
            self.nav.addItem(it)
            self.stack.addWidget(p)
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav.currentRowChanged.connect(self._on_panel_changed)
        self.advanced = QCheckBox("显示开发工具")
        self.advanced.setToolTip("显示串口诊断、源码查看和命令调试")
        self.advanced.toggled.connect(self._toggle_advanced)
        outer.addWidget(self.advanced)
        self._toggle_advanced(False)
        self.nav.setCurrentRow(0)
        self.statusBar().showMessage("就绪 · 选择功能并确认参数后开始")

    def _toggle_advanced(self, visible: bool) -> None:
        if not visible and self.nav.currentRow() >= self._advanced_start:
            self.nav.setCurrentRow(0)
        for row in range(self._advanced_start, len(self.panels)):
            self.nav.item(row).setHidden(not visible)

    def closeEvent(self, event):
        if self.orangepi.busy:
            QMessageBox.information(self, "香橙派巡检正在运行", "请先停止香橙派巡检，等待连接结束和报告保存后再关闭。")
            event.ignore()
            return
        if self.app_patrol.busy:
            QMessageBox.information(self, "APP 巡检正在运行", "若正在安装 APK，请等待安装结束；若正在巡检，请先停止并等待结果保存后再关闭。")
            event.ignore()
            return
        super().closeEvent(event)

    def _on_panel_changed(self, row: int) -> None:
        """切面板时让命令台刷新提示 —— 设备 IP 可能刚被改过。"""
        if 0 <= row < len(self.panels) and isinstance(self.panels[row], CmdPanel):
            self.panels[row]._sync_hint()

    def _build_header(self) -> QWidget:
        w = QFrame()
        w.setFixedHeight(66)
        w.setStyleSheet("QFrame{background:#ffffff;border-bottom:1px solid #e3e6ea}")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(20, 0, 20, 0)
        lay.setSpacing(12)

        name = QLabel("Ego-Std 测试工作台")
        name.setStyleSheet("font-size:16px;font-weight:600;color:#14181f")
        lay.addWidget(name)
        lay.addSpacing(16)

        lay.addWidget(QLabel("设备"))
        self.ip = QLineEdit(load_device_ip())
        self.ip.setPlaceholderText("设备 IP，留空则自动查找")
        self.ip.setFixedWidth(170)
        self.ip.setFixedHeight(32)
        self.ip.setStyleSheet(
            "QLineEdit{border:1px solid #d9dee6;border-radius:6px;padding:0 10px;"
            "font-size:13px;background:#fff}"
            "QLineEdit:focus{border-color:#1f6feb}"
        )
        self.ip.editingFinished.connect(self.refresh_device_status)
        lay.addWidget(self.ip)

        btn_find = QPushButton("查找设备")
        btn_find.setFixedHeight(32)
        btn_find.setStyleSheet(
            "QPushButton{background:#fff;color:#1a5fd0;border:1px solid #b9d2f7;"
            "border-radius:6px;font-size:13px;padding:0 14px}"
            "QPushButton:hover{background:#eef5ff}"
        )
        btn_find.clicked.connect(self.auto_find)
        lay.addWidget(btn_find)

        self.dot = QLabel("●")
        self.dot.setStyleSheet(f"color:{C_SKIP};font-size:15px")
        lay.addWidget(self.dot)
        self.host_state = QLabel("未连接")
        self.host_state.setStyleSheet("color:#6b7280;font-size:12px")
        lay.addWidget(self.host_state)

        lay.addStretch(1)
        return w

    # --- 设备状态 ---------------------------------------------------
    def device_ip(self) -> str:
        return self.ip.text().strip()

    def refresh_device_status(self) -> None:
        ip = self.device_ip()
        if not ip:
            self.dot.setStyleSheet(f"color:{C_SKIP};font-size:15px")
            self.host_state.setText("未设置设备")
            return
        ok = probe_host(ip)
        self.dot.setStyleSheet(f"color:{C_OK if ok else C_BAD};font-size:15px")
        self.host_state.setText("在线" if ok else "无法连接")
        self.host_state.setStyleSheet(
            f"color:{C_OK if ok else C_BAD};font-size:12px;font-weight:600"
        )
        save_device_ip(ip)

    def auto_find(self) -> None:
        self.statusBar().showMessage("正在扫描网段…")
        QApplication.processEvents()
        code, out = run_sync(["find_device.py", "--quiet", "--timeout", "0.3"])
        ips = [l.strip() for l in out.splitlines() if l.strip() and re.match(r"^\d+\.\d+\.\d+\.\d+$", l.strip())]
        if ips:
            self.ip.setText(ips[0])
            save_device_ip(ips[0])
            self.refresh_device_status()
            self.statusBar().showMessage(f"找到 {len(ips)} 台：{', '.join(ips)}")
        else:
            self.refresh_device_status()
            QMessageBox.information(
                self, "未发现设备",
                "当前网段没扫到 ego 设备。\n\n"
                "检查：\n"
                "· 设备和电脑是否在同一个 WiFi / 网段\n"
                "· 设备是否已开机\n\n"
                "也可以手动输入设备 IP 后按回车重新检测。"
            )

    def scan_and_fill(self) -> None:
        code, out = run_sync(["find_device.py", "--quiet", "--timeout", "0.3"])
        ips = [l.strip() for l in out.splitlines()
               if l.strip() and re.match(r"^\d+\.\d+\.\d+\.\d+$", l.strip())]
        if ips:
            self.ip.setText(ips[0])
            save_device_ip(ips[0])
            self.refresh_device_status()


def run_sync(args: list[str], timeout: int = 60000):
    """同步跑一个脚本，返回 (退出码, 合并输出)。仅用于短任务。"""
    from PySide6.QtCore import QProcess as _QP
    p = _QP()
    env = QProcessEnvironment.systemEnvironment()
    env.insert("PYTHONIOENCODING", "utf-8")
    env.insert("PYTHONUTF8", "1")
    p.setProcessEnvironment(env)
    p.setWorkingDirectory(str(BASE))
    p.setProcessChannelMode(_QP.MergedChannels)
    p.start(PYEXE, args)
    p.waitForFinished(timeout)
    out = bytes(p.readAllStandardOutput()).decode("utf-8", "replace")
    return p.exitCode(), out


# ------------------------------------------------------------------ 截图模式

def screenshot(path: str) -> None:
    """逐个渲染各功能页并保存 PNG（用于文档/预览，也能在无人工干预下验证每个页面能正常绘制）。"""
    global WINDOW
    app = QApplication.instance() or QApplication(sys.argv)
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        from PySide6.QtGui import QFontDatabase
        font_file = Path("C:/Windows/Fonts/msyh.ttc")
        if font_file.is_file():
            QFontDatabase.addApplicationFont(str(font_file))
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 9))
    w = MainWindow()
    WINDOW = w
    w.resize(1180, 760)
    w.show()
    if "--app-patrol" in sys.argv:
        w.nav.setCurrentRow(w.panels.index(w.app_patrol))
    if "--orangepi" in sys.argv:
        w.nav.setCurrentRow(w.panels.index(w.orangepi))
    app.processEvents()

    p = Path(path)
    stem, suffix = p.stem, p.suffix or ".png"
    p.parent.mkdir(parents=True, exist_ok=True)

    saved = []
    for i in range(w.stack.count()):
        w.nav.setCurrentRow(i)
        app.processEvents()
        pm = QPixmap(w.size())
        w.render(pm)
        out = p.parent / f"{stem}_{i + 1}{suffix}"
        pm.save(str(out))
        saved.append(out)
    print(f"已保存 {len(saved)} 张截图：")
    for s in saved:
        print("  ", s)
    w.close()


WINDOW: MainWindow | None = None


def main() -> None:
    global WINDOW
    if "--screenshot" in sys.argv:
        i = sys.argv.index("--screenshot")
        path = sys.argv[i + 1] if len(sys.argv) > i + 1 else "preview.png"
        screenshot(path)
        return

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 9))
    w = MainWindow()
    WINDOW = w
    w.show()
    if "--app-patrol" in sys.argv:
        w.nav.setCurrentRow(w.panels.index(w.app_patrol))
    if "--orangepi" in sys.argv:
        w.nav.setCurrentRow(w.panels.index(w.orangepi))
    if w.device_ip():
        QTimer.singleShot(300, w.refresh_device_status)
    if "--app-patrol" in sys.argv:
        QTimer.singleShot(0, w.app_patrol.refresh_devices)
    def code_signature():
        files = list(BASE.glob('*.py')) if 'BASE' in globals() else list(Path(__file__).parent.glob('*.py'))
        files += list((Path(__file__).parent / 'app-test-framework').glob('framework/*.py'))
        files += list((Path(__file__).parent / 'app-test-framework').glob('tests/*.py'))
        return tuple(sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files if p.is_file()))

    loaded_signature = code_signature()
    update_timer = QTimer(w)
    stable_signature = loaded_signature
    def reload_when_idle():
        nonlocal stable_signature
        try:
            current = code_signature()
        except OSError:
            return
        if current == loaded_signature:
            return
        if current != stable_signature:
            stable_signature = current
            return
        running = (w.app_patrol.busy or w.orangepi.busy
                   or any(p.state() != QProcess.NotRunning for p in w.findChildren(QProcess))
                   or any(t.isRunning() for t in w.findChildren(QThread)))
        if running:
            w.statusBar().showMessage('代码已更新，等待当前操作结束后自动重启加载')
            return
        update_timer.stop()
        app.exit(75)
    update_timer.timeout.connect(reload_when_idle)
    update_timer.start(3000)
    result = app.exec()
    if result == 75:
        import subprocess
        selected = '--app-patrol' if w.stack.currentWidget() is w.app_patrol else '--orangepi' if w.stack.currentWidget() is w.orangepi else ''
        args = [sys.executable, str(Path(__file__).resolve())]
        if selected:
            args.append(selected)
        subprocess.Popen(args, cwd=str(Path(__file__).parent))
        result = 0
    sys.exit(result)


if __name__ == "__main__":
    main()
