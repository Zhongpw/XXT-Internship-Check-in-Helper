"""
提交结果判定与回退链路的离线测试（不访问网络）。

运行: python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.clockin import (  # noqa: E402
    SUBMIT_FAILED, SUBMIT_SUCCESS, SUBMIT_UNCONFIRMED,
    clockin_main, judge_submit_response,
)

# clockin_main 会在 BASE_DIR/logs 下取打卡互斥锁；测试期间指向临时目录，不碰真实日志目录
_lock_tmp = None
_lock_patcher = None


def setUpModule():
    global _lock_tmp, _lock_patcher, _clone_patcher
    import tempfile
    from core import lock as lock_module
    _lock_tmp = tempfile.TemporaryDirectory()
    _lock_patcher = mock.patch.object(lock_module, "CHECKIN_LOCK_PATH", os.path.join(_lock_tmp.name, "checkin.lock"))
    _lock_patcher.start()
    # 旧版 2 的克隆 session 直接返回假 session 本身（本文件只验证路由，不触网）
    _clone_patcher = mock.patch("core.clockin._clone_session", side_effect=lambda session: session)
    _clone_patcher.start()


def tearDownModule():
    _clone_patcher.stop()
    _lock_patcher.stop()
    _lock_tmp.cleanup()


class FakeResponse:
    def __init__(self, url, status_code=200, text="", json_data=None):
        self.url = url
        self.status_code = status_code
        self.text = text
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("No JSON object could be decoded")
        return self._json


def _json(url, data):
    import json
    return FakeResponse(url, 200, json.dumps(data, ensure_ascii=False), data)


class FakeSession:
    """按 URL 片段路由的假 session。新版提交接口的返回由 submit_responses 依次提供。"""

    def __init__(self, submit_responses):
        self.submit_responses = list(submit_responses)
        self.requested = []
        self.submit_posts = []

    def get(self, url, **kwargs):
        self.requested.append(("GET", url))
        if "planUser/myPlanList" in url:
            return _json(url, {"result": 0, "data": [{
                "planId": "1", "id": "2", "fid": "3", "planName": "测试实习",
                "planStatus": 1, "sxStatus": 1,
            }]})
        if "planUser/getDataById" in url:
            return _json(url, {"result": 0, "data": {"userPeriods": []}})
        if "internship/dgsxpc/" in url:
            return _json(url, {"result": 0, "data": {"isontimesign": True, "offset": 2000}})
        if "clockin-user/get/stu/" in url:
            return _json(url, {"result": 0, "data": {
                "cxid": "9", "id": "8", "recruitId": "7", "pcid": "6", "pcmajorid": "5",
            }})
        if "form/mobile/signIndex" in url:
            return FakeResponse(url, 200, "您还没有被分配实习计划。")
        if "base/cacheUserOrg" in url:
            return _json(url, {"site": []})
        if "clockin-user/app/stu-clockin/" in url:
            # 打卡页面：内联 salt / addrId（虚构值），新版提交必需
            return FakeResponse(url, 200, CLOCKIN_PAGE)
        raise AssertionError(f"未预期的 GET: {url}")

    def post(self, url, **kwargs):
        self.requested.append(("POST", url))
        if "stu/addclockinOnceInDay-remark" in url:
            self.remark_posts = getattr(self, "remark_posts", 0) + 1
            return _json(url, {"result": 0, "data": None})
        if "stu/addclockin" in url:
            self.submit_posts.append(url)
            resp = self.submit_responses.pop(0)
            resp.url = url
            return resp
        return _json(url, {"result": 1, "errorMsg": "unexpected"})

    def was_requested(self, fragment):
        return any(fragment in url for _, url in self.requested)


CONFIG = {"address": "测试地址", "location": "113.1,34.1"}

# 打卡页面夹具（虚构值）：字段结构照抄真实页面内联的 Vue 数据对象
CLOCKIN_PAGE = """
<script>
var stuClockin = new Vue({ el: '#stu-clockin', data() { return {
  mustInRangeSign: false,
  addrId: 9001,
  currentFaceId: '', mockData: '',
  salt: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  location: "113.1000,34.1000",
  workAddress: "\\u6D4B\\u8BD5\\u5E02",
  dbRecruitAddressList: [{"id":9001,"fid":3,"signOutLocation":"113.1000,34.1000","signOutAddress":"\\u6D4B\\u8BD5\\u5730\\u5740","recruitId":7,"formUserId":0,"workStart":"07:20","myData":true,"workEnd":"23:59","address":"\\u6D4B\\u8BD5\\u5730\\u5740","location":"113.1000,34.1000","offset":0,"pcid":0,"pcmajorid":0,"updatestatus":2,"isworktime":0,"scheduleType":0,"createdUser":9}],
}}}})
</script>
"""


class JudgeSubmitResponseTest(unittest.TestCase):
    def test_cases(self):
        cases = [
            (_json("u", {"result": 0, "data": {}}), SUBMIT_SUCCESS),
            (_json("u", {"result": "0", "errorMsg": ""}), SUBMIT_SUCCESS),
            (_json("u", {"result": 1, "errorMsg": "不在签到范围"}), SUBMIT_FAILED),
            (_json("u", {"result": 1}), SUBMIT_UNCONFIRMED),
            (_json("u", {"result": 0, "errorMsg": "异常"}), SUBMIT_UNCONFIRMED),
            (_json("u", {"success": True}), SUBMIT_UNCONFIRMED),
            (FakeResponse("u", 200, "<html>login</html>"), SUBMIT_UNCONFIRMED),
            (FakeResponse("u", 200, ""), SUBMIT_UNCONFIRMED),
            (FakeResponse("u", 400, '{"errorMsg": "bad"}'), SUBMIT_FAILED),
            (FakeResponse("u", 403, "forbidden"), SUBMIT_FAILED),
            (FakeResponse("u", 500, "server error"), SUBMIT_UNCONFIRMED),
            (FakeResponse("u", 502, "bad gateway"), SUBMIT_UNCONFIRMED),
            (FakeResponse("u", 504, "gateway timeout"), SUBMIT_UNCONFIRMED),
        ]
        for resp, expected in cases:
            with self.subTest(text=resp.text, status=resp.status_code):
                verdict, reason = judge_submit_response(resp)
                self.assertEqual(verdict, expected)
                self.assertIsInstance(reason, str)


class FallbackChainTest(unittest.TestCase):
    def test_business_failure_falls_back_only_when_opted_in(self):
        # legacy_fallback 默认关闭；显式开启后新版业务失败才回退旧版 1/2 并汇总原因
        session = FakeSession([_json("u", {"result": 1, "errorMsg": "不在签到范围"})])
        result = clockin_main(session, "0", CONFIG | {"legacy_fallback": True})
        self.assertFalse(result.success)
        self.assertFalse(result.unconfirmed)
        for tag in ("新版", "旧版1", "旧版2"):
            self.assertIn(tag, result.message)
        self.assertIn("不在签到范围", result.message)
        self.assertTrue(session.was_requested("form/mobile/signIndex"))
        self.assertTrue(session.was_requested("base/cacheUserOrg"))
        self.assertEqual(len(session.submit_posts), 1)

    def test_business_failure_does_not_fall_back_by_default(self):
        session = FakeSession([_json("u", {"result": 1, "errorMsg": "不在签到范围"})])
        result = clockin_main(session, "0", CONFIG)
        self.assertFalse(result.success)
        self.assertIn("新版", result.message)
        self.assertNotIn("旧版1", result.message)
        self.assertFalse(session.was_requested("form/mobile/signIndex"))
        self.assertFalse(session.was_requested("base/cacheUserOrg"))
        self.assertEqual(len(session.submit_posts), 1)

    def test_unrecognized_response_is_unconfirmed_and_does_not_fall_back(self):
        session = FakeSession([FakeResponse("u", 200, "<html>ok?</html>")])
        result = clockin_main(session, "0", CONFIG)
        self.assertFalse(result.success)
        self.assertTrue(result.unconfirmed)
        self.assertIn("无法确认", result.message)
        self.assertFalse(session.was_requested("form/mobile/signIndex"))
        self.assertEqual(len(session.submit_posts), 1)

    def test_confirmed_success_stops_chain(self):
        session = FakeSession([_json("u", {"result": 0})])
        result = clockin_main(session, "0", CONFIG)
        self.assertTrue(result.success)
        self.assertFalse(result.unconfirmed)
        self.assertEqual(result.api_version, "new")
        self.assertFalse(session.was_requested("form/mobile/signIndex"))

    def test_http_5xx_is_unconfirmed_and_does_not_fall_back(self):
        session = FakeSession([FakeResponse("u", 502, "bad gateway")])
        result = clockin_main(session, "0", CONFIG | {"legacy_fallback": True})
        self.assertFalse(result.success)
        self.assertTrue(result.unconfirmed)
        self.assertIn("502", result.message)
        self.assertFalse(session.was_requested("form/mobile/signIndex"))
        self.assertFalse(session.was_requested("base/cacheUserOrg"))
        self.assertEqual(len(session.submit_posts), 1)


if __name__ == "__main__":
    unittest.main()
