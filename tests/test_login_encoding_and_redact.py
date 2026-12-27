"""
P0 止血修复的离线回归测试（不访问网络、不读写真实配置）：
  1. core/auth.login 与 core/diagnostics.check_login 用 params= 交给 requests 编码，URL 不再手工拼 pwd
  2. 登录网络异常的 error_msg 不含原始异常文本 / 密码
  3. redact_secret 已下沉到 core/redact.py，gui/logic.py 复用同一实现
  4. silent_main 的日志 / last_error.txt / 弹窗文本全部经过脱敏
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from core import auth, diagnostics, redact
from core.auth import LOGIN_URL, AuthResult
from core.clockin import ClockinResult
from gui import logic

SECRET = "a&b+c=d#e%f"


class FakeResp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class LoginParamsEncodingTest(unittest.TestCase):
    def _capture(self, call, module="core.auth"):
        with mock.patch(f"{module}.request_with_retry", return_value=FakeResp({"result": False})) as rw:
            call()
        rw.assert_called_once()
        args, kwargs = rw.call_args
        return args, kwargs

    def test_auth_login_passes_params_dict_not_concatenated_url(self):
        args, kwargs = self._capture(lambda: auth.login("13800000000", SECRET, "100"))
        fn, url = args
        self.assertEqual(fn.__name__, "post", "应传入 session.post")
        self.assertEqual(url, LOGIN_URL, "URL 不得再携带查询串")
        self.assertEqual(kwargs["params"], {"name": "13800000000", "pwd": SECRET, "schoolid": "100", "verify": "0"})

    def test_diagnostics_check_login_passes_params_dict(self):
        session = requests.Session()
        args, kwargs = self._capture(
            lambda: diagnostics.check_login(session, "13800000000", SECRET, "100"), module="core.diagnostics",
        )
        self.assertIs(args[0].__self__, session, "应传入同一个 session 的 post")
        self.assertEqual(args[0].__name__, "post")
        self.assertEqual(args[1], LOGIN_URL)
        self.assertEqual(kwargs["params"]["pwd"], SECRET)

    def test_requests_encodes_special_chars_in_query(self):
        params = {"name": "13800000000", "pwd": SECRET, "schoolid": "100", "verify": "0"}
        prepared = requests.Request("POST", LOGIN_URL, params=params).prepare()
        self.assertIn("pwd=a%26b%2Bc%3Dd%23e%25f", prepared.url, "特殊字符必须被百分号编码")
        self.assertNotIn("a&b", prepared.url, "原样 & 会截断查询串")

    def test_auth_login_network_error_hides_exception_text(self):
        leaking = requests.exceptions.ConnectionError(f"Failed: {LOGIN_URL}?name=1&pwd={SECRET}")
        with mock.patch("core.auth.request_with_retry", side_effect=leaking):
            result = auth.login("13800000000", SECRET)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_msg, "登录请求失败：ConnectionError")
        self.assertNotIn(SECRET, result.error_msg)
        self.assertNotIn("passport2", result.error_msg, "不得回传含 URL 的异常文本")

    def test_diagnostics_login_network_error_hides_exception_text(self):
        leaking = requests.exceptions.ReadTimeout(f"Read timed out: {LOGIN_URL}?pwd={SECRET}")
        with mock.patch("core.diagnostics.request_with_retry", side_effect=leaking):
            result = diagnostics.check_login(requests.Session(), "13800000000", SECRET)
        self.assertFalse(result.ok)
        self.assertEqual(result.message, "请求失败：ReadTimeout")
        self.assertNotIn(SECRET, result.message)


class RedactRelocationTest(unittest.TestCase):
    def test_core_redact_replaces_secret_only(self):
        self.assertEqual(redact.redact_secret(f"pwd={SECRET} ok", SECRET), "pwd=*** ok")
        self.assertEqual(redact.redact_secret("unchanged", ""), "unchanged", "空密码不能清空文本")
        self.assertEqual(redact.redact_secret(None, SECRET), "")

    def test_gui_logic_reuses_core_implementation(self):
        self.assertIs(logic.redact_secret, redact.redact_secret)


class SilentMainRedactionTest(unittest.TestCase):
    CFG = {"username": "13800000000", "password": SECRET, "schoolid": "", "address": "a", "location": "1,1"}

    def _run(self, auth_result, clockin_result=None):
        import silent_main
        with mock.patch.object(sys, "argv", ["silent_main.py", "--type", "0"]), \
             mock.patch("silent_main.ensure_dirs", return_value=(True, "")), \
             mock.patch("silent_main.check_writable", return_value=(True, "")), \
             mock.patch("silent_main.load_config_ex", return_value=(dict(self.CFG), "")), \
             mock.patch("silent_main.random.randint", return_value=0), \
             mock.patch("silent_main.login", return_value=auth_result), \
             mock.patch("silent_main.clockin_main", return_value=clockin_result), \
             mock.patch("silent_main.log_message") as log_mock, \
             mock.patch("silent_main._write_last_error") as last_err, \
             mock.patch("silent_main._notify_failure") as notify:
            code = silent_main.main()
        texts = [c.args[0] for c in log_mock.call_args_list]
        texts += [c.args[0] for c in last_err.call_args_list]
        texts += [c.args[0] for c in notify.call_args_list]
        return code, texts

    def test_login_failure_text_is_redacted_everywhere(self):
        # 模拟旧实现可能回传的含密码文本，验证静默入口无论如何都会脱敏
        code, texts = self._run(AuthResult(False, error_msg=f"登录失败 pwd={SECRET}"))
        self.assertEqual(code, 3)
        self.assertTrue(texts)
        for t in texts:
            self.assertNotIn(SECRET, t)
        self.assertTrue(any("***" in t for t in texts))
        self.assertTrue(any("登录失败" in t for t in texts))

    def test_clockin_failure_text_is_redacted_everywhere(self):
        code, texts = self._run(AuthResult(True, session=object()), ClockinResult(False, f"[新版]失败 {SECRET}"))
        self.assertEqual(code, 1)
        for t in texts:
            self.assertNotIn(SECRET, t)
        self.assertTrue(any("打卡失败：[新版]失败 ***" in t for t in texts))


if __name__ == "__main__":
    unittest.main()
