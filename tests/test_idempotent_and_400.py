"""
针对真实运行日志暴露问题的离线回归测试（不访问网络）：
  1. HTTP 400 非 2xx 也要解析出 body 中的 errorMsg（“无权限”）
  2. 上班已打卡（sclockinStatus=1 / sclockinTime 非空）再点上班打卡 → 直接提示已打卡时间，0 个 POST
  3. 今日未打卡（接口返回 errorMsg=未签到）不再被当成失败提前中断，能从配置接口补齐 cxid 继续组包
  4. HTTP 400 业务拒绝不回退旧版；POST 网络异常标记 unconfirmed 不回退
  5. 打卡 POST（新版 / 旧版 1 / 旧版 2）超时后只发一次，不自动重试
  6. 旧版 1/2 回退由 legacy_fallback 控制，默认关闭
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from core import net
from core.clockin import (
    _clone_session as real_clone_session,  # 在 setUpModule 打桩之前绑定真实实现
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
    def __init__(self, url, status_code=200, data=None, text=None, history=None):
        self.url = url
        self.status_code = status_code
        self._data = data
        self.text = text if text is not None else json.dumps(data, ensure_ascii=False)
        self.history = history or []  # 非空表示 requests 跟随了重定向（POST 之后出现即为"结果未知"）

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
        visible = {k: v for k, v in item.items() if not k.startswith("_")}  # "_url"/"_history" 只控制夹具行为
        return FakeResp(item.get("_url", url), status_code=item.get("_status", 200), data=visible,
                        history=item.get("_history"))


# 旧版页面夹具：仅满足 core/clockin.py 中正则所需的最小结构，所有值为虚构
OLD1_PAGE = """
<script>
var planName: '测试实习计划';
var type: '0';
var signType: '1';
</script>
<input type="hidden" id="workAddress" value="页面抓取地址"/>
<input type="hidden" id="workLocation" value="113.100000,34.200000">
<input type="hidden" id="allowOffset" value="2000"/>
<input type="hidden" id="signSettingId" value="9001"/>
"""

OLD2_PAGE = """
<input id="clockinId" type="hidden" value="7001">
<input type="hidden" id="recruitId" value="2000001" />
<input type="hidden" id="pcid" value="30001" />
<input type="hidden" id="pcmajorid" value="" />
<dd class="should_bntover" selid="5" workStart='07:20' workEnd='23:59'>
<input type="hidden" id="allowOffset" value="2000"/>
<input type="text" name="location" id="location" value="页面抓取地址" hidden/>
<input id="workLocation" type="hidden" value="113.100000,34.200000">
"""


class LegacyRoutingSession(RoutingSession):
    """在 RoutingSession 基础上，为旧版 1 / 旧版 2 提供可解析的页面夹具。"""

    def __init__(self, date_body, post_items, old1_page="", old2_sites=None, old2_page=""):
        super().__init__(date_body, post_items)
        self.old1_page = old1_page
        self.old2_sites = old2_sites or []
        self.old2_page = old2_page
        self.cookies = requests.cookies.RequestsCookieJar()  # 真实 CookieJar：可断言旧版 2 未向主 session 写入 wfwfid

    def get(self, url, **kw):
        if "signIndex" in url:
            self.gets.append(url)
            return FakeResp(url, text=self.old1_page)
        if "cacheUserOrg" in url:
            self.gets.append(url)
            return FakeResp(url, data={"site": self.old2_sites})
        if "clockin/show" in url:
            self.gets.append(url)
            return FakeResp(url, text=self.old2_page)
        return super().get(url, **kw)


CFG = {"address": "测试地址", "location": "113.264,23.129", "remark": ""}


class ProbeSession:
    """测试用克隆 session：独立 CookieJar，请求路由回同一个假 session（不触网）。"""

    def __init__(self, parent):
        self.cookies = requests.cookies.RequestsCookieJar()
        self.cookies.update(parent.cookies)
        self._parent = parent

    def get(self, url, **kw):
        return self._parent.get(url, **kw)

    def post(self, url, data=None, **kw):
        return self._parent.post(url, data=data, **kw)


def probe_for(session):
    return ProbeSession(session)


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
    # 旧版 2 走克隆 session：测试中替换为路由回假 session 的 ProbeSession，避免真实联网
    _clone_patcher = mock.patch("core.clockin._clone_session", side_effect=probe_for)
    _clone_patcher.start()


def tearDownModule():
    _clone_patcher.stop()
    _lock_patcher.stop()
    _lock_tmp.cleanup()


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
        # 打卡 POST 是非幂等写请求：超时后只允许发一次，绝不自动重试
        self.assertEqual(len(s.posts), 1)
        self.assertFalse(any("signIndex" in u for u in s.gets))

    # ---------------- 旧版回退开关 ---------------- #

    NEW_BUSINESS_FAIL = {"result": 1, "errorMsg": "模拟新版业务失败"}

    def test_legacy_fallback_disabled_by_default(self):
        s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [self.NEW_BUSINESS_FAIL])
        result = clockin_main(s, "0", CFG)  # CFG 未配置 legacy_fallback → 默认关闭
        self.assertFalse(result.success)
        self.assertEqual(len(s.posts), 1, "只应发出新版那一次 POST")
        self.assertFalse(any("signIndex" in u or "cacheUserOrg" in u for u in s.gets),
                         "默认不得回退旧版 1/2")

    def test_legacy_fallback_string_false_or_garbage_stays_disabled(self):
        for bad in ("false", "0", "no", "", "maybe"):
            with self.subTest(legacy_fallback=bad):
                s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [self.NEW_BUSINESS_FAIL])
                clockin_main(s, "0", CFG | {"legacy_fallback": bad})
                self.assertFalse(any("signIndex" in u or "cacheUserOrg" in u for u in s.gets))

    def test_legacy_fallback_enabled_reaches_old1_and_old1_post_not_retried(self):
        from unittest import mock
        s = LegacyRoutingSession(
            {"result": 1, "errorMsg": "未签到", "data": None},
            [self.NEW_BUSINESS_FAIL, requests.exceptions.ConnectionError("connection reset")],
            old1_page=OLD1_PAGE,
        )
        with mock.patch("core.net.time.sleep", lambda _s: None):
            result = clockin_main(s, "0", CFG | {"legacy_fallback": True})
        self.assertTrue(any("signIndex" in u for u in s.gets), "开关开启后应进入旧版 1")
        save_sign_posts = [p for p in s.posts if p[0].endswith("/form/mobile/saveSign")]
        self.assertEqual(len(save_sign_posts), 1, "旧版 1 提交超时/断连后不得重试")
        self.assertEqual(len(s.posts), 2, "新版 1 次 + 旧版 1 一次，共 2 次 POST")
        self.assertTrue(result.unconfirmed)
        self.assertFalse(any("cacheUserOrg" in u for u in s.gets), "旧版 1 结果无法确认时不得再回退旧版 2")

    def test_legacy_fallback_enabled_reaches_old2_and_old2_post_not_retried(self):
        from unittest import mock
        s = LegacyRoutingSession(
            {"result": 1, "errorMsg": "未签到", "data": None},
            [self.NEW_BUSINESS_FAIL, requests.exceptions.ReadTimeout("read timed out")],
            old1_page="您还没有被分配实习计划。",
            old2_sites=[{"fid": "100"}],
            old2_page=OLD2_PAGE,
        )
        with mock.patch("core.net.time.sleep", lambda _s: None):
            result = clockin_main(s, "0", CFG | {"legacy_fallback": "true"})
        addclockin2_posts = [p for p in s.posts if p[0].endswith("/mobile/clockin/addclockin2")]
        self.assertEqual(len(addclockin2_posts), 1, "旧版 2 提交超时后不得重试")
        self.assertEqual(len(s.posts), 2, "新版 1 次 + 旧版 2 一次，共 2 次 POST")
        self.assertTrue(result.unconfirmed)

    def test_old2_uses_isolated_session_and_does_not_pollute_main_cookies(self):
        s = LegacyRoutingSession(
            {"result": 1, "errorMsg": "未签到", "data": None},
            [self.NEW_BUSINESS_FAIL],  # 新版业务失败 → 回退旧版 1（无计划）→ 旧版 2（遍历站点均不可打卡）
            old1_page="您还没有被分配实习计划。",
            old2_sites=[{"fid": "100"}, {"fid": "200"}],
            old2_page="用户登录状态异常，请重新登录！",
        )
        s.cookies.set("uid", "U1")
        created = []
        with mock.patch("core.clockin._clone_session", side_effect=lambda sess: created.append(probe_for(sess)) or created[-1]):
            result = clockin_main(s, "0", CFG | {"legacy_fallback": True})
        self.assertEqual(len(created), 1)
        probe = created[0]
        self.assertNotIn("wfwfid", s.cookies, "旧版 2 的 wfwfid 不得写入主 session")
        self.assertIn("wfwfid", probe.cookies)
        self.assertEqual(probe.cookies.get("wfwfid"), "200", "克隆 session 按站点切换 wfwfid")
        self.assertEqual(probe.cookies.get("uid"), "U1", "克隆 session 必须带上登录态 Cookie")
        self.assertFalse(result.success)
        self.assertIn("旧版2", result.message)
        self.assertEqual(len(s.posts), 1, "站点均不可打卡时不得发出旧版 2 提交")

    def test_clone_session_copies_cookies_but_not_shares_jar(self):
        main = requests.Session()
        main.cookies.set("uid", "U1")
        probe = real_clone_session(main)
        self.assertIsNot(probe, main)
        self.assertEqual(probe.cookies.get("uid"), "U1")
        probe.cookies.set("wfwfid", "100")
        self.assertNotIn("wfwfid", main.cookies)
        self.assertEqual(probe.headers.get("User-Agent"), net.USER_AGENT)

    def test_post_redirect_is_unconfirmed_not_login_expired(self):
        redirect = {"_url": "https://passport2.chaoxing.com/login", "_history": [object()], "result": 0}
        for cfg_extra in ({}, {"legacy_fallback": False}):
            with self.subTest(legacy_fallback=cfg_extra):
                s = RoutingSession({"result": 1, "errorMsg": "未签到", "data": None}, [dict(redirect)])
                result = clockin_main(s, "0", CFG | cfg_extra)
                self.assertTrue(result.unconfirmed, "提交后被重定向 = 结果未知")
                self.assertFalse(result.success)
                self.assertIn("重定向", result.message)
                self.assertNotIn("登录失效", result.message)
                self.assertEqual(len(s.posts), 1)

    def test_old1_old2_post_redirect_is_unconfirmed(self):
        for page in ("old1", "old2"):
            with self.subTest(link=page):
                redirect = {"_url": "https://passport2.chaoxing.com/login", "_history": [object()], "result": 0}
                s = LegacyRoutingSession(
                    {"result": 1, "errorMsg": "未签到", "data": None},
                    [self.NEW_BUSINESS_FAIL, dict(redirect), dict(redirect)],
                    old1_page=OLD1_PAGE if page == "old1" else "您还没有被分配实习计划。",
                    old2_sites=[{"fid": "100"}] if page == "old2" else [],
                    old2_page=OLD2_PAGE,
                )
                result = clockin_main(s, "0", CFG | {"legacy_fallback": True})
                self.assertTrue(result.unconfirmed)
                self.assertIn("重定向", result.message)
                self.assertEqual(result.api_version, page)


if __name__ == "__main__":
    unittest.main()
