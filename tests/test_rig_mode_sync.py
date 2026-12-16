"""FT-857D 三连问题守卫（2026-12-09 上报 95aa）

用户原话：
  ① FT857D 频率显示不全，14.270.55 只显示 14.270
  ② web 界面设置不了模式，电台改变模式后界面不跟随切换
  ③ 电台使用 DIG 模式，而界面显示 USB 模式

根因（逐条）：
  ① www/controls.js::showTRXfreq 把 100Hz/10Hz 的赋值包在 `if (freq-100mhz)` 里，
     而 mobile_modern.html 没有 freq-100mhz 元素 → 服务端下发的频率只刷新 kHz 5 位；
  ② setMode 按模式硬编码 passband（2400/6000/500/…），hamlib 的 FT-857 后端
     （ft857.c）对任何非 RIG_PASSBAND_NORMAL(0)/NOCHANGE(-1) 的宽度返回
     -RIG_EINVAL → rigctld 回 `RPRT -1`，用户点任何模式都失败；另外服务端只有频率
     同步线程，没有任何模式轮询/广播 → 电台改模式网页永远不知道；
  ③ getMode 把 RTTY/PKTUSB/DATA/DIG/PSK 统统折叠成 USB；FT-857 处在 DIG 时
     hamlib 按菜单回报 RTTY / RTTYR / PKTLSB / PKTUSB，网页因此显示 USB。

本测试三层：
  A. 静态守卫（服务端广播纪律、passband=0、菜单含 DIG）；
  B. Python 行为（AST 抽出 getMode/setMode 归一函数真跑）；
  C. node 行为（抽出 showTRXfreq 在假 DOM 上跑 5 位 kHz 布局与 9 位旧布局）。
"""

import ast
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MRRC = REPO / "MRRC"
WWW = REPO / "www"


def _mrrc_src() -> str:
    return MRRC.read_text(encoding="utf-8")


def _load_mode_runtime():
    """抽出 _rig_mode_to_ui / _ui_mode_to_rig / TRXRIG.getMode/setMode 到假环境里。"""
    src = _mrrc_src()
    tree = ast.parse(src)
    consts, funcs = [], []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if "_DIG_RIG_MODES" in names:
                consts.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in ("_rig_mode_to_ui",
                                                                 "_ui_mode_to_rig"):
            funcs.append(node)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TRXRIG")
    methods = [n for n in cls.body
               if isinstance(n, ast.FunctionDef) and n.name in ("getMode", "setMode")]
    rig_cls = ast.ClassDef(name="Rig", bases=[], keywords=[],
                           body=methods, decorator_list=[])
    mod = ast.Module(body=consts + funcs + [rig_cls], type_ignores=[])
    ast.fix_missing_locations(mod)

    quiet = lambda *a, **k: None                                      # noqa: E731
    box = {"sent": [], "reply": "RPRT 0\n"}
    saved = []

    class FakeSock:
        def settimeout(self, _):
            pass

        def connect(self, _):
            pass

        def sendall(self, data):
            box["sent"].append(data.decode())

        def recv(self, _):
            if box.get("replies"):
                return box["replies"].pop(0).encode()
            return box["reply"].encode()

        def close(self):
            pass

    g = {
        "logger": types.SimpleNamespace(debug=quiet, info=quiet,
                                        warning=quiet, error=quiet),
        "socket": types.SimpleNamespace(AF_INET=2, SOCK_STREAM=1,
                                        socket=lambda *a: FakeSock()),
        "save_rig_state": lambda **kw: saved.append(kw),
        "_rig_state": {},
        "print": quiet,
    }
    exec(compile(mod, str(MRRC), "exec"), g)  # noqa: S102 - 仓库既有测试约定
    return g, box, saved


def _make_rig(g, mode_reply="USB\n2400\n", dig_rig_mode=""):
    rig = g["Rig"]()
    rig.rig = "rigctld_daemon"
    rig.rigctld_host, rig.rigctld_port = "127.0.0.1", 4532
    rig.infos = {"MODE": "USB", "FREQ": 7200000}
    rig._mode_reply = mode_reply
    rig._rigctld_command = lambda cmd: rig._mode_reply if cmd == "m" else ""
    if dig_rig_mode:
        rig._dig_rig_mode = dig_rig_mode
    return rig


