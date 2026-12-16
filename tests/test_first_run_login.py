"""首次运行登录提示守卫（2026-12-16 上报 5489）

事故：Windows 启动器每次启动都无条件把当前账号口令写进
`MRRC_FIRST_RUN_LOGIN_USER/PASSWORD` → MRRC 的登录页（本机 127.0.0.1）永远显示
“First-run login / Username / Password” 明文框；用户改密码后，提示框还跟着变成
新口令（因为每次 ensure_users() 读到的就是当前口令）。Quick Start.txt 同理，
每次启动都重写当前明文口令。

修法：
  ① windows/launcher.py 只在 generated_login（刚刚生成账号）时导出/写入口令；
  ② MRRC AuthLoginHandler 只在提示口令仍与当前用户文件匹配时显示，登录成功后清掉。
"""

import ast
import importlib.util
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MRRC = REPO / "MRRC"
LAUNCHER = REPO / "windows" / "launcher.py"


def load_launcher():
    spec = importlib.util.spec_from_file_location("mrrc_launcher_first_run", LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _extract_funcs(names, extra_globals):
    """从 MRRC 抽出纯逻辑函数（连同同文件里的模块级赋值常量）真跑。"""
    tree = ast.parse(MRRC.read_text(encoding="utf-8"))
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            nodes.append(node)
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(t in {"_DIG_RIG_MODES"} for t in targets):
                nodes.append(node)
    mod = ast.Module(body=nodes, type_ignores=[])
    ast.fix_missing_locations(mod)
    g = dict(extra_globals)
    exec(compile(mod, str(MRRC), "exec"), g)  # noqa: S102 - 仓库既有测试约定
    return g


class LauncherFirstRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launcher = load_launcher()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mrrc-firstrun-")
        self._old_localappdata = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = self.tmp
        (Path(self.tmp) / "MRRC").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        if self._old_localappdata is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = self._old_localappdata
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ensure_users_generates_only_first_time(self):
        user, password, generated = self.launcher.ensure_users()
        self.assertTrue(generated, "首次启动应生成账号")
        self.assertEqual(user, self.launcher.DEFAULT_LOGIN_USER)
        self.assertTrue(password)
        user2, password2, generated2 = self.launcher.ensure_users()
        self.assertFalse(generated2, "已有账号后不得再标记为首次生成")
        self.assertEqual((user2, password2), (user, password))

    def test_quick_start_only_leaks_password_on_first_run(self):
        user, password, _ = self.launcher.ensure_users()
        self.launcher.write_quick_start(user, password)
        first = self.launcher.quick_start_path().read_text(encoding="utf-8")
        self.assertIn(password, first, "首次运行的 Quick Start 应给出刚生成的口令")
        # 之后每次启动传 None（main 里 generated_login=False 的路径）
        self.launcher.write_quick_start(user, None)
        later = self.launcher.quick_start_path().read_text(encoding="utf-8")
        self.assertNotIn(password, later, "后续启动不得把明文口令重新写进 Quick Start")
        self.assertIn("unchanged", later)

    def test_main_only_exports_hint_when_generated(self):
        """MRRC_FIRST_RUN_LOGIN_* 的导出必须被 generated_login 守着。"""
        tree = ast.parse(LAUNCHER.read_text(encoding="utf-8"))
        main = next(n for n in tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main")
        exported = []
        guarded = []

        def scan(stmts, in_generated_if=False):
            for st in stmts:
                if isinstance(st, ast.If):
                    test_src = ast.dump(st.test)
                    now_guarded = in_generated_if or ("generated_login" in test_src)
                    scan(st.body, now_guarded)
                    scan(st.orelse, in_generated_if)
                elif isinstance(st, ast.Assign):
                    for tgt in st.targets:
                        if isinstance(tgt, ast.Subscript) and isinstance(tgt.slice, ast.Constant):
                            if str(tgt.slice.value).startswith("MRRC_FIRST_RUN_LOGIN_"):
                                exported.append(tgt.slice.value)
                                if in_generated_if:
                                    guarded.append(tgt.slice.value)

        scan(main.body)
        self.assertTrue(exported, "没找到 MRRC_FIRST_RUN_LOGIN_* 的导出（路径可能写错）")
        self.assertEqual(sorted(exported), sorted(guarded),
                         "MRRC_FIRST_RUN_LOGIN_* 必须只在 generated_login 为真时导出")

    def test_write_quick_start_call_passes_password_only_when_generated(self):
        src = LAUNCHER.read_text(encoding="utf-8")
        self.assertIn("write_quick_start(login_user, login_password if generated_login else None)", src)


class ServerFirstRunHintTest(unittest.TestCase):
    """MRRC 侧：提示口令必须仍然有效（用户改过口令后立即消失）。"""

    def _hint(self, env_pairs, users_text):
        tmp = tempfile.mkdtemp(prefix="mrrc-hint-")
        self.addCleanup(shutil.rmtree, tmp, True)
        db = Path(tmp) / "MRRC_users.db"
        db.write_text(users_text, encoding="utf-8")
        env = dict(env_pairs)
        fake_config = {"SERVER": {"auth": "FILE", "db_users_file": str(db)}}
        g = _extract_funcs(
            {"_file_auth_valid", "first_run_login_hint"},
            {
                "os": types.SimpleNamespace(environ=env),
                "config": fake_config,
                "config_io": types.SimpleNamespace(
                    read_text=lambda p: Path(p).read_text(encoding="utf-8")),
            },
        )
        return g["first_run_login_hint"]()

    def test_returns_hint_when_password_still_matches(self):
        hint = self._hint(
            {"MRRC_FIRST_RUN_LOGIN_USER": "admin",
             "MRRC_FIRST_RUN_LOGIN_PASSWORD": "fresh123"},
            "admin fresh123\n",
        )
        self.assertEqual(hint, ("admin", "fresh123"))

    def test_hidden_after_user_changed_password(self):
        hint = self._hint(
            {"MRRC_FIRST_RUN_LOGIN_USER": "admin",
             "MRRC_FIRST_RUN_LOGIN_PASSWORD": "fresh123"},
            "admin my-new-password\n",
        )
        self.assertIsNone(hint, "用户改过口令后，登录页不得再显示任何明文口令提示")

    def test_no_env_no_hint(self):
        self.assertIsNone(self._hint({}, "admin fresh123\n"))

    def test_login_handler_uses_validated_hint_and_clears_after_login(self):
        src = MRRC.read_text(encoding="utf-8")
        self.assertIn("hint = first_run_login_hint()", src)
        start = src.index("class AuthLoginHandler")
        end = src.index("class AuthLogoutHandler", start)
        body = src[start:end]
        self.assertIn("os.environ.pop('MRRC_FIRST_RUN_LOGIN_PASSWORD', None)", body,
                      "登录成功后应清掉首次运行提示（否则退出登录后仍会明文显示）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
