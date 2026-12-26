"""
针对真实运行日志暴露问题的离线回归测试（不访问网络）：
  1. HTTP 400 非 2xx 也要解析出 body 中的 errorMsg（“无权限”）
  2. 上班已打卡（sclockinStatus=1 / sclockinTime 非空）再点上班打卡 → 直接提示已打卡时间，0 个 POST
  3. 今日未打卡（接口返回 errorMsg=未签到）不再被当成失败提前中断，能从配置接口补齐 cxid 继续组包
  4. HTTP 400 业务拒绝不回退旧版；POST 网络异常标记 unconfirmed 不回退
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from core.clockin import (
    SUBMIT_FAILED,
    clockin_main,
    judge_submit_response,
    today_clockin_status,
)

REAL_400_BODY = {"result": 0, "error": "Bad Request", "status": 400, "errorMsg": "无权限"}

# 虚构测试夹具（仅保留真实响应的字段结构，所有 ID/坐标/时间均为虚构值）
SIGNED_RECORD = {
    "id": 700000001, "recruitId": 2000001, "cxid": 123456789, "fid": 100,
    "sclockinStatus": 1, "eclockinStatus": 0, "pcid": 30001, "pcmajorid": None,
    "sclockinTime": "2026-12-27 08:30:15", "eclockinTime": None,
}


class FakeResp:
    def __init__(self, url, status_code=200, data=None, text=None):
        self.url = url
        self.status_code = status_code
        self._data = data
        self.text = text if text is not None else json.dumps(data, ensure_ascii=False)

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


class RoutingSession:
    """记录所有请求并按 URL 路由；date_body / post_responses 可定制。"""

    def __init__(self, date_body, post_items):
        self.date_body = date_body
        self.post_items = list(post_items)
        self.gets, self.posts = [], []
        self.user_uid = "123456789"

    def get(self, url, **kw):
        self.gets.append(url)
        if "myPlanList" in url:
            return FakeResp(url, data={"result": 0, "data": [{
                "planId": "30001", "id": "U1", "fid": "100", "planName": "测试计划",
                "planStatus": 1, "sxStatus": 1, "uid": self.user_uid,
            }]})
        if "getDataById" in url:
            return FakeResp(url, data={"result": 0, "data": {
                "uid": self.user_uid, "recruitId": 2000001,
                "userPeriods": [{"planUserRecruit": {"recruitId": 2000001, "recruitVo": {
                    "id": 2000001, "workStart": "07:20", "workEnd": "23:59",
                }}}],
            }})
        if "dgsxpc/" in url:
            # 只读核对结论：dgsxpc 里没有 cxid 键，其 id 对应 pcid
            return FakeResp(url, data={"result": 0, "data": {
                "id": 30001, "isontimesign": 0, "offset": 2000,
            }})
        if "/date" in url:
            return FakeResp(url, data=self.date_body)
        if "signIndex" in url:
            return FakeResp(url, text="您还没有被分配实习计划。")
        if "cacheUserOrg" in url:
            return FakeResp(url, data={"site": []})
        raise AssertionError("未预期的 GET: " + url)

    def post(self, url, data=None, **kw):
        self.posts.append((url, data))
        item = self.post_items[0]
        if isinstance(item, Exception):
            raise item  # 异常保持不弹出，模拟每次重试都超时
        self.post_items.pop(0)
        return FakeResp(url, status_code=item.get("_status", 200), data=item)


CFG = {"address": "测试地址", "location": "113.264,23.129", "remark": ""}


class ClockinIdempotencyAnd400Test(unittest.TestCase):
    def test_http_400_extracts_server_error_msg(self):
        r = FakeResp("u", status_code=400, data=REAL_400_BODY)
        verdict, reason = judge_submit_response(r)
        self.assertEqual(verdict, SUBMIT_FAILED)
        self.assertIn("HTTP 400", reason)
        self.assertIn("无权限", reason)

    def test_today_status_unsign_is_ok_not_error(self):
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [])
        st = today_clockin_status(s, "30001")
        self.assertTrue(st.ok)
        self.assertFalse(st.signed_type0)
        self.assertFalse(st.signed_type1)
        self.assertIsNone(st.record)

    def test_already_clocked_morning_prompts_time_and_zero_post(self):
        s = RoutingSession({"result": 0, "data": SIGNED_RECORD}, [])
        result = clockin_main(s, "0", CFG)
        self.assertTrue(result.success)
        self.assertTrue(result.already_done)
        self.assertIn("08:30:15", result.message)
        self.assertIn("打卡时间", result.message)
        self.assertEqual(s.posts, [], "已打卡时绝不能发出任何 POST")
        self.assertFalse(any("signIndex" in u or "cacheUserOrg" in u for u in s.gets), "已打卡时不应回退旧版")
        # 计划列表拉取一次即可（无 silent_main 重复预检时的单测直连验证）
        self.assertEqual(sum("myPlanList" in u for u in s.gets), 1)

    def test_evening_not_signed_is_not_blocked_by_morning_record(self):
        # 上班已打、下班未打：当天下班允许进入提交流程（用 mock 200 result=0 提交成功验证）
        s = RoutingSession({"result": 0, "data": SIGNED_RECORD}, [{"result": 0}])
        result = clockin_main(s, "1", CFG)
        self.assertTrue(result.success)
        self.assertFalse(result.already_done)
        self.assertEqual(len(s.posts), 1)
        self.assertEqual(s.posts[0][1]["type"], "1")
        self.assertEqual(s.posts[0][1]["pcmajorid"], "")  # None 已转为空字符串，不会被 requests 丢弃

    def test_unsigned_today_no_longer_aborts_and_uses_uid_as_cxid(self):
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [{"result": 0}])
        result = clockin_main(s, "0", CFG)
        self.assertTrue(result.success, f"未签到不应再本地中止：{result.message}")
        self.assertEqual(len(s.posts), 1)
        post_url, body = s.posts[0]
        self.assertTrue(post_url.endswith("/addclockinOnceInDay/123456789"), post_url)
        self.assertEqual(body["id"], "")
        self.assertEqual(str(body["recruitId"]), "2000001")
        self.assertEqual(str(body["pcid"]), "30001")
        self.assertNotIn(None, body.values())

    def test_unsigned_without_cxid_stops_safely_without_post(self):
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [{"result": 0}])
        s.user_uid = ""  # 模拟 uid 与 cxid 均缺失的异常数据
        result = clockin_main(s, "0", CFG)
        self.assertFalse(result.success)
        self.assertIn("cxid", result.message)
        self.assertEqual(s.posts, [])
        self.assertFalse(any("signIndex" in u for u in s.gets))

    def test_http_400_no_permission_does_not_fallback_and_keeps_detail(self):
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [REAL_400_BODY | {"_status": 400}])
        result = clockin_main(s, "0", CFG)
        self.assertFalse(result.success)
        self.assertTrue(result.no_fallback)
        self.assertIn("无权限", result.message)
        self.assertIn("无权限", result.detail)
        self.assertFalse(any("signIndex" in u or "cacheUserOrg" in u for u in s.gets), "HTTP 400 不应回退旧版")

    def test_post_network_exception_is_unconfirmed_and_no_fallback(self):
        from unittest import mock
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [requests.exceptions.Timeout("read timed out")])
        with mock.patch("core.net.time.sleep", lambda _s: None):
            result = clockin_main(s, "0", CFG)
        self.assertFalse(result.success)
        self.assertTrue(result.unconfirmed)
        # 注：net 层目前仍会对超时重试 3 次（后续单独治理），但重试耗尽后绝不再回退到旧链路
        self.assertEqual(len(s.posts), 3)
        self.assertFalse(any("signIndex" in u for u in s.gets))


if __name__ == "__main__":
    unittest.main()