class ModeNormalizationBehaviorTest(unittest.TestCase):
    def setUp(self):
        self.g, self.box, self.saved = _load_mode_runtime()
        self.to_ui = self.g["_rig_mode_to_ui"]
        self.to_rig = self.g["_ui_mode_to_rig"]

    def test_rig_mode_to_ui_keeps_dig_family_as_dig(self):
        for raw in ("RTTY", "RTTYR", "PKTUSB", "PKTLSB", "PKTFM", "DATA", "PSK", "DIG"):
            self.assertEqual(self.to_ui(raw), "DIG", f"{raw} 应显示为 DIG，不是 USB")
        self.assertEqual(self.to_ui("USB"), "USB")
        self.assertEqual(self.to_ui("LSB"), "LSB")
        self.assertEqual(self.to_ui("CWR"), "CW")
        self.assertEqual(self.to_ui("WFM"), "WFM")

    def test_ui_mode_to_rig_uses_observed_token_then_pktusb(self):
        self.assertEqual(self.to_rig("DIG", "RTTY"), "RTTY",
                         "电台回报 DIG 时用什么名字，写回去就用什么名字")
        self.assertEqual(self.to_rig("DIG", ""), "PKTUSB",
                         "从没见过 DIG 的原始名时用最通用的 PKTUSB（FT-857 映射为 DIG）")
        self.assertEqual(self.to_rig("RTTY", ""), "RTTY", "调用方本来就是 rig 模式名时原样用")
        self.assertEqual(self.to_rig("USB", ""), "USB")

    def test_get_mode_reports_dig_and_remembers_raw_token(self):
        rig = _make_rig(self.g, mode_reply="RTTY\n2200\n")
        self.assertEqual(rig.getMode(), "DIG")
        self.assertEqual(rig.infos["MODE"], "DIG")
        self.assertEqual(rig._dig_rig_mode, "RTTY")

        rig2 = _make_rig(self.g, mode_reply="PKTUSB\n2400\n")
        self.assertEqual(rig2.getMode(), "DIG")
        self.assertEqual(rig2._dig_rig_mode, "PKTUSB")

    def test_get_mode_none_does_not_overwrite_with_none(self):
        rig = _make_rig(self.g, mode_reply="None\n2200\n")
        rig.infos["MODE"] = "LSB"
        self.assertEqual(rig.getMode(), "LSB", "rigctld 回 None 时不能把模式刷成 NONE")
        rig2 = _make_rig(self.g, mode_reply="\n2200\n")
        rig2.infos["MODE"] = "LSB"
        self.assertEqual(rig2.getMode(), "LSB", "只有通带行时沿用上次已知模式")

    def test_set_mode_sends_backend_default_passband_zero(self):
        rig = _make_rig(self.g)
        self.assertEqual(rig.setMode("LSB"), "LSB")
        self.assertEqual(self.box["sent"], ["M LSB 0\n"],
                         "passband 必须发 0；发 2400 会被 FT-857 后端拒绝（RPRT -1）")
        self.assertEqual(self.saved[-1].get("mode"), "LSB")
        self.assertEqual(self.saved[-1].get("rig_mode"), "LSB")

    def test_set_mode_dig_round_trips_observed_token(self):
        rig = _make_rig(self.g, dig_rig_mode="RTTY")
        self.assertEqual(rig.setMode("DIG"), "DIG")
        self.assertEqual(self.box["sent"], ["M RTTY 0\n"])
        self.assertEqual(self.saved[-1].get("mode"), "DIG")
        self.assertEqual(self.saved[-1].get("rig_mode"), "RTTY")

    def test_set_mode_dig_falls_back_to_saved_rig_mode_then_pktusb(self):
        self.g["_rig_state"].clear()
        self.g["_rig_state"]["rig_mode"] = "RTTY"
        rig = _make_rig(self.g)
        self.assertEqual(rig.setMode("DIG"), "DIG")
        self.assertEqual(self.box["sent"], ["M RTTY 0\n"], "应使用落盘的 rig_mode")

        self.g["_rig_state"].clear()
        self.box["sent"].clear()
        rig2 = _make_rig(self.g)
        rig2.setMode("DIG")
        self.assertEqual(self.box["sent"], ["M PKTUSB 0\n"], "无任何线索时兜底 PKTUSB")

    def test_set_mode_rejected_keeps_old_mode_and_does_not_persist(self):
        rig = _make_rig(self.g)
        rig.infos["MODE"] = "USB"
        self.box["reply"] = "RPRT -1\n"
        self.assertEqual(rig.setMode("AM"), "USB", "电台拒绝时应返回旧模式（前端回滚）")
        self.assertEqual(self.saved, [], "被拒绝的模式不得写入 rig_state")

    def test_set_mode_dig_retries_fallback_when_backend_rejects_token(self):
        """FT-857 的 DIG-RTTY-U 回报 RTTYR，但 ft857.c 的 set_mode 不收 RTTYR。"""
        rig = _make_rig(self.g, dig_rig_mode="RTTYR")
        self.box["replies"] = ["RPRT -1\n", "RPRT 0\n"]
        self.assertEqual(rig.setMode("DIG"), "DIG")
        self.assertEqual(self.box["sent"], ["M RTTYR 0\n", "M PKTUSB 0\n"],
                         "首选名字被拒后应依次退回 PKTUSB")
        self.assertEqual(self.saved[-1].get("rig_mode"), "PKTUSB")
        self.assertEqual(rig._dig_rig_mode, "PKTUSB")


