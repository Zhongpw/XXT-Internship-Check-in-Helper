"""
P1 工程修复的离线回归测试（不访问网络；配置、锁、日志全部指向临时目录）：
  1. 配置原子写入：无残留 .tmp；os.replace 失败时返回错误且不留半截文件；并发读写不会读到损坏 JSON
  2. DPAPI：save/load round-trip；旧明文自动迁移；密文损坏 / 跨账户解密失败返回可读错误
  3. 非 JSON 响应：fetch_plans / 诊断各项返回结构化失败而非抛异常
  4. 静默入口：未预期异常有兜底（写 last_error、返回 1）；经纬度不合法、密文无法解密时不发请求
  5. "未签到"精确匹配并以 WARNING 记录
  6. 打卡互斥锁：第二个进程被拒；过期锁自动清理；clockin_main 取不到锁时 0 次 POST
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from core import config as config_module
from core import diagnostics
from core import lock as lock_module
from core import secrets
from core.clockin import clockin_main, fetch_plans, today_clockin_status
from gui import logic

try:
    from tests import fake_dpapi
except ImportError:  # 以 tests/ 为顶层目录发现时
    import fake_dpapi


def _temp_config_path(tmp):
    return os.path.join(tmp, "config", "config.json")


class IsolatedConfigMixin:
    """把 CONFIG_PATH、日志、锁全部指向临时目录，并用假 DPAPI；绝不触碰真实配置 / 日志，也不依赖运行环境。"""

    use_fake_dpapi = True
    isolate_keyfile = False  # keyfile 用例：把 %LOCALAPPDATA% 指到临时目录，密钥文件绝不写到真实用户目录

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = _temp_config_path(self.tmp.name)
        self.patches = [
            mock.patch.object(config_module, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(lock_module, "CHECKIN_LOCK_PATH", os.path.join(self.tmp.name, "checkin.lock")),
            mock.patch.object(config_module, "log_message"),
        ]
        if self.use_fake_dpapi:
            self.patches.append(fake_dpapi.patch_fake_dpapi())
        if self.isolate_keyfile:
            self.patches.append(mock.patch.dict(os.environ, {"LOCALAPPDATA": self.tmp.name}))
        started = [p.start() for p in self.patches]
        self.log_mock = started[2]
        os.makedirs(os.path.dirname(self.cfg_path), exist_ok=True)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write_raw(self, text: str) -> None:
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(text)


class AtomicConfigWriteTest(IsolatedConfigMixin, unittest.TestCase):
    CFG = {"username": "u", "password": "p&=+#密码", "schoolid": "", "address": "a",
           "location": "113.1,34.2", "remark": "", "pictureAry": [], "amap_key": "KEY"}

    def test_save_then_load_round_trip_and_no_tmp_left(self):
        ok, err = config_module.save_config(self.CFG)
        self.assertTrue(ok, err)
        self.assertFalse(os.path.exists(self.cfg_path + ".tmp"), "临时文件必须被 os.replace 掉")
        with open(self.cfg_path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("p&=+#密码", raw, "密码不得以明文落盘")
        self.assertNotIn('"KEY"', raw, "高德 Key 不得以明文落盘")
        loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "p&=+#密码")
        self.assertEqual(loaded["amap_key"], "KEY")

    def test_replace_failure_reports_error_and_cleans_tmp(self):
        ok, err = config_module.save_config(self.CFG)
        self.assertTrue(ok, err)
        with open(self.cfg_path, encoding="utf-8") as f:
            before = f.read()
        with mock.patch("core.config.os.replace", side_effect=OSError("sharing violation")):
            ok, err = config_module.save_config(self.CFG | {"remark": "changed"})
        self.assertFalse(ok)
        self.assertIn("sharing violation", err)
        self.assertFalse(os.path.exists(self.cfg_path + ".tmp"), "失败后不得残留临时文件")
        with open(self.cfg_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before, "替换失败时旧配置必须完好")

    def test_concurrent_writer_and_reader_never_see_broken_json(self):
        config_module.save_config(self.CFG)
        errors = []
        stop = threading.Event()

        def writer():
            i = 0
            while not stop.is_set():
                ok, err = config_module.save_config(self.CFG | {"remark": f"v{i}"})
                if not ok:
                    errors.append(err)
                i += 1

        t = threading.Thread(target=writer)
        t.start()
        try:
            for _ in range(150):
                loaded, err = config_module.load_config_ex()
                if err:
                    errors.append(err)
                elif loaded["username"] != "u":
                    errors.append("读到半截配置：username 为空")
        finally:
            stop.set()
            t.join()
        self.assertEqual(errors, [])

    def test_reader_retries_brief_permission_error_during_replace(self):
        config_module.save_config(self.CFG)
        real_open = open
        state = {"left": 2}

        def flaky_open(path, *args, **kwargs):
            if str(path) == self.cfg_path and state["left"] > 0:
                state["left"] -= 1
                raise PermissionError(13, "Permission denied")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=flaky_open):
            loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["username"], "u")
        self.assertEqual(state["left"], 0)

        def always_denied(path, *args, **kwargs):
            if str(path) == self.cfg_path:
                raise PermissionError(13, "Permission denied")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=always_denied), mock.patch.object(config_module.time, "sleep"):
            loaded, err = config_module.load_config_ex()
        self.assertIn("无法读取配置文件", err)
        self.assertEqual(loaded["username"], "")

    def test_broken_json_logs_readable_error_instead_of_print(self):
        self.write_raw('{"username": "u", "password": ')
        with mock.patch("builtins.print") as p:
            loaded, err = config_module.load_config_ex()
        p.assert_not_called()
        self.assertIn("不是合法 JSON", err)
        self.assertIn("第 1 行", err)
        self.assertEqual(loaded["username"], "", "损坏配置不能被当成有效配置使用")
        self.assertEqual(self.log_mock.call_args.args[1], "ERROR")


class DpapiProtectionTest(IsolatedConfigMixin, unittest.TestCase):
    def test_protect_unprotect_round_trip_with_fake_cipher(self):
        stored = secrets.protect_secret("AbC&+=#%中文")
        self.assertTrue(stored.startswith("dpapi:"))
        self.assertNotIn("AbC", stored)
        value, err = secrets.unprotect_secret(stored, "password")
        self.assertEqual(err, "")
        self.assertEqual(value, "AbC&+=#%中文")
        self.assertEqual(secrets.protect_secret(""), "")
        self.assertEqual(secrets.unprotect_secret("", "password"), ("", ""))

    def test_legacy_plaintext_is_readable_and_auto_migrated(self):
        self.write_raw(json.dumps({"username": "u", "password": "Plain&123", "amap_key": "K1"}))
        loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "Plain&123")
        with open(self.cfg_path, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("Plain&123", raw, "加载后应自动迁移为密文")
        self.assertIn("dpapi:", raw)
        again, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(again["password"], "Plain&123", "迁移后必须仍能解密")
        self.assertTrue(any("自动迁移" in str(c.args[0]) for c in self.log_mock.call_args_list))

    def test_corrupted_cipher_gives_readable_error_and_empty_secret(self):
        self.write_raw(json.dumps({"username": "u", "password": "dpapi:not-base64!!"}))
        loaded, err = config_module.load_config_ex()
        self.assertIn("无法解密配置中的 password", err)
        self.assertIn("重新填写并保存", err)
        self.assertEqual(loaded["password"], "", "解不出的密文不能当明文使用")
        self.assertEqual(loaded["username"], "u", "其它字段保持可用")
        with open(self.cfg_path, encoding="utf-8") as f:
            self.assertIn("dpapi:not-base64!!", f.read(), "解密失败时不得覆盖用户的配置文件")

    def test_cipher_from_other_account_or_garbage_bytes(self):
        garbage = "dpapi:" + __import__("base64").b64encode(b"\x01\x02\x03garbage").decode()
        value, err = secrets.unprotect_secret(garbage, "amap_key")
        self.assertEqual(value, "")
        self.assertIn("无法解密", err)

    def test_gui_build_config_still_accepts_plain_form_input(self):
        cfg = logic.build_form_config({}, {
            "username": "u", "password": "p&=+#密码", "schoolid": "", "planId": "",
            "clockin_type_default": "0", "remark": "", "pictureAry": "", "address": "a",
            "location": "118.370000,24.983000", "amap_key": "",
        })
        ok, err = config_module.save_config(cfg)
        self.assertTrue(ok, err)
        loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "p&=+#密码")
        self.assertEqual(loaded["location"], "118.370000,24.983000")


class KeyfileStoreTest(IsolatedConfigMixin, unittest.TestCase):
    """secret_store=keyfile：密钥文件加密、丢失 / 损坏密钥的可读错误、与 dpapi 互不混淆、方案迁移。"""

    use_fake_dpapi = False
    isolate_keyfile = True
    CFG = {"username": "u", "password": "Kf&=+#密码", "address": "a", "location": "113.1,34.2",
           "amap_key": "KFKEY", "secret_store": "keyfile"}

    def setUp(self):
        super().setUp()
        self.key_path = secrets.keyfile_path()
        self.assertTrue(self.key_path.startswith(self.tmp.name), "密钥文件必须位于隔离的临时目录")

    def raw(self) -> str:
        with open(self.cfg_path, encoding="utf-8") as f:
            return f.read()

    def test_keyfile_round_trip_and_key_lives_in_user_dir(self):
        ok, err = config_module.save_config(self.CFG)
        self.assertTrue(ok, err)
        raw = self.raw()
        self.assertIn("keyfile:", raw)
        self.assertNotIn("dpapi:", raw)
        self.assertNotIn("Kf&=+#密码", raw)
        self.assertNotIn("KFKEY", raw)
        self.assertIn(os.path.join(self.tmp.name, "XXT-CheckinHelper"), self.key_path)
        self.assertTrue(os.path.isfile(self.key_path))
        with open(self.key_path, "rb") as f:
            self.assertEqual(f.readline().strip(), b"XXT-CHECKIN-SECRET-KEY v1")
        loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "Kf&=+#密码")
        self.assertEqual(loaded["amap_key"], "KFKEY")
        self.assertEqual(loaded["secret_store"], "keyfile")
        self.assertNotIn("Kf&=+#密码", "".join(str(c) for c in self.log_mock.call_args_list))

    def test_existing_key_is_reused_not_overwritten(self):
        config_module.save_config(self.CFG)
        with open(self.key_path, "rb") as f:
            before = f.read()
        ok, err = config_module.save_config(self.CFG | {"password": "another"})
        self.assertTrue(ok, err)
        with open(self.key_path, "rb") as f:
            self.assertEqual(f.read(), before, "已有密钥不得被覆盖，否则旧密文全部失效")
        loaded, err = config_module.load_config_ex()
        self.assertEqual(loaded["password"], "another")

    def test_missing_key_file_gives_readable_error_and_keeps_config(self):
        config_module.save_config(self.CFG)
        os.remove(self.key_path)
        before = self.raw()
        loaded, err = config_module.load_config_ex()
        self.assertIn("无法解密配置中的 password", err)
        self.assertIn("找不到密钥文件", err)
        self.assertIn("重新填写并保存", err)
        self.assertEqual(loaded["password"], "")
        self.assertEqual(loaded["amap_key"], "")
        self.assertEqual(self.raw(), before, "解密失败不得覆盖或回退为明文")
        self.assertEqual(self.log_mock.call_args.args[1], "ERROR")

    def test_corrupted_key_file_gives_readable_error(self):
        config_module.save_config(self.CFG)
        with open(self.key_path, "wb") as f:
            f.write(b"garbage")
        before = self.raw()
        loaded, err = config_module.load_config_ex()
        self.assertIn("密钥文件已损坏", err)
        self.assertEqual(loaded["password"], "")
        self.assertEqual(self.raw(), before)
        ok, err = config_module.save_config(self.CFG)
        self.assertFalse(ok, "密钥损坏时保存必须失败，而不是换一把新钥匙")
        self.assertIn("密钥文件已损坏", err)
        self.assertIn("配置未保存", err)

    def test_tampered_keyfile_cipher_is_rejected(self):
        stored = secrets.protect_secret("secret-value", "keyfile")
        bad = "keyfile:" + stored[len("keyfile:"):-4] + "AAAA"
        value, err = secrets.unprotect_secret(bad, "password")
        self.assertEqual(value, "")
        self.assertIn("校验失败", err)
        value, err = secrets.unprotect_secret("keyfile:@@@@", "password")
        self.assertEqual(value, "")
        self.assertIn("无法解密", err)

    def test_dpapi_and_keyfile_prefixes_are_not_confused(self):
        dpapi_value = "dpapi:" + __import__("base64").b64encode(b"FAKE\x00dp-secret").decode()
        keyfile_value = secrets.protect_secret("kf-secret", "keyfile")
        self.assertTrue(keyfile_value.startswith("keyfile:"))
        with mock.patch.object(secrets, "_call", side_effect=fake_dpapi.fake_call) as call:
            self.assertEqual(secrets.unprotect_secret(keyfile_value, "password"), ("kf-secret", ""))
            call.assert_not_called()  # keyfile: 密文绝不能走 DPAPI
        with mock.patch.object(secrets, "_call", side_effect=fake_dpapi.fake_call):
            self.assertEqual(secrets.unprotect_secret(dpapi_value, "password"), ("dp-secret", ""))
        with mock.patch.object(secrets, "_call", side_effect=fake_dpapi.fake_call), \
                mock.patch.object(secrets, "_keyfile_decrypt", side_effect=AssertionError("dpapi: 密文不得走密钥文件")):
            self.assertEqual(secrets.unprotect_secret(dpapi_value, "password"), ("dp-secret", ""))
        self.assertEqual(secrets.unprotect_secret("plain-secret", "password"), ("plain-secret", ""))

    def test_invalid_secret_store_is_rejected_without_touching_file(self):
        self.write_raw(json.dumps({"username": "u", "password": "Plain", "secret_store": "keyfie"}))
        before = self.raw()
        with mock.patch("builtins.print") as p:
            loaded, err = config_module.load_config_ex()
        p.assert_not_called()
        self.assertIn("secret_store 取值无效", err)
        self.assertIn("keyfie", err)
        self.assertEqual(self.raw(), before, "非法取值不得触发迁移 / 覆盖")
        ok, err = config_module.save_config({"username": "u", "password": "Plain", "secret_store": "keyfie"})
        self.assertFalse(ok)
        self.assertIn("配置未保存", err)
        self.assertEqual(self.raw(), before)

    def test_plaintext_migrates_to_keyfile(self):
        self.write_raw(json.dumps({"username": "u", "password": "Plain&123", "amap_key": "K1", "secret_store": "keyfile"}))
        loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "Plain&123")
        self.assertIn("keyfile:", self.raw())
        self.assertNotIn("Plain&123", self.raw())
        self.assertTrue(any("迁移为 keyfile" in str(c.args[0]) for c in self.log_mock.call_args_list))
        again, err = config_module.load_config_ex()
        self.assertEqual(again["password"], "Plain&123")

    def test_dpapi_cipher_migrates_to_keyfile_when_store_changes(self):
        dpapi_value = "dpapi:" + __import__("base64").b64encode(b"FAKE\x00Dp&123").decode()
        self.write_raw(json.dumps({"username": "u", "password": dpapi_value, "secret_store": "keyfile"}))
        with mock.patch.object(secrets, "_call", side_effect=fake_dpapi.fake_call):
            loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "Dp&123")
        raw = self.raw()
        self.assertNotIn("dpapi:", raw, "切换方案后应重新加密为当前方案")
        self.assertIn("keyfile:", raw)
        with mock.patch.object(secrets, "_call", side_effect=AssertionError("迁移后不应再调用 DPAPI")):
            again, err = config_module.load_config_ex()
        self.assertEqual((again["password"], err), ("Dp&123", ""))

    def test_gui_form_save_keeps_keyfile_store(self):
        cfg = logic.build_form_config(self.CFG, {
            "username": "u", "password": "Form&123", "schoolid": "", "planId": "",
            "clockin_type_default": "0", "remark": "", "pictureAry": "", "address": "a",
            "location": "118.370000,24.983000", "amap_key": "",
        })
        self.assertEqual(cfg["secret_store"], "keyfile", "界面保存不得丢掉 secret_store")
        ok, err = config_module.save_config(cfg)
        self.assertTrue(ok, err)
        self.assertIn("keyfile:", self.raw())


class DpapiRefusesPlaintextOn87Test(IsolatedConfigMixin, unittest.TestCase):
    """默认 dpapi 方案：遇错误 87 必须拒绝保存，不回退明文，并给出含 87 与 keyfile 提示的可读错误。"""

    use_fake_dpapi = False
    CFG = {"username": "u", "password": "Plain&123", "address": "a", "location": "113.1,34.2"}

    def _error87(self):
        return mock.patch.object(secrets, "_call", side_effect=secrets.SecretDecryptError(
            f"CryptProtectData 失败（{secrets.DPAPI_87_HINT}）"))

    def test_default_store_is_dpapi(self):
        self.assertEqual(config_module.DEFAULT_CONFIG["secret_store"], "dpapi")
        self.assertEqual(secrets.normalize_secret_store(None), "dpapi")
        self.assertEqual(secrets.normalize_secret_store(" KEYFILE "), "keyfile")
        self.assertNotIn("secret_store", json.dumps(self.CFG))

    def test_save_refuses_plaintext_when_dpapi_returns_87(self):
        with self._error87():
            ok, err = config_module.save_config(self.CFG)
        self.assertFalse(ok)
        self.assertIn("加密 password 失败", err)
        self.assertIn("87", err)
        self.assertIn("secret_store", err)
        self.assertIn("配置未保存", err)
        self.assertFalse(os.path.exists(self.cfg_path), "加密失败不得写出明文配置")
        self.assertNotIn("Plain&123", err)

    def test_load_keeps_plaintext_and_warns_instead_of_migrating(self):
        self.write_raw(json.dumps({"username": "u", "password": "Plain&123"}))
        with self._error87():
            loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "", "已有明文配置仍可运行")
        self.assertEqual(loaded["password"], "Plain&123")
        with open(self.cfg_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["password"], "Plain&123", "迁移失败不得破坏原文件")
        self.assertIn("迁移失败", self.log_mock.call_args.args[0])
        self.assertEqual(self.log_mock.call_args.args[1], "WARNING")
        self.assertNotIn("Plain&123", self.log_mock.call_args.args[0])


class DpapiRealRoundTripTest(IsolatedConfigMixin, unittest.TestCase):
    """真实 crypt32 往返：当前进程无法调用 DPAPI 时 skip（例如安全软件挂钩 python.exe），不算失败。"""

    use_fake_dpapi = False

    def test_real_dpapi_protect_unprotect_and_config_round_trip(self):
        try:
            probe = secrets.protect_secret("probe")
        except secrets.SecretDecryptError as exc:
            self.skipTest(f"当前进程无法调用 CryptProtectData（{exc}），请在普通 PowerShell 中复测本用例")
        self.assertTrue(probe.startswith("dpapi:"))
        ok, err = config_module.save_config({"username": "u", "password": "Real&123", "location": "1,1"})
        self.assertTrue(ok, err)
        loaded, err = config_module.load_config_ex()
        self.assertEqual(err, "")
        self.assertEqual(loaded["password"], "Real&123")
        # 密文必须与当前账户绑定：篡改一个字节后应解密失败并给出可读错误
        bad = probe[:-8] + ("A" * 8)
        value, err = secrets.unprotect_secret(bad, "password")
        self.assertEqual(value, "")
        self.assertIn("无法解密", err)


class NonJsonResponseTest(unittest.TestCase):
    class HtmlResp:
        url = ""
        status_code = 200
        text = "<html>login</html>"

        def json(self):
            raise ValueError("Expecting value")

        def __init__(self, url):
            self.url = url

    class HtmlSession:
        def __init__(self):
            self.urls = []

        def get(self, url, **kw):
            self.urls.append(url)
            return NonJsonResponseTest.HtmlResp(url)

    def test_fetch_plans_returns_none_on_html(self):
        logs = []
        self.assertIsNone(fetch_plans(self.HtmlSession(), logs.append))
        self.assertTrue(any("非 JSON" in m for m in logs))

    def test_diagnostics_items_report_non_json(self):
        s = self.HtmlSession()
        with mock.patch("core.diagnostics._get_first_plan_id", return_value="30001"):
            results = (diagnostics.check_my_plan_list(s), diagnostics.check_clockin_config(s),
                       diagnostics.check_today_record(s))
        for result in results:
            self.assertFalse(result.ok)
            self.assertIn("不是有效 JSON", result.message)
        self.assertTrue(all("myPlanList" not in r.name for r in results))


class UnsignSemanticsTest(unittest.TestCase):
    class DateSession:
        def __init__(self, body):
            self.body = body

        def get(self, url, **kw):
            body = self.body
            resp = mock.Mock()
            resp.url = url
            resp.json.return_value = body
            return resp

    def test_exact_match_only(self):
        st = today_clockin_status(self.DateSession({"result": 1, "errorMsg": "未签到"}), "1")
        self.assertTrue(st.ok)
        self.assertFalse(st.signed_type0)
        st = today_clockin_status(self.DateSession({"result": 1, "errorMsg": "计划未签到"}), "1")
        self.assertFalse(st.ok, "含'未签到'的其它错误不能被当成可打卡")
        st = today_clockin_status(self.DateSession({"result": 1, "errorMsg": "今日未签到"}), "1")
        self.assertTrue(st.ok)

    def test_unsign_is_logged_as_warning(self):
        calls = []

        def log_with_level(msg, level="INFO"):
            calls.append((msg, level))

        today_clockin_status(self.DateSession({"result": 1, "errorMsg": "未签到"}), "1", log_with_level)
        self.assertTrue(any("未签到" in m and level == "WARNING" for m, level in calls))
        # 单参回调（Qt 信号 / CLI）仍可用
        single = []
        today_clockin_status(self.DateSession({"result": 1, "errorMsg": "未签到"}), "1", single.append)
        self.assertTrue(any("未签到" in m for m in single))

    def test_diagnostics_today_record_marks_warning(self):
        s = self.DateSession({"result": 1, "errorMsg": "未签到"})
        with mock.patch("core.diagnostics._get_first_plan_id", return_value="30001"):
            result = diagnostics.check_today_record(s)
        self.assertTrue(result.ok)
        self.assertTrue(result.warning)
        with mock.patch("core.diagnostics._get_first_plan_id", return_value="30001"):
            bad = diagnostics.check_today_record(self.DateSession({"result": 1, "errorMsg": "计划未签到"}))
        self.assertFalse(bad.ok)


class SilentMainGuardTest(unittest.TestCase):
    CFG = {"username": "13800000000", "password": "SECRET", "schoolid": "", "address": "a", "location": "1,1"}

    def _run(self, config_error="", config=None, raise_in=None):
        import silent_main
        patches = [
            mock.patch.object(sys, "argv", ["silent_main.py", "--type", "0"]),
            mock.patch("silent_main.load_config_ex", return_value=(dict(config or self.CFG), config_error)),
            mock.patch("silent_main.check_writable", return_value=(True, "")),
            mock.patch("silent_main.random.randint", return_value=0),
            mock.patch("silent_main.login"),
            mock.patch("silent_main.clockin_main"),
            mock.patch("silent_main.log_message"),
            mock.patch("silent_main._write_last_error"),
            mock.patch("silent_main._notify_failure"),
        ]
        if raise_in:
            patches.append(mock.patch("silent_main.ensure_dirs", side_effect=raise_in))
        else:
            patches.append(mock.patch("silent_main.ensure_dirs", return_value=(True, "")))
        mocks = [p.start() for p in patches]
        try:
            code = silent_main.main()
        finally:
            for p in patches:
                p.stop()
        login_mock, clockin_mock, log_mock, last_err, notify = mocks[4:9]
        texts = [c.args[0] for c in last_err.call_args_list] + [c.args[0] for c in notify.call_args_list]
        return code, login_mock, clockin_mock, texts

    def test_unexpected_exception_is_caught_and_reported(self):
        code, login_mock, _, texts = self._run(raise_in=RuntimeError("boom in diagnostics"))
        self.assertEqual(code, 1)
        login_mock.assert_not_called()
        self.assertTrue(any("RuntimeError" in t and "boom" in t for t in texts))
        self.assertNotIn("SECRET", "".join(texts))

    def test_invalid_location_blocks_before_any_request(self):
        code, login_mock, clockin_mock, texts = self._run(config=self.CFG | {"location": "abc"})
        self.assertEqual(code, 2)
        login_mock.assert_not_called()
        clockin_mock.assert_not_called()
        self.assertTrue(any("经纬度" in t for t in texts))

    def test_undecryptable_config_blocks_with_readable_message(self):
        code, login_mock, _, texts = self._run(config_error="无法解密配置中的 password（跨账户），请重新填写并保存",
                                              config=self.CFG | {"password": ""})
        self.assertEqual(code, 2)
        login_mock.assert_not_called()
        self.assertTrue(any("重新填写并保存" in t for t in texts))

    def test_normalize_location_is_shared_with_gui(self):
        self.assertIs(logic.normalize_location, config_module.normalize_location)
        self.assertEqual(config_module.normalize_location("118.37，24.983"), "118.370000,24.983000")
        with self.assertRaises(ValueError):
            config_module.normalize_location("190,30")

    def test_uses_clockin_type_default_when_cli_flag_omitted(self):
        import silent_main
        fake_auth = mock.Mock(ok=True, session=object(), error_msg="")
        fake_res = mock.Mock(already_done=False, success=True, api_version="new", message="ok", unconfirmed=False)
        with mock.patch.object(sys, "argv", ["silent_main.py"]), \
                mock.patch("silent_main.load_config_ex", return_value=(self.CFG | {"clockin_type_default": "1"}, "")), \
                mock.patch("silent_main.ensure_dirs", return_value=(True, "")), \
                mock.patch("silent_main.check_writable", return_value=(True, "")), \
                mock.patch("silent_main.random.randint", return_value=0), \
                mock.patch("silent_main.login", return_value=fake_auth), \
                mock.patch("silent_main.clockin_main", return_value=fake_res) as m_clockin, \
                mock.patch("silent_main.log_message") as m_log, \
                mock.patch("silent_main._write_last_error"), \
                mock.patch("silent_main._notify_failure"):
            code = silent_main.main()
            self.assertEqual(code, 0)
            self.assertEqual(m_clockin.call_args.args[1], "1")
            # 确认传递给 clockin_main 的 on_log 会脱敏密码
            m_log.reset_mock()
            on_log = m_clockin.call_args.kwargs["on_log"]
            on_log("server echoed SECRET here", "WARNING")
            logged = m_log.call_args.args[0]
            self.assertNotIn("SECRET", logged)
            self.assertIn("***", logged)
            self.assertEqual(m_log.call_args.args[1], "WARNING")

    def test_invalid_clockin_type_default_fails_before_login(self):
        import silent_main
        with mock.patch.object(sys, "argv", ["silent_main.py"]), \
                mock.patch("silent_main.load_config_ex", return_value=(self.CFG | {"clockin_type_default": "9"}, "")), \
                mock.patch("silent_main.ensure_dirs", return_value=(True, "")), \
                mock.patch("silent_main.check_writable", return_value=(True, "")), \
                mock.patch("silent_main.login") as m_login, \
                mock.patch("silent_main.log_message"), \
                mock.patch("silent_main._write_last_error"), \
                mock.patch("silent_main._notify_failure") as m_notify:
            code = silent_main.main()
        self.assertEqual(code, 2)
        m_login.assert_not_called()
        self.assertIn("clockin_type_default", m_notify.call_args.args[0])

    def test_dir_check_failure_notifies_user(self):
        import silent_main
        with mock.patch.object(sys, "argv", ["silent_main.py", "--type", "0"]), \
                mock.patch("silent_main.ensure_dirs", return_value=(False, "access denied")), \
                mock.patch("silent_main.log_message"), \
                mock.patch("silent_main._write_last_error"), \
                mock.patch("silent_main._notify_failure") as m_notify, \
                mock.patch("builtins.print"):
            code = silent_main.main()
        self.assertEqual(code, 2)
        m_notify.assert_called_once()
        self.assertIn("目录创建失败", m_notify.call_args.args[0])

        with mock.patch.object(sys, "argv", ["silent_main.py", "--type", "0"]), \
                mock.patch("silent_main.ensure_dirs", return_value=(True, "")), \
                mock.patch("silent_main.check_writable", return_value=(False, "软件目录不可写")), \
                mock.patch("silent_main.log_message"), \
                mock.patch("silent_main._write_last_error"), \
                mock.patch("silent_main._notify_failure") as m_notify, \
                mock.patch("builtins.print"):
            code = silent_main.main()
        self.assertEqual(code, 2)
        m_notify.assert_called_once()
        self.assertIn("不可写", m_notify.call_args.args[0])


class CheckinLockTest(IsolatedConfigMixin, unittest.TestCase):
    CFG = {"address": "测试地址", "location": "113.264,23.129", "remark": ""}

    def test_second_acquire_is_rejected_until_released(self):
        logs = []
        with lock_module.acquire_checkin_lock(logs.append):
            self.assertTrue(os.path.exists(lock_module.CHECKIN_LOCK_PATH))
            with self.assertRaises(lock_module.CheckinLockError) as ctx:
                with lock_module.acquire_checkin_lock():
                    pass
            self.assertIn("另一进程正在打卡", str(ctx.exception))
        self.assertFalse(os.path.exists(lock_module.CHECKIN_LOCK_PATH), "释放后锁文件必须删除")

    def test_stale_lock_is_cleaned_and_reacquired(self):
        path = lock_module.CHECKIN_LOCK_PATH
        with open(path, "w") as f:
            f.write('{"pid": 0}')
        import time
        old = time.time() - lock_module.STALE_SECONDS - 60
        os.utime(path, (old, old))
        logs = []
        with lock_module.acquire_checkin_lock(logs.append):
            self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(path))
        self.assertTrue(any("过期" in m for m in logs))

    def test_lock_create_failure_is_fail_closed(self):
        with mock.patch("core.lock.os.open", side_effect=PermissionError("denied")):
            with self.assertRaises(lock_module.CheckinLockError) as ctx:
                with lock_module.acquire_checkin_lock():
                    pass
        self.assertIn("无法创建打卡锁", str(ctx.exception))

    def _routing_session(self, *args, **kwargs):
        try:
            from tests.test_idempotent_and_400 import RoutingSession  # python -m unittest discover -s tests
        except ImportError:
            from test_idempotent_and_400 import RoutingSession  # 以 tests/ 为顶层目录运行时
        return RoutingSession(*args, **kwargs)

    def test_clockin_main_skips_submit_when_other_process_holds_lock(self):
        with lock_module.acquire_checkin_lock():
            s = self._routing_session({"result": 1, "errorMsg": "未签到", "data": None}, [{"result": 0}])
            result = clockin_main(s, "0", self.CFG)
        self.assertFalse(result.success)
        self.assertIn("另一进程正在打卡", result.message)
        self.assertEqual(s.posts, [], "取不到锁时绝不能发出提交请求")

    def test_lock_released_after_normal_run(self):
        s = self._routing_session({"result": 1, "errorMsg": "未签到", "data": None}, [{"result": 0}])
        result = clockin_main(s, "0", self.CFG)
        self.assertTrue(result.success)
        self.assertEqual(len(s.posts), 1)
        self.assertFalse(os.path.exists(lock_module.CHECKIN_LOCK_PATH))


if __name__ == "__main__":
    unittest.main()
