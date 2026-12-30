"""
P1 收尾：日志隐私收敛、图片上传统一走 core/net.py、高德请求留痕、last_error.txt 过期清理（全部离线）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from core import amap
from core import clockin
from core import logging as logging_module
from core import net
from gui import logic

try:
    from tests.test_idempotent_and_400 import RoutingSession
except ImportError:  # 以 tests/ 为顶层目录运行时
    from test_idempotent_and_400 import RoutingSession


class RetriesGuardTest(unittest.TestCase):
    def test_retries_below_one_is_rejected_instead_of_raise_none(self):
        fn = mock.Mock()
        for bad in (0, -1):
            with self.subTest(retries=bad), self.assertRaises(ValueError) as ctx:
                net.request_with_retry(fn, "https://example.invalid/", retries=bad)
            self.assertIn("retries", str(ctx.exception))
        fn.assert_not_called()

    def test_retries_one_calls_once(self):
        fn = mock.Mock(return_value="OK")
        self.assertEqual(net.request_with_retry(fn, "https://example.invalid/", retries=1), "OK")
        self.assertEqual(fn.call_count, 1)


class UploadThroughNetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.img = os.path.join(self.tmp.name, "photo.jpg")
        with open(self.img, "wb") as f:
            f.write(b"\xff\xd8\xffdummy")

    def test_post_file_no_retry_passes_no_retry_and_upload_timeout(self):
        sess = mock.Mock()
        with mock.patch.object(net, "request_with_retry", return_value="RESP") as rwr:
            self.assertEqual(net.post_file_no_retry(sess, "https://example.invalid/up", self.img), "RESP")
        fn, url = rwr.call_args.args[:2]
        self.assertIs(fn, sess.post)
        self.assertEqual(url, "https://example.invalid/up")
        kw = rwr.call_args.kwargs
        self.assertFalse(kw["retry_on_timeout"], "上传是写操作，不得自动重试")
        self.assertEqual(kw["timeout"], (5, 30))
        self.assertIn("file", kw["files"])
        self.assertEqual(kw["headers"]["User-Agent"], net.USER_AGENT)

    def test_timeout_is_not_retried_for_upload(self):
        sess = mock.Mock()
        sess.post.side_effect = requests.exceptions.ReadTimeout("slow")
        with mock.patch.object(net.time, "sleep") as sleeper:
            with self.assertRaises(requests.exceptions.Timeout):
                net.post_file_no_retry(sess, "https://example.invalid/up", self.img)
        self.assertEqual(sess.post.call_count, 1, "超时后不得再次上传")
        sleeper.assert_not_called()

    def test_gui_job_uses_net_wrapper(self):
        fake_sess = mock.Mock()
        ok_resp = mock.Mock()
        ok_resp.url = logic.IMAGE_UPLOAD_URL
        ok_resp.json.return_value = {"result": 0, "data": {"objectid": "OBJ-1"}}
        fake_sess.post.return_value = ok_resp
        login = mock.Mock(return_value=mock.Mock(ok=True, session=fake_sess, error_msg=""))
        with mock.patch.object(logic, "post_file_no_retry", wraps=net.post_file_no_retry) as wrapper:
            oid = logic.run_upload_picture_job("u", "pw", "", self.img, lambda _m: None, login_fn=login)
        self.assertEqual(oid, "OBJ-1")
        wrapper.assert_called_once()
        self.assertEqual(wrapper.call_args.args[1], logic.IMAGE_UPLOAD_URL)

    def test_gui_job_network_error_is_readable_and_typed_only(self):
        login = mock.Mock(return_value=mock.Mock(ok=True, session=mock.Mock(), error_msg=""))
        with mock.patch.object(logic, "post_file_no_retry",
                               side_effect=requests.exceptions.ConnectionError("https://user:pw@host/?x")):
            with self.assertRaises(RuntimeError) as ctx:
                logic.run_upload_picture_job("u", "pw", "", self.img, lambda _m: None, login_fn=login)
        self.assertIn("ConnectionError", str(ctx.exception))
        self.assertNotIn("pw@host", str(ctx.exception), "异常原文（可能含 URL）不得外泄")


class AmapLoggingTest(unittest.TestCase):
    KEY = "AMAP-SECRET-KEY-123"

    def test_request_failure_logs_warning_without_key_and_returns_empty(self):
        logs = []
        with mock.patch.object(amap, "request_with_retry",
                               side_effect=requests.exceptions.Timeout(f"GET {amap.POI_SEARCH_URL}?key={self.KEY}")), \
                mock.patch.object(amap, "log_message", side_effect=lambda m, lvl="INFO": logs.append((m, lvl))):
            self.assertEqual(amap.search_location("大厦", self.KEY, "郑州"), [])
            self.assertIsNone(amap.regeocode(113.1, 34.2, self.KEY))
        self.assertEqual(len(logs), 2)
        for msg, level in logs:
            self.assertEqual(level, "WARNING")
            self.assertIn("Timeout", msg)
            self.assertNotIn(self.KEY, msg)
            self.assertNotIn("key=", msg)
        self.assertIn("POI 搜索", logs[0][0])
        self.assertIn("逆地理编码", logs[1][0])

    def test_requests_go_through_make_session_with_timeout_injected(self):
        resp = mock.Mock()
        resp.json.return_value = {"status": "0", "info": "INVALID_USER_KEY"}
        session = mock.Mock()
        session.get.return_value = resp
        with mock.patch.object(amap, "make_session", return_value=session) as mk, \
                mock.patch.object(amap, "log_message"):
            self.assertEqual(amap.search_location("大厦", self.KEY), [])
        mk.assert_called_once()
        self.assertEqual(session.get.call_count, 1)
        self.assertEqual(session.get.call_args.kwargs["timeout"], net.TIMEOUT)
        self.assertEqual(session.get.call_args.args[0], amap.POI_SEARCH_URL)
        self.assertEqual(session.get.call_args.kwargs["params"]["key"], self.KEY)

    def test_non_object_json_logs_warning(self):
        resp = mock.Mock()
        resp.json.return_value = [1, 2, 3]
        session = mock.Mock()
        session.get.return_value = resp
        with mock.patch.object(amap, "make_session", return_value=session), \
                mock.patch.object(amap, "log_message") as log:
            self.assertIsNone(amap.regeocode(1.0, 1.0, self.KEY))
        log.assert_called_once()
        self.assertEqual(log.call_args.args[1], "WARNING")
        self.assertIn("不是 JSON 对象", log.call_args.args[0])


class LastErrorCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(logging_module, "LOG_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _touch(self, name, age_days):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("x")
        ts = time.time() - age_days * 86400
        os.utime(path, (ts, ts))
        return path

    def test_old_last_error_and_logs_removed_fresh_kept(self):
        old_err = self._touch("last_error.txt", 31)
        old_log = self._touch("checkin_2026-11-01.log", 40)
        new_err = self._touch("last_error_v2.txt", 31)  # 仅清理固定文件名，不碰其它文件
        fresh_log = self._touch("checkin_today.log", 1)
        other = self._touch("notes.txt", 50)
        logging_module._cleanup_old_logs(30)
        self.assertFalse(os.path.exists(old_err))
        self.assertFalse(os.path.exists(old_log))
        self.assertTrue(os.path.exists(new_err))
        self.assertTrue(os.path.exists(fresh_log))
        self.assertTrue(os.path.exists(other))

    def test_locked_file_is_skipped_and_others_still_removed(self):
        locked = self._touch("last_error.txt", 31)
        other = self._touch("checkin_2026-11-01.log", 31)
        real_remove = os.remove

        def remove(path, *a, **kw):
            if os.path.normcase(path) == os.path.normcase(locked):
                raise PermissionError(13, "being used by another process")
            return real_remove(path, *a, **kw)

        with mock.patch.object(logging_module.os, "remove", side_effect=remove):
            logging_module._cleanup_old_logs(30)  # 不抛异常
        self.assertTrue(os.path.exists(locked), "被占用的文件跳过，不中断清理")
        self.assertFalse(os.path.exists(other))
        logging_module._cleanup_old_logs(30)
        self.assertFalse(os.path.exists(locked), "占用解除后下次清理应删除")


class SubmitLogPrivacyTest(unittest.TestCase):
    CFG = {"address": "测试路 1 号", "location": "113.264,23.129", "remark": ""}

    def setUp(self):
        from core import lock as lock_module
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(lock_module, "CHECKIN_LOCK_PATH", os.path.join(tmp.name, "checkin.lock"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_submit_summary_keeps_only_result_and_errormsg(self):
        body = {"result": 1, "errorMsg": "未签到", "data": {"address": "测试路 1 号", "location": "113.264,23.129"}}
        # data 只记键名，不记可能含个人信息的明文
        self.assertEqual(clockin._submit_summary(json.dumps(body, ensure_ascii=False)),
                         "result=1，errorMsg='未签到'，data=dict(address, location)")
        self.assertEqual(clockin._submit_summary('{"result": 0}'), "result=0")
        self.assertEqual(clockin._submit_summary("<html>login</html>"), "非 JSON：'<html>login</html>'")
        self.assertEqual(clockin._submit_summary("[1]"), "JSON list")

    def test_submit_summary_includes_server_error_and_status_fields(self):
        # 真实 HTTP 400 响应：{"result":0,"error":"Bad Request","status":400,"errorMsg":"无权限"}
        body = {"result": 0, "error": "Bad Request", "status": 400, "errorMsg": "无权限", "data": {"address": "不应出现"}}
        summary = clockin._submit_summary(json.dumps(body, ensure_ascii=False))
        self.assertEqual(summary, "result=0，errorMsg='无权限'，error='Bad Request'，status=400，data=dict(address)")

    def test_submit_diagnostics_mask_path_id_and_sensitive_fields(self):
        url = "https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay/123456789"
        self.assertEqual(clockin._mask_path_id(url), "https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay/***6789")
        self.assertEqual(clockin._mask_path_id("https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay/12"),
                         "https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay/***")
        summary = clockin._payload_summary({
            "id": "", "type": "0", "recruitId": "2000001", "pcmajorid": "", "allowOffset": 2000,
            "address": "福建省泉州市某街道某小区 1 号", "geolocation": "118.370000,24.983000", "remark": "", "images": "",
        })
        self.assertIn("id=空", summary)
        self.assertIn("pcmajorid=空", summary)
        self.assertIn("type='0'", summary)
        self.assertIn("allowOffset=2000", summary)
        self.assertIn("address=<len=16>", summary)
        self.assertIn("geolocation=<len=20>", summary)
        self.assertIn("remark=空", summary)
        self.assertNotIn("118.370000", summary)
        self.assertNotIn("泉州市", summary)

    def test_clockin_logs_never_contain_address_location_or_full_uid(self):
        logs = []
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [{"result": 0}])
        result = clockin.clockin_main(s, "0", self.CFG, logs.append)
        self.assertTrue(result.success)
        text = "\n".join(logs)
        self.assertIn("提交返回", text)
        # 可观测性：提交目标路径（cxid 掩码）、字段摘要（敏感字段只记长度）、Cookie 名称
        self.assertIn("POST https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay/***6789", text)
        self.assertIn("isontimesign=False", text)
        self.assertIn("address=<len=", text)
        self.assertIn("Cookie 名称：", text)
        self.assertNotIn(self.CFG["address"], text)
        self.assertNotIn(self.CFG["location"], text)
        self.assertNotIn(s.user_uid, text, "cxid（学生 uid）只能以掩码出现")
        self.assertIn("***6789", text)

    def test_submit_network_exception_does_not_leak_cxid(self):
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [])
        def boom(url, **kw):
            raise requests.exceptions.ReadTimeout(f"POST {url} timed out")
        s.post = boom
        result = clockin.clockin_main(s, "0", self.CFG, lambda _m: None)
        self.assertFalse(result.success)
        self.assertTrue(result.unconfirmed)
        self.assertIn("ReadTimeout", result.message)
        self.assertNotIn(s.user_uid, result.message, "异常原文中的完整 URL（含 cxid）不得外泄")


if __name__ == "__main__":
    unittest.main()
