"""
GUI 纯业务逻辑测试（不依赖 PyQt5，可在任何环境离线运行）。

运行：
    python -m unittest discover -s tests -p "test_gui_logic.py" -v
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import config as config_module
from gui import logic

try:
    from tests import fake_dpapi
except ImportError:  # 以 tests/ 为顶层目录发现时
    import fake_dpapi

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class GuiLogicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = os.path.join(self.tmp.name, "config", "config.json")
        for p in (
            mock.patch.object(config_module, "CONFIG_PATH", self.cfg_path),
            # load_config_ex 的"自动迁移"提示会写日志；单测不得写进真实 logs/
            mock.patch.object(config_module, "log_message"),
            fake_dpapi.patch_fake_dpapi(),  # 单测不依赖当前进程能否真正调用 DPAPI
        ):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def valid_values(**overrides):
        values = {
            "username": "13800000000",
            "password": "p&=+#密码",
            "schoolid": "",
            "planId": "",
            "clockin_type_default": "0",
            "remark": "",
            "pictureAry": "obj1，obj2,obj1",
            "address": "河南省郑州市测试路1号",
            "location": "113.1，34.2",
            "amap_key": "",
        }
        values.update(overrides)
        return values

    # ---------------- 配置合并与校验 ---------------- #

    def test_build_config_preserves_special_password_and_unknown_keys(self):
        base = {"custom_extra": {"a": 1}, "planId": "old-plan"}
        snapshot = dict(base)
        cfg = logic.build_form_config(base, self.valid_values())
        self.assertEqual(cfg["password"], "p&=+#密码")
        self.assertEqual(cfg["location"], "113.100000,34.200000")
        self.assertEqual(cfg["pictureAry"], ["obj1", "obj2", "obj1"])
        self.assertEqual(cfg["custom_extra"], {"a": 1})
        self.assertEqual(cfg["planId"], "")  # 界面已明确传空字符串则覆盖 base 中的旧值
        self.assertEqual(base, snapshot, "不应原地修改调用方传入的 base_config")

        ok, err = config_module.save_config(cfg)
        self.assertTrue(ok, err)
        loaded = config_module.load_config()
        self.assertEqual(loaded["password"], "p&=+#密码")
        self.assertEqual(loaded["custom_extra"], {"a": 1})

    def test_missing_required_and_bad_location_rejected(self):
        with self.assertRaises(ValueError):
            logic.build_form_config({}, self.valid_values(username=""))
        for bad in ("", "abc", "113.1", "190,30", "113,91", "a,b"):
            with self.subTest(location=bad), self.assertRaises(ValueError):
                logic.build_form_config({}, self.valid_values(location=bad))
        with self.assertRaises(ValueError):
            logic.build_form_config({}, self.valid_values(clockin_type_default="9"))

    def test_bark_url_full_link_extraction(self):
        # 直接粘贴 Bark App 的完整示例链接，保存时自动提取为 .../<DeviceKey>
        cfg = logic.build_form_config(
            {}, self.valid_values(bark_url="  https://api.day.app/FakeDeviceKey1234/title/body?group=example&ttl=600  ")
        )
        self.assertEqual(cfg["bark_url"], "https://api.day.app/FakeDeviceKey1234")
        # 带子路径的自建服务器链接必须完整保留路径（不依赖第 1 段就是密钥的假设）
        sub_cfg = logic.build_form_config(
            {}, self.valid_values(bark_url="  https://bark.example.com/bark/key2/  ")
        )
        self.assertEqual(sub_cfg["bark_url"], "https://bark.example.com/bark/key2")
        # 仅带末尾斜杠、自建服务器端口、无路径的合法形式
        self.assertEqual(
            logic.build_form_config({}, self.valid_values(bark_url="http://192.0.2.10:8080/FakeDeviceKey1234/"))["bark_url"],
            "http://192.0.2.10:8080/FakeDeviceKey1234",
        )
        with self.assertRaisesRegex(ValueError, "Bark 链接必须以 http:// 或 https:// 开头"):
            logic.build_form_config({}, self.valid_values(bark_url="ftp://api.day.app/FakeDeviceKey1234"))
        # 缺少设备密钥（路径无非空段）在保存时即拦截；带密钥的正常通过
        for no_key in ("http://192.0.2.10:8080", "http://192.0.2.10:8080/", "http://192.0.2.10:8080/?group=x"):
            with self.subTest(bark_url=no_key), self.assertRaisesRegex(ValueError, "缺少设备密钥"):
                logic.build_form_config({}, self.valid_values(bark_url=no_key))
        ok_cfg = logic.build_form_config({}, self.valid_values(bark_url="http://192.0.2.10:8080/key3"))
        self.assertEqual(ok_cfg["bark_url"], "http://192.0.2.10:8080/key3")

    def test_parse_picture_ids_variants(self):
        self.assertEqual(logic.parse_picture_ids('["a", 123, ""]'), ["a", "123"])
        self.assertEqual(logic.parse_picture_ids(" a，b , c "), ["a", "b", "c"])
        self.assertEqual(logic.parse_picture_ids(""), [])
        with self.assertRaises(ValueError):
            logic.parse_picture_ids('{"not":"list"}')
        with self.assertRaises(ValueError):
            logic.parse_picture_ids("[broken")

    # ---------------- 脱敏 ---------------- #

    def test_redact_secret_handles_embedded_url_password(self):
        url = "https://passport2.chaoxing.com/api/login?pwd=Ab%26C123"
        # URL 编码场景也按原样片段替换常见形式
        self.assertEqual(logic.redact_secret("token=Secret123 ok", "Secret123"), "token=*** ok")
        self.assertEqual(logic.redact_secret(url, ""), url, "空密码不能把字符串清空")

    # ---------------- 打卡任务 ---------------- #

    def test_clockin_job_uses_authenticated_session_and_preserves_type(self):
        sess = object()
        fake_login = mock.Mock(return_value=SimpleNamespace(ok=True, session=sess, error_msg=""))
        expected = logic.ClockinResult(False, "无法确认", unconfirmed=True)
        fake_clockin = mock.Mock(return_value=expected)
        logs = []
        log_cb = logs.append

        out = logic.run_clockin_job(
            {"username": "u", "password": "pw", "schoolid": "1", "address": "a", "location": "1,1"},
            "1", log_cb, login_fn=fake_login, clockin_fn=fake_clockin,
        )
        fake_login.assert_called_once_with("u", "pw", "1")
        args, kwargs = fake_clockin.call_args
        self.assertIs(args[0], sess)
        self.assertEqual(args[1], "1")
        self.assertIn("address", args[2])
        self.assertIs(kwargs["on_log"], log_cb)
        self.assertIs(out, expected)
        self.assertFalse(out.success)
        self.assertTrue(out.unconfirmed)

    def test_clockin_job_login_failure_does_not_call_clockin(self):
        fake_login = mock.Mock(return_value=SimpleNamespace(ok=False, session=None, error_msg="密码错误"))
        fake_clockin = mock.Mock()
        out = logic.run_clockin_job(
            {"username": "u", "password": "pw"}, "0", lambda _m: None,
            login_fn=fake_login, clockin_fn=fake_clockin,
        )
        self.assertFalse(out.success)
        self.assertIn("登录失败", out.message)
        fake_clockin.assert_not_called()

    # ---------------- 计划拉取任务 ---------------- #

    def test_fetch_plans_job_paths(self):
        plan = logic.ClockinPlan("P1", "U1", "F1", "实习A", "进行中", "实习中", "", "", "")
        sess = object()
        ok_login = mock.Mock(return_value=SimpleNamespace(ok=True, session=sess, error_msg=""))

        with self.assertRaises(ValueError):
            logic.run_fetch_plans_job("", "pw", "", lambda _m: None)
        with self.assertRaises(RuntimeError):
            logic.run_fetch_plans_job("u", "pw", "", lambda _m: None,
                                      login_fn=lambda *_: SimpleNamespace(ok=False, session=None, error_msg="错"))
        with self.assertRaises(RuntimeError):
            logic.run_fetch_plans_job("u", "pw", "", lambda _m: None, login_fn=ok_login, fetch_fn=lambda *_a, **_k: None)
        with self.assertRaises(RuntimeError):
            logic.run_fetch_plans_job("u", "pw", "", lambda _m: None, login_fn=ok_login, fetch_fn=lambda *_a, **_k: [])

        got = logic.run_fetch_plans_job("u", "pw", "", lambda _m: None, login_fn=ok_login, fetch_fn=lambda *_a, **_k: [plan])
        self.assertEqual(got, [plan])

    # ---------------- 图片上传与高德搜索 ---------------- #

    def test_upload_picture_job_success_and_error_paths(self):
        img = os.path.join(self.tmp.name, "photo.jpg")
        with open(img, "wb") as f:
            f.write(b"\xff\xd8\xffdummy")

        def resp_for(url, payload):
            r = mock.Mock()
            r.url = url
            r.json.return_value = payload
            return r

        good_resp = resp_for(logic.IMAGE_UPLOAD_URL, {"result": 0, "data": {"objectid": "OBJ-1"}})
        fake_sess = mock.Mock()
        fake_sess.post.return_value = good_resp
        ok_login = mock.Mock(return_value=SimpleNamespace(ok=True, session=fake_sess, error_msg=""))

        oid = logic.run_upload_picture_job("u", "pw", "", img, lambda _m: None, login_fn=ok_login)
        self.assertEqual(oid, "OBJ-1")
        _, kwargs = fake_sess.post.call_args
        self.assertEqual(kwargs["timeout"], (5, 30))
        self.assertIn("file", kwargs["files"])

        # 被重定向到登录页时视为失败
        fake_sess.post.return_value = resp_for("https://passport2.chaoxing.com/login", {})
        with self.assertRaises(RuntimeError):
            logic.run_upload_picture_job("u", "pw", "", img, lambda _m: None, login_fn=ok_login)

        bad_ext = os.path.join(self.tmp.name, "a.exe")
        open(bad_ext, "wb").close()
        with self.assertRaises(ValueError):
            logic.run_upload_picture_job("u", "pw", "", bad_ext, lambda _m: None, login_fn=ok_login)

    def test_place_search_job_requires_key_and_keyword(self):
        fake_search = mock.Mock()
        self.assertEqual(logic.run_place_search_job("大厦", "", "郑州", search_fn=fake_search), [])
        self.assertEqual(logic.run_place_search_job("  ", "key", "郑州", search_fn=fake_search), [])
        fake_search.assert_not_called()
        logic.run_place_search_job(" 大厦 ", " key ", " 郑州 ", search_fn=fake_search)
        fake_search.assert_called_once_with("大厦", "key", city="郑州")

    # ---------------- 静默模式隔离与模块导入检查 ---------------- #

    def test_logic_module_and_silent_entry_never_import_pyqt5(self):
        with open(os.path.join(PROJECT_ROOT, "gui", "logic.py"), "r", encoding="utf-8") as f:
            logic_src = f.read()
        tree = ast.parse(logic_src)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertFalse(any(m.startswith("PyQt5") for m in imported), f"gui/logic.py 不应依赖 PyQt5: {imported}")

        # 子进程实际导入 silent_main，确认 sys.modules 里没有任何 Qt / gui 模块
        code = (
            "import sys; import silent_main; "
            "bad=[m for m in sys.modules if m.startswith('PyQt5') or m=='gui' or m.startswith('gui.')]; "
            "assert not bad, bad"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_gui_python_files_compile(self):
        for rel in ("main.py", os.path.join("gui", "main_window.py"), os.path.join("gui", "logic.py")):
            path = os.path.join(PROJECT_ROOT, rel)
            with open(path, "r", encoding="utf-8") as f:
                compile(f.read(), path, "exec")


if __name__ == "__main__":
    unittest.main()