class ServerModeSyncStructureTest(unittest.TestCase):
    def test_mode_broadcast_exists_and_obeys_ioloop_discipline(self):
        src = _mrrc_src()
        self.assertIn("def _broadcast_mode_to_clients", src)
        start = src.index("def _broadcast_mode_to_clients")
        end = src.index("def _broadcast_freq_to_clients", start)
        block = src[start:end]
        self.assertIn("getMode:", block)
        self.assertIn("MAIN_IOLOOP.add_callback", block,
                      "后台线程广播必须经 MAIN_IOLOOP.add_callback")

    def test_frequency_sync_thread_also_polls_and_broadcasts_mode(self):
        src = _mrrc_src()
        start = src.index("class FrequencySyncThread")
        block = src[start:src.index("load_optimized_configs()", start)]
        self.assertIn("CTRX.getMode()", block, "同步线程必须轮询模式（电台面板改模式才能跟随）")
        self.assertIn("_broadcast_mode_to_clients(", block)

    def test_set_mode_no_longer_hardcodes_passband(self):
        src = _mrrc_src()
        self.assertNotIn("_get_default_passband", src)
        self.assertIn('mode_cmd = f"M {cand} 0"', src)

    def test_get_mode_no_longer_folds_data_modes_into_usb(self):
        src = _mrrc_src()
        for bad in ('"RTTY": "USB"', '"PKTUSB": "USB"', '"DIG": "USB"'):
            self.assertNotIn(bad, src, f"旧的折叠映射仍在：{bad}")

    def test_ui_pages_offer_dig_mode(self):
        html = (WWW / "index.html").read_text(encoding="utf-8")
        html_zh = (WWW / "index_zh.html").read_text(encoding="utf-8")
        for page, name in ((html, "index.html"), (html_zh, "index_zh.html")):
            m = re.search(r'id="div-mode_menu".*?</div>', page, re.S)
            self.assertIsNotNone(m, f"{name} 缺 div-mode_menu")
            self.assertIn(">DIG</li>", m.group(0), f"{name} 模式菜单缺 DIG 档")
        js = (WWW / "mobile_modern.js").read_text(encoding="utf-8")
        m = re.search(r"const MOBILE_MODES\s*=\s*\[([^\]]*)\]", js)
        self.assertIsNotNone(m)
        self.assertIn("'DIG'", m.group(1), "移动端模式循环表缺 DIG")


NODE_HARNESS = r"""
const fs = require('fs');
function extract(src, name) {
  const idx = src.indexOf('function ' + name + '(');
  if (idx < 0) return '';
  let depth = 0, started = false;
  for (let j = src.indexOf('{', idx); j < src.length; j++) {
    if (src[j] === '{') { depth++; started = true; }
    else if (src[j] === '}') { depth--; if (started && depth === 0) return src.slice(idx, j + 1); }
  }
  return '';
}
const src = fs.readFileSync(process.argv[2], 'utf8');
const code = extract(src, 'showTRXfreq');
const spec = JSON.parse(process.argv[3]);
const elems = {};
for (const id of spec.ids) elems[id] = { id: id, innerHTML: '' };
const document = { getElementById: (id) => elems[id] || null };
const fn = new Function('document', 'TRXfrequency', 'parseInt', 'isNaN', 'Math',
                        code + '\nreturn showTRXfreq;');
const show = fn(document, 0, parseInt, isNaN, Math);
show(spec.freq);
const out = {};
for (const id of spec.ids) out[id] = elems[id].innerHTML;
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "未安装 node，跳过前端频率显示行为测试")
class FrequencyDisplayBehaviorTest(unittest.TestCase):
    def _run(self, ids, freq):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            harness = fh.name
            fh.write(NODE_HARNESS)
        try:
            r = subprocess.run(
                ["node", harness, str(WWW / "controls.js"),
                 __import__("json").dumps({"ids": ids, "freq": freq})],
                capture_output=True, text=True, timeout=20)
        finally:
            Path(harness).unlink(missing_ok=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return __import__("json").loads(r.stdout)

    def test_mobile_modern_shows_last_two_digits(self):
        """14.270.55（14270550 Hz）在 5 位 kHz 布局上必须显示 14.270.55，而不是 14.270.00。"""
        ids = ["freq-10mhz", "freq-1mhz", "freq-100khz", "freq-10khz",
               "freq-1khz", "freq-100hz", "freq-10hz"]
        got = self._run(ids, 14270550)
        self.assertEqual(got["freq-10mhz"], "1")
        self.assertEqual(got["freq-1mhz"], "4")
        self.assertEqual(got["freq-100khz"], "2")
        self.assertEqual(got["freq-10khz"], "7")
        self.assertEqual(got["freq-1khz"], "0")
        self.assertEqual(got["freq-100hz"], "5", "100Hz 位没刷新（末两位停在 00）")
        self.assertEqual(got["freq-10hz"], "5", "10Hz 位没刷新（末两位停在 00）")

    def test_legacy_nine_digit_layout_still_works(self):
        ids = ["freq-100mhz", "freq-10mhz", "freq-1mhz", "freq-100khz", "freq-10khz",
               "freq-1khz", "freq-100hz", "freq-10hz", "freq-1hz"]
        got = self._run(ids, 14270550)
        self.assertEqual(got["freq-100mhz"], "0")
        self.assertEqual(got["freq-10mhz"], "1")
        self.assertEqual(got["freq-1khz"], "0")
        self.assertEqual(got["freq-100hz"], "5")
        self.assertEqual(got["freq-10hz"], "5")
        self.assertEqual(got["freq-1hz"], "0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
