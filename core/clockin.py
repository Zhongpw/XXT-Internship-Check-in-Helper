"""
打卡核心逻辑。

从 学习通实习打卡签到.py 重构而来：
  · 去掉所有 input() / print()，改为参数 + 日志回调
  · 修复原脚本中的 bug（未定义变量、type 硬编码、正则裸抛）
  · 所有网络请求带 timeout（经 core/net.py）
  · 返回结构化的 ClockinResult

三段回退链：新版 → 旧版1 → 旧版2
"""
from __future__ import annotations

import inspect
import json
import math
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Optional

import requests

from core.lock import CheckinLockError, acquire_checkin_lock
from core.net import make_session, request_with_retry

# 服务端在"今天还没打卡"时返回的 errorMsg；只做精确匹配，避免把其它含"未签到"的错误当成可打卡
UNSIGN_MESSAGES = ("未签到", "今日未签到")


def is_unsign_message(err_msg: str) -> bool:
    """今日未打卡的正常返回；core/diagnostics.py 共用同一口径。"""
    return str(err_msg or "").strip() in UNSIGN_MESSAGES

# 原脚本中"被重定向 = 登录失效"的检测基线
def _is_redirected(resp: requests.Response, expected_url: str) -> bool:
    return resp.url != expected_url


def _clone_session(session: requests.Session) -> requests.Session:
    """
    把登录态（Cookie）复制到一个独立的 session，供需要按站点改写 Cookie 的旧版链路使用，
    避免 wfwfid 等 Cookie 污染主 session（主 session 还会被其它链路复用）。
    """
    probe = make_session()
    probe.cookies.update(session.cookies)
    return probe


def _redirected_submit(resp: requests.Response) -> bool:
    """写请求（POST）之后发生重定向：结果未知，不能当作"登录失效"或失败处理。"""
    return bool(getattr(resp, "history", None))


# --------------------------------------------------------------------------- #
# 结构化结果
# --------------------------------------------------------------------------- #
@dataclass
class ClockinResult:
    """单次打卡尝试的结果。"""
    success: bool
    message: str
    detail: str = ""        # 原始响应文本，供日志排查
    api_version: str = ""   # "new" / "old1" / "old2"，标识走的是哪段链路
    unconfirmed: bool = False   # True = 请求已发出但无法确认成败：不回退、需人工核对
    already_done: bool = False  # True = 今日该班次已打卡，本地幂等跳过（未发出提交请求）
    no_fallback: bool = False   # True = HTTP 层面明确拒绝（如 400），不回退到旧版链路


@dataclass
class ClockinPlan:
    """实习计划摘要。"""
    plan_id: str
    plan_user_id: str
    fid: str
    name: str
    plan_status: str        # 进行中 / 已结束 / 未开始
    sx_status: str
    start_time: str
    end_time: str
    recruit_names: str
    uid: str = ""            # 学生的超星用户 ID（uid），经只读核对即提交 URL 所需的 cxid


# --------------------------------------------------------------------------- #
# 日志回调类型
# --------------------------------------------------------------------------- #
LogFn = Optional[Callable[[str], None]]


def _accepts_level(fn: Callable) -> bool:
    try:
        return len(inspect.signature(fn).parameters) >= 2
    except (TypeError, ValueError):
        return False


def _log(fn: LogFn, msg: str, level: str = "INFO") -> None:
    """写日志；支持 core.logging.log_message(message, level) 这类带级别的回调，其余回调按单参调用。"""
    if not fn:
        return
    if _accepts_level(fn):
        try:
            fn(msg, level)
            return
        except TypeError:
            pass  # 回调形参个数不匹配（如 Qt 信号 emit），退回单参调用
    fn(msg)


# --------------------------------------------------------------------------- #
# 提交结果判定
# --------------------------------------------------------------------------- #
# 三种判定：
#   success      服务器明确表示打卡成功
#   failed       服务器明确表示打卡失败（或请求被拒绝）→ 允许回退到下一条链路
#   unconfirmed  请求已发出，但返回内容无法识别 → 不报成功，也不回退
#                （回退可能造成重复提交），改为提示人工核对
#
# 判定依据：同一服务（sx.chaoxing.com/internship）下的各只读接口均以
# result == 0 表示成功、失败时带 errorMsg。提交接口的返回格式尚未用真实响应验证，
# 如与实际不符，只需修改 judge_submit_response() 这一处。
SUBMIT_SUCCESS = "success"
SUBMIT_FAILED = "failed"
SUBMIT_UNCONFIRMED = "unconfirmed"


def judge_submit_response(resp: requests.Response) -> tuple[str, str]:
    """
    判定一次提交请求的响应。
    返回 (判定, 说明)。本函数不抛异常。
    """
    status = resp.status_code
    if status < 200 or status >= 300:
        # 非 2xx 也要尝试读取服务端 JSON 中的具体错误原因（如 "无权限"），不能直接丢弃
        reason = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                reason = str(
                    body.get("errorMsg") or body.get("message") or body.get("error") or ""
                ).strip()
        except ValueError:
            pass
        msg = f"HTTP {status}：{reason}" if reason else f"HTTP {status}"
        if status >= 500:
            # 写请求遇到 5xx（如 500/502/504），服务端可能已处理请求，不能断言失败
            return SUBMIT_UNCONFIRMED, msg
        return SUBMIT_FAILED, msg

    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or "result" not in data:
        return SUBMIT_UNCONFIRMED, "返回内容不是带 result 字段的 JSON"

    error_msg = str(data.get("errorMsg") or "").strip()
    if str(data.get("result")) == "0":
        if error_msg:
            return SUBMIT_UNCONFIRMED, f"result=0 但带有错误信息：{error_msg}"
        return SUBMIT_SUCCESS, ""
    if error_msg:
        return SUBMIT_FAILED, error_msg
    return SUBMIT_UNCONFIRMED, f"result={data.get('result')!r} 且没有错误信息"


def _submit_summary(raw: str) -> str:
    """
    提交响应的日志摘要：保留判定所需的 result / errorMsg / msg / errorCode / error / status，
    以及 data 的类型与键名（不记录 data 的明文，可能含地址、经纬度、cxid 等个人信息）。
    非 JSON 响应只保留前 80 个字符。
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return f"非 JSON：{raw[:80]!r}"
    if not isinstance(data, dict):
        return f"JSON {type(data).__name__}"
    parts = [f"result={data.get('result')!r}"]
    for key, limit in (("errorMsg", 200), ("msg", 200), ("errorCode", 60), ("error", 60)):
        if data.get(key):
            parts.append(f"{key}={str(data[key])[:limit]!r}")
    if data.get("status") is not None:
        parts.append(f"status={data.get('status')!r}")
    if "data" in data:
        parts.append(f"data={_describe_data(data['data'])}")
    return "，".join(parts)


def _describe_data(value) -> str:
    """响应 data 字段的摘要：标量（数字/布尔/None）直接记录；字典只记键名；列表只记长度与首项类型。"""
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    if isinstance(value, dict):
        return "dict(" + ", ".join(sorted(str(k) for k in value)) + ")" if value else "dict(空)"
    if isinstance(value, list):
        return f"list(len={len(value)})"
    return type(value).__name__


# 提交日志中只记录长度、不记录明文的字段（地址 / 经纬度 / 备注 / 图片 objectid / 应签到城市 可能含个人信息）
_SENSITIVE_PAYLOAD_FIELDS = frozenset({"address", "geolocation", "remark", "images", "shouldSignAddress"})


def _mask_path_id(url: str) -> str:
    """把 URL 路径末段（提交接口中的账号标识 cxid）只保留末 4 位，用于日志。"""
    head, sep, tail = url.rpartition("/")
    if not sep or not tail:
        return url
    return f"{head}/***{tail[-4:]}" if len(tail) > 4 else f"{head}/***"


def _payload_summary(payload: dict) -> str:
    """提交字段摘要：普通字段记值，敏感字段只记长度，空值标"空"，便于对照官方客户端的抓包结果。"""
    parts = []
    for key, value in payload.items():
        text = "" if value is None else str(value)
        if key in _SENSITIVE_PAYLOAD_FIELDS:
            parts.append(f"{key}=<len={len(text)}>" if text else f"{key}=空")
        else:
            parts.append(f"{key}={value!r}" if text else f"{key}=空")
    return ", ".join(parts)


def _cookie_names(session: requests.Session) -> str:
    """只列出 session 携带的 Cookie 名称（不含值），用于判断提交时是否缺少鉴权 Cookie。"""
    try:
        return ",".join(sorted({str(c.name) for c in session.cookies})) or "(无)"
    except Exception:
        return "(不可用)"


def _judge_submit_result(
    resp: requests.Response,
    tag: str,              # 日志前缀："新版" / "旧版1" / "旧版2"
    api_version: str,      # 结果标识："new" / "old1" / "old2"
    label: str,            # "上班打卡" 等
    on_log: LogFn = None,
) -> ClockinResult:
    """把提交响应转换成 ClockinResult，并把结构化摘要（非完整原文）写入日志。"""
    raw = resp.text or ""
    _log(on_log, f"[{tag}] 提交返回（HTTP {resp.status_code}，{len(raw)} 字符）：{_submit_summary(raw)}")

    if _redirected_submit(resp):
        # POST 之后被重定向（含 302 后 GET 登录页 / 结果页）：服务端是否已处理未知，不能判为失败或登录失效
        return ClockinResult(
            False, f"[{tag}] 提交后发生重定向（HTTP {resp.status_code}），无法确认打卡结果，请手动核对今日记录",
            detail=raw, api_version=api_version, unconfirmed=True,
        )

    verdict, reason = judge_submit_response(resp)
    if verdict == SUBMIT_SUCCESS:
        return ClockinResult(True, f"[{tag}]{label}成功", detail=raw, api_version=api_version)
    if verdict == SUBMIT_FAILED:
        # HTTP 非 2xx（如 400 无权限）属于接口层面明确拒绝，不向旧版页面盲目回退；
        # HTTP 2xx 内的业务失败（如 result=1 未命中新版任务）保留原有回退链设计。
        no_fb = resp.status_code < 200 or resp.status_code >= 300
        return ClockinResult(
            False, f"[{tag}]{label}失败：{reason}",
            detail=raw, api_version=api_version, no_fallback=no_fb,
        )
    return ClockinResult(
        False,
        f"[{tag}]已提交{label}，但无法确认结果（{reason}），请手动核对",
        detail=raw, api_version=api_version, unconfirmed=True,
    )


# --------------------------------------------------------------------------- #
# 计划列表拉取
# --------------------------------------------------------------------------- #
def fetch_plans(session: requests.Session, on_log: LogFn = None) -> list[ClockinPlan] | None:
    """
    拉取实习计划列表。
    返回 None 表示登录失效或响应不可解析（已记日志），返回 [] 表示无计划。
    """
    url = "https://sx.chaoxing.com/internship/planUser/myPlanList"
    try:
        resp = request_with_retry(session.get, url)
    except requests.exceptions.RequestException as e:
        _log(on_log, f"[新版] 请求失败：{e}")
        return None

    if _is_redirected(resp, url):
        _log(on_log, "[新版] 被重定向，登录已失效")
        return None

    try:
        data = resp.json()
    except ValueError:
        # HTTP 200 但返回 HTML（登录页 / 风控拦截页 / 维护页）：不能当"无计划"，也不能继续提交
        _log(on_log, f"[新版] 计划列表返回非 JSON（HTTP {resp.status_code}），可能是登录页、风控或维护页", "WARNING")
        return None
    if data.get("result") != 0 or not data.get("data"):
        _log(on_log, f"[新版] 无实习计划（{data.get('errorMsg', '未知')}）")
        return []

    plans = []
    for d in data["data"]:
        status_map = {1: "进行中", 2: "已结束", 3: "未开始"}
        sx_map = {0: "未实习", 1: "实习中", 2: "免实习", 3: "终止实习"}
        plans.append(ClockinPlan(
            plan_id=str(d.get("planId", "")),
            plan_user_id=str(d.get("id", "")),
            fid=str(d.get("fid", "")),
            name=d.get("planName", ""),
            plan_status=status_map.get(d.get("planStatus"), "?"),
            sx_status=sx_map.get(d.get("sxStatus"), "?"),
            start_time=d.get("planStartTime", ""),
            end_time=d.get("planEndTime", ""),
            recruit_names=d.get("recruitNames", ""),
            uid=str(d.get("uid", "") or ""),
        ))
    return plans


# --------------------------------------------------------------------------- #
# 目标计划解析（D8：不能"猜"）
# --------------------------------------------------------------------------- #
def resolve_target_plan(
    plans: list[ClockinPlan],
    configured_plan_id: str,
    on_log: LogFn = None,
) -> ClockinPlan | None:
    """
    从计划列表中确定要打哪一个。
      · 配置了 planId → 精确匹配
      · 未配置 → 仅当"进行中"的计划唯一时才自动选，否则返回 None
    """
    if not plans:
        return None

    if configured_plan_id:
        for p in plans:
            if p.plan_id == configured_plan_id:
                _log(on_log, f"[计划] 使用配置指定的计划：{p.name}")
                return p
        _log(on_log, f"[计划] 配置的 planId={configured_plan_id} 不在列表中")
        return None

    active = [p for p in plans if p.plan_status == "进行中"]
    if len(active) == 1:
        _log(on_log, f"[计划] 自动选择唯一进行中的计划：{active[0].name}")
        return active[0]

    if len(active) == 0:
        _log(on_log, "[计划] 没有进行中的实习计划")
    else:
        _log(on_log, f"[计划] 有 {len(active)} 个进行中的计划，无法自动选择，请在配置中指定 planId")
    return None


# --------------------------------------------------------------------------- #
# 幂等检查（D4）：今日是否已打卡
# --------------------------------------------------------------------------- #
@dataclass
class TodayClockinStatus:
    """今日打卡状态的结构化结果（区分“今日未打卡”与“查询失败”）。"""
    ok: bool                        # True = 查询成功（含正常“今日未打卡”）；False = 查询失败
    record: dict | None = None      # 有打卡记录时的 data dict；未打卡时为 None
    signed_type0: bool = False      # 上班是否已有打卡记录
    signed_type1: bool = False      # 下班是否已有打卡记录
    sclockin_time: str = ""
    eclockin_time: str = ""
    error_msg: str = ""


def _is_clocked_done(status_val, time_val) -> bool:
    """有打卡时间或状态非 0 即视为该班次已打卡（兼容正常/异常等已产生记录的状态值）。"""
    t = str(time_val or "").strip()
    if t and t.lower() != "none":
        return True
    try:
        return int(status_val) != 0
    except (TypeError, ValueError):
        return False


def _first_non_empty(*values):
    for v in values:
        if v is not None and str(v).strip() != "":
            return v
    return ""


def today_clockin_status(
    session: requests.Session,
    plan_id: str,
    on_log: LogFn = None,
) -> TodayClockinStatus:
    """
    查询今日打卡状态。
    关键修复：服务端在“今天还没打卡”时会返回 errorMsg="未签到"（非 0 result），
    这是正常待打卡状态（ok=True, record=None），而不是查询失败。
    """
    today = time.strftime("%Y-%m-%d")
    url = f"https://sx.chaoxing.com/internship/clockin-user/get/stu/{plan_id}/date?date={today}"
    try:
        resp = request_with_retry(session.get, url)
    except requests.exceptions.RequestException as e:
        _log(on_log, f"[幂等] 请求失败：{e}")
        return TodayClockinStatus(False, error_msg=f"请求失败：{e}")

    if _is_redirected(resp, url):
        _log(on_log, "[幂等] 被重定向，登录已失效")
        return TodayClockinStatus(False, error_msg="登录失效")

    try:
        data = resp.json()
    except ValueError:
        return TodayClockinStatus(False, error_msg="今日状态响应不是有效 JSON")
    if not isinstance(data, dict):
        return TodayClockinStatus(False, error_msg="今日状态响应格式异常")

    err_msg = str(data.get("errorMsg") or "").strip()
    if data.get("result") == 0:
        rec = data.get("data")
        if not isinstance(rec, dict) or not rec:
            _log(on_log, "[幂等] 今日尚未打卡（无记录）")
            return TodayClockinStatus(ok=True, record=None)
        st = TodayClockinStatus(
            ok=True,
            record=rec,
            signed_type0=_is_clocked_done(rec.get("sclockinStatus"), rec.get("sclockinTime")),
            signed_type1=_is_clocked_done(rec.get("eclockinStatus"), rec.get("eclockinTime")),
            sclockin_time=str(rec.get("sclockinTime") or "").strip(),
            eclockin_time=str(rec.get("eclockinTime") or "").strip(),
        )
        _log(
            on_log,
            f"[幂等] 今日状态查询成功：上班={'已打(' + st.sclockin_time + ')' if st.signed_type0 else '未打'}，"
            f"下班={'已打(' + st.eclockin_time + ')' if st.signed_type1 else '未打'}",
        )
        return st

    if is_unsign_message(err_msg):
        _log(on_log, "[幂等] 今日尚未打卡（接口正常返回：未签到）", "WARNING")
        return TodayClockinStatus(ok=True, record=None)

    _log(on_log, f"[幂等] 接口返回错误：{err_msg or '未知'}")
    return TodayClockinStatus(False, error_msg=err_msg or f"未知错误(result={data.get('result')})")


def _already_signed_result(clockin_type: str, st: TodayClockinStatus) -> ClockinResult | None:
    """若请求班次今日已有打卡时间，返回幂等跳过结果（不发出任何 POST）。"""
    if clockin_type == "0" and st.signed_type0:
        t = st.sclockin_time or "（接口未返回具体时间）"
        return ClockinResult(True, f"今日上班已打卡，打卡时间：{t}", api_version="new", already_done=True)
    if clockin_type == "1" and st.signed_type1:
        t = st.eclockin_time or "（接口未返回具体时间）"
        return ClockinResult(True, f"今日下班已打卡，打卡时间：{t}", api_version="new", already_done=True)
    return None


def _mask_salt(salt: str) -> str:
    """日志中的 salt 只保留首尾几位，避免把服务端校验值完整写入日志。"""
    s = str(salt or "")
    if len(s) <= 10:
        return "***"
    return f"{s[:6]}…{s[-4:]}（len={len(s)}）"


# --------------------------------------------------------------------------- #
# 新版打卡页面内联参数（抓包确认：提交接口依赖 salt / addrId 等查询参数）
# --------------------------------------------------------------------------- #
def _parse_coord(text) -> tuple[float, float] | None:
    """解析 "经度,纬度" 文本；格式不符返回 None。"""
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", str(text or ""))
    return (float(m.group(1)), float(m.group(2))) if m else None


def _haversine_m(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    """两点球面距离（米），与页面地图插件使用的球面距离口径一致。"""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, a)))


def _decode_js_string(raw: str) -> str:
    """还原页面内联 JS 字符串里的 \\uXXXX / \\" 等转义；无法解析时原样返回。"""
    try:
        value = json.loads('"' + raw + '"')
        return value if isinstance(value, str) else raw
    except ValueError:
        return raw


def parse_clockin_page(html: str) -> dict:
    """
    从打卡页面（/internship/clockin-user/app/stu-clockin/{planId}）的 HTML 中提取提交所需的内联数据。
    任何一项取不到都返回空字符串，由调用方决定是否中止；本函数不抛异常。
    """
    out = {
        "salt": "", "addr_id": "", "work_start": "", "work_end": "",
        "sign_location": "", "work_address": "", "clockin_id": "",
    }
    if not html:
        return out
    m = re.search(r"\bsalt\s*:\s*[\"']?([0-9A-Za-z]{16,128})[\"']?", html)
    if m:
        out["salt"] = m.group(1)
    m = re.search(r"\baddrId\s*:\s*(\d+)", html)
    if m:
        out["addr_id"] = m.group(1)
    # 每日打卡记录 id：官方脚本为 stuClockin.clockin.id || 0（隐藏域 #clockinId 同源）。
    # 优先取隐藏域，其次取内联 clockin 对象里紧随其后的 id（只在该对象开头的窗口内找，避免误取其他对象的 id）
    m = re.search(r'<input[^>]*\bid="clockinId"[^>]*\bvalue="(\d+)"', html)
    if m is None:
        m = re.search(r'<input[^>]*\bvalue="(\d+)"[^>]*\bid="clockinId"', html)
    if m is None:
        m = re.search(r"\bclockin\s*:\s*\{(.{0,400})", html, re.S)
        if m:
            inner = re.search(r'(?<![\w"])"?id"?\s*:\s*(\d+)', m.group(1))
            if inner:
                out["clockin_id"] = inner.group(1)
    else:
        out["clockin_id"] = m.group(1)
    # 页面数据对象里的键不带引号（location: "..."），地址列表 JSON 里的键带引号（"location": "..."），用否定回顾区分
    m = re.search(r'(?<![\w"\'])workAddress\s*:\s*"((?:[^"\\]|\\.)*)"', html)
    if m:
        out["work_address"] = _decode_js_string(m.group(1)).strip()
    m = re.search(r'(?<![\w"\'])location\s*:\s*"([^"]*)"', html)
    if m:
        out["sign_location"] = _decode_js_string(m.group(1)).strip()

    # 打卡地址列表：优先取 id 等于 addrId 的记录中的 workStart / workEnd，其次是第一条记录
    best = None
    for item in re.finditer(r'"id"\s*:\s*(\d+)\s*,', html):
        seg = html[item.end():item.end() + 1500]
        ws = re.search(r'"workStart"\s*:\s*"([^"]*)"', seg)
        we = re.search(r'"workEnd"\s*:\s*"([^"]*)"', seg)
        loc = re.search(r'"location"\s*:\s*"([^"]*)"', seg)
        if not (ws and we):
            continue
        candidate = (item.group(1), ws.group(1), we.group(1), loc.group(1) if loc else "")
        if item.group(1) == out["addr_id"]:
            best = candidate
            break
        if best is None:
            best = candidate
    if best:
        out["work_start"], out["work_end"] = best[1], best[2]
        if not out["sign_location"]:
            out["sign_location"] = best[3]
    return out


def _fetch_clockin_page(session: requests.Session, plan_id: str, on_log: LogFn = None) -> tuple[dict | None, str]:
    """
    读取打卡页面并解析内联参数。返回 (参数字典, 错误信息)：参数字典为 None 表示读取失败，调用方必须中止提交。
    """
    page_url = f"https://sx.chaoxing.com/internship/clockin-user/app/stu-clockin/{plan_id}"
    try:
        resp = request_with_retry(session.get, page_url)
    except requests.exceptions.RequestException as e:
        return None, f"[新版] 读取打卡页面失败（{type(e).__name__}），未提交打卡"
    if _is_redirected(resp, page_url):
        return None, "[新版] 登录失效"
    if resp.status_code != 200:
        return None, f"[新版] 读取打卡页面失败（HTTP {resp.status_code}），未提交打卡"
    return parse_clockin_page(resp.text or ""), ""


# --------------------------------------------------------------------------- #
# 新版打卡（原 new_clockin 重构）
# --------------------------------------------------------------------------- #
def _new_clockin(
    session: requests.Session,
    plan: ClockinPlan,
    clockin_type: str,          # "0"=上班, "1"=下班
    config: dict,
    on_log: LogFn = None,
    today_status: TodayClockinStatus | None = None,
) -> ClockinResult:
    """
    新版打卡链路。clockin_type 由调用方指定，不再 input()。
    今日未打卡（接口返回“未签到”）时不再提前退出，而是从配置/计划详情接口补齐 cxid 等参数。
    """

    _log(on_log, f"[新版] 获取计划详情 planId={plan.plan_id}")

    detail_url = (
        "https://sx.chaoxing.com/internship/planUser/getDataById"
        f"?planId={plan.plan_id}&planUserId={plan.plan_user_id}"
    )
    try:
        resp = request_with_retry(session.get, detail_url)
    except requests.exceptions.RequestException as e:
        return ClockinResult(False, f"[新版] 请求失败：{e}", api_version="new")

    if _is_redirected(resp, detail_url):
        return ClockinResult(False, "[新版] 登录失效", api_version="new")

    try:
        res = resp.json()
    except ValueError:
        return ClockinResult(False, "[新版] 计划详情返回非 JSON", api_version="new")
    detail_data = res.get("data")
    if res.get("result") != 0 or not isinstance(detail_data, dict):
        return ClockinResult(False, f"[新版] {res.get('errorMsg', '未知错误')}", api_version="new")

    periods = detail_data.get("userPeriods") or []
    period0 = periods[0] if periods and isinstance(periods[0], dict) else {}
    pur = period0.get("planUserRecruit") if isinstance(period0.get("planUserRecruit"), dict) else {}
    recruit_vo = {}
    if pur:
        rv = pur.get("recruitVo")
        if isinstance(rv, dict):
            recruit_vo = rv
    work_start = recruit_vo.get("workStart", "") or ""
    work_end = recruit_vo.get("workEnd", "") or ""

    cfg_url = f"https://sx.chaoxing.com/internship/dgsxpc/{plan.plan_id}"
    try:
        resp = request_with_retry(session.get, cfg_url)
    except requests.exceptions.RequestException as e:
        return ClockinResult(False, f"[新版] 获取配置失败：{e}", api_version="new")

    if _is_redirected(resp, cfg_url):
        return ClockinResult(False, "[新版] 登录失效", api_version="new")

    try:
        res = resp.json()
    except ValueError:
        return ClockinResult(False, "[新版] 打卡配置返回非 JSON", api_version="new")
    cfg_data = res.get("data")
    if res.get("result") != 0 or not isinstance(cfg_data, dict):
        return ClockinResult(False, f"[新版] {res.get('errorMsg', '未知错误')}", api_version="new")

    is_ontimesign = cfg_data.get("isontimesign")
    allow_offset = cfg_data.get("offset") or 2000

    # 复用外部传入的今日状态，避免重复请求 /date 接口
    st = today_status if today_status is not None else today_clockin_status(session, plan.plan_id, on_log)
    if not st.ok:
        return ClockinResult(False, f"[新版] 获取今日状态失败：{st.error_msg}，未提交打卡", api_version="new")
    already = _already_signed_result(clockin_type, st)
    if already is not None:
        _log(on_log, f"[幂等] {already.message}")
        return already

    rec = st.record if isinstance(st.record, dict) else {}
    # 只读实测确认：cxid 即学生超星 uid（与 plan.uid / detail_data.uid 完全一致，未打卡时也能获取）；
    # pcid 对应 dgsxpc 配置的 id；recruitId 在详情接口的 recruitId / planUserRecruit.recruitId / recruitVo.id 中。
    cxid = _first_non_empty(rec.get("cxid"), plan.uid, detail_data.get("uid"))
    clockin_id = _first_non_empty(rec.get("id"))  # 每日打卡记录 id；未打卡无记录时回退到页面 #clockinId，仍无则为 0（官方脚本：clockin.id || 0）
    recruit_id = _first_non_empty(
        rec.get("recruitId"), detail_data.get("recruitId"), pur.get("recruitId"), recruit_vo.get("recruitId"), recruit_vo.get("id")
    )
    pcid = _first_non_empty(rec.get("pcid"), cfg_data.get("pcid"), cfg_data.get("id"), recruit_vo.get("pcid"), period0.get("pcid"))
    pcmajorid = _first_non_empty(rec.get("pcmajorid"), cfg_data.get("pcmajorid"), recruit_vo.get("pcmajorid"))

    if not cxid:
        return ClockinResult(
            False, "[新版] 今日未打卡且未能从配置/详情接口获取 cxid，已停止提交（未发出打卡请求）",
            api_version="new", no_fallback=True,
        )

    # 提交接口依赖打卡页面内联的 salt / addrId（抓包确认：缺失时服务端返回 HTTP 400 无权限）。
    # 取不到就中止，绝不带残缺参数提交。
    page, page_err = _fetch_clockin_page(session, plan.plan_id, on_log)
    if page is None:
        return ClockinResult(False, page_err, api_version="new", no_fallback=True)
    salt = page.get("salt") or ""
    addr_id = page.get("addr_id") or ""
    if not salt or not addr_id:
        _log(
            on_log,
            f"[新版] 打卡页面缺少提交参数（salt={'有' if salt else '无'}，addrId={'有' if addr_id else '无'}），已停止提交",
            "WARNING",
        )
        return ClockinResult(
            False, "[新版] 打卡页面未提供 salt/addrId（页面结构可能已变化），已停止提交（未发出打卡请求）",
            api_version="new", no_fallback=True,
        )
    _log(on_log, f"[新版] 打卡页面参数：salt={_mask_salt(salt)}，addrId={addr_id}，clockinId={page.get('clockin_id') or '(无)'}")
    # 记录 id 与官方脚本一致：今日记录 id → 页面 #clockinId → 数值 0（不再发送空字符串）
    clockin_id = _first_non_empty(clockin_id, page.get("clockin_id"), 0)

    if is_ontimesign:
        add_url = f"https://sx.chaoxing.com/internship/clockin-user/stu/addclockin/{cxid}"
    else:
        add_url = f"https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay/{cxid}"
    base_url = add_url
    page_url = f"https://sx.chaoxing.com/internship/clockin-user/app/stu-clockin/{plan.plan_id}"

    status_name = "上班" if clockin_type == "0" else "下班"

    # 打卡地点上下班时间：页面地址记录 → 今日记录中的应签到时间 → 计划详情 recruitVo
    rec_pair = (
        _first_non_empty(rec.get("sshouldSignTime")),
        _first_non_empty(rec.get("eshouldSignTime")),
    )
    work_start = _first_non_empty(page.get("work_start"), rec_pair[0], work_start)
    work_end = _first_non_empty(page.get("work_end"), rec_pair[1], work_end)
    should_sign_address = _first_non_empty(
        page.get("work_address"),
        rec.get("sshouldSignAddress") if clockin_type == "0" else rec.get("eshouldSignAddress"),
    )

    # 距离：配置坐标 → 打卡地点坐标（球面距离，整数米）。算不出时按 0 处理并告警，绝不发送 NaN
    geolocation = str(config.get("location", "") or "").strip()
    my_coord = _parse_coord(geolocation)
    sign_coord = _parse_coord(page.get("sign_location"))
    if my_coord and sign_coord:
        distance_m = _haversine_m(my_coord[0], my_coord[1], sign_coord[0], sign_coord[1])
    else:
        distance_m = None
        _log(on_log, "[新版] 无法计算到打卡地点的距离（配置坐标或页面打卡地点坐标缺失/格式异常），offset 按 0 提交", "WARNING")
    try:
        allow_offset_num = float(allow_offset)
    except (TypeError, ValueError):
        allow_offset_num = 2000.0
    offset = int(distance_m) if distance_m is not None else 0
    inir = 1 if (distance_m is not None and distance_m > allow_offset_num) else 0

    images_json = json.dumps(config.get("pictureAry", [])) if config.get("pictureAry") else ""
    payload = {
        "isOnTimeSign": 1 if is_ontimesign else 0,
        "cfaid": "",
        # 官方客户端成功抓包（xxtall.saz，raw/313_c.txt）使用该字段值；
        # 与会话/地址等动态参数分开处理，不缓存抓包中的个人令牌或 salt。
        "mockData": json.dumps({"strategy": 500, "probability": 1}, separators=(",", ":")),
        "id": clockin_id,
        "type": clockin_type,
        "recruitId": recruit_id,
        "pcid": pcid,
        "pcmajorid": pcmajorid,
        "address": config.get("address", ""),
        "workStart": work_start,
        "workEnd": work_end,
        "images": images_json,
        "allowOffset": allow_offset,
        "offset": offset,
        "offduty": 0,
        "statusName": status_name,
        "shouldSignAddress": should_sign_address,
    }
    # 注：官方页面没有 codecolor / havestar / worktype 输入框，jQuery 序列化时省略 undefined，
    # 抓包成功请求的表单为以上 17 个字段，这里不再发送这三个空字段。
    # requests 表单编码会丢弃值为 None 的键，统一转为空字符串避免参数缺失
    payload = {k: ("" if v is None else v) for k, v in payload.items()}

    # 查询参数与官方页面提交脚本一致：salt、inir（是否在范围外）、geolocation（当前坐标）、
    # changeLocation（#location：所选打卡地点的坐标，官方页面非空）、addrId（打卡地址记录 id）
    change_location = str(page.get("sign_location") or "").strip()
    query = urllib.parse.urlencode({
        "salt": salt,
        "inir": inir,
        "geolocation": geolocation,
        "changeLocation": change_location,
        "addrId": addr_id,
    })
    add_url = f"{base_url}?{query}"
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://sx.chaoxing.com",
        "Referer": page_url,
    }

    # cxid 即学生超星 uid（账号标识），日志里只保留末 4 位；salt 不出现在 URL 日志里
    _log(
        on_log,
        f"[新版] 参数组装（未打卡分支={'今日已有部分记录' if rec else '今日无记录'}）："
        f"type={clockin_type}, cxid=***{str(cxid)[-4:]}, id={clockin_id}, pcmajorid={pcmajorid!r}, "
        f"recruitId={recruit_id}, pcid={pcid}",
    )
    _log(
        on_log,
        f"[新版] 提交{status_name}打卡 → POST {_mask_path_id(base_url)}"
        f"（查询参数：salt=已携带，inir={inir}，addrId={addr_id}，changeLocation={'已携带' if change_location else '空'}；isontimesign={bool(is_ontimesign)}）",
    )
    _log(on_log, f"[新版] 提交字段：{_payload_summary(payload)}")
    _log(
        on_log,
        f"[新版] 请求头：User-Agent=移动端，Referer=打卡页，Origin/X-Requested-With=已设置；Cookie 名称：{_cookie_names(session)}",
    )
    try:
        # 打卡提交是非幂等写请求：超时后绝不自动重试（请求可能已被处理）
        resp = request_with_retry(session.post, add_url, data=payload, headers=headers, retry_on_timeout=False)
    except requests.exceptions.RequestException as e:
        # POST 已发出但网络异常属于结果未知，绝不回退到旧链路重复提交；
        # 仅保留异常类型名，避免异常文本中的完整 URL 泄露 cxid 或 salt
        return ClockinResult(
            False, f"[新版] 提交请求网络异常，无法确认结果（{type(e).__name__}），请手动核对后再操作",
            api_version="new", unconfirmed=True,
        )

    if _is_redirected(resp, add_url):
        if _redirected_submit(resp):
            return ClockinResult(
                False, "[新版] 提交后发生重定向，无法确认打卡结果，请手动核对今日记录",
                api_version="new", unconfirmed=True,
            )
        return ClockinResult(False, "[新版] 登录失效", api_version="new")

    result = _judge_submit_result(resp, "新版", "new", f"{status_name}打卡", on_log)
    if result.success:
        result = _submit_remark_and_images(
            session, result, resp, payload, headers,
            remark=str(config.get("remark", "") or ""), on_log=on_log,
        )
    return result


def _submit_remark_and_images(
    session: requests.Session,
    result: ClockinResult,
    resp: requests.Response,
    payload: dict,
    headers: dict,
    remark: str = "",
    on_log: LogFn = None,
) -> ClockinResult:
    """
    打卡成功后单独提交备注 / 图片（接口 addclockinOnceInDay-remark，与官方页面一致）。
    备注和图片都为空时不发请求；该请求失败只记告警并附加到结果消息，不改变"打卡已成功"的结论。
    """
    remark = str(remark or "").strip()
    images = payload.get("images", "") or ""
    if not remark and not images:
        return result

    record_id = payload.get("id", "")
    try:
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and data.get("id") not in (None, ""):
            record_id = data["id"]
    except (ValueError, AttributeError):
        pass

    remark_url = "https://sx.chaoxing.com/internship/clockin-user/stu/addclockinOnceInDay-remark"
    remark_payload = {
        "id": record_id,
        "type": payload.get("type", ""),
        "recruitId": payload.get("recruitId", ""),
        "pcid": payload.get("pcid", ""),
        "pcmajorid": payload.get("pcmajorid", ""),
        "remark": remark,
        "images": images,
    }
    _log(on_log, "[新版] 打卡成功，单独提交备注/图片 → POST .../stu/addclockinOnceInDay-remark")
    try:
        # 同为写请求：超时不重试
        r = request_with_retry(session.post, remark_url, data=remark_payload, headers=headers, retry_on_timeout=False)
    except requests.exceptions.RequestException as e:
        return _remark_failed(result, f"网络异常（{type(e).__name__}）", on_log)

    if _is_redirected(r, remark_url):
        return _remark_failed(result, "请求被重定向", on_log)
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code == 200 and isinstance(data, dict) and str(data.get("result")) == "0":
        _log(on_log, "[新版] 备注/图片提交成功")
        return result
    reason = ""
    if isinstance(data, dict):
        reason = str(data.get("errorMsg") or "").strip()
    return _remark_failed(result, f"HTTP {r.status_code}" + (f"：{reason}" if reason else ""), on_log)


def _remark_failed(result: ClockinResult, reason: str, on_log: LogFn = None) -> ClockinResult:
    msg = f"备注/图片未提交成功（{reason}），不影响本次打卡结果"
    _log(on_log, f"[新版] {msg}", "WARNING")
    return ClockinResult(
        True, f"{result.message}；{msg}", detail=result.detail, api_version=result.api_version,
    )


# --------------------------------------------------------------------------- #
# 旧版打卡 1（原 old_clockin1 重构）
# --------------------------------------------------------------------------- #
def _old_clockin1(
    session: requests.Session,
    clockin_type: str,
    config: dict,
    on_log: LogFn = None,
) -> ClockinResult:
    """旧版页面 1 打卡。"""

    _log(on_log, "[旧版1] 获取页面...")
    try:
        resp = request_with_retry(
            session.get,
            "https://www.dgsx.chaoxing.com/form/mobile/signIndex",
        )
    except requests.exceptions.RequestException as e:
        return ClockinResult(False, f"[旧版1] 请求失败：{e}", api_version="old1")

    txt = resp.text
    if txt == "您还没有被分配实习计划。":
        return ClockinResult(False, "[旧版1] 未找到实习打卡任务", api_version="old1")
    if "用户登录状态异常，请重新登录！" in txt:
        return ClockinResult(False, "[旧版1] 登录失效", api_version="old1")

    # 正则健壮性修复：原脚本 .groups() 无匹配时直接抛 AttributeError
    try:
        plan_name = re.search(r"planName: '(.*)'", txt, re.I).group(1)
        page_type = re.search(r"type: '(.*)'", txt, re.I).group(1)
        sign_type = re.search(r"signType: '(.*)'", txt, re.I).group(1)
        work_address = re.search(
            r'<input type="hidden" id="workAddress" value="(.*)"/>', txt, re.I
        ).group(1)
        work_location = re.search(
            r'<input type="hidden" id="workLocation" value="(.*)">', txt, re.I
        ).group(1)
        allow_offset = re.search(
            r'<input type="hidden" id="allowOffset" value="(.*)"/>', txt, re.I
        ).group(1)
        sign_setting_id = re.search(
            r'<input type="hidden" id="signSettingId" value="(.*)"/>', txt, re.I
        ).group(1)
    except AttributeError:
        return ClockinResult(False, "[旧版1] 页面结构变化，无法解析", api_version="old1")

    # 修复：原脚本 type 从页面正则抓取，不受用户控制 → 改用参数
    # 修复：原脚本使用了未定义的 remark 变量
    payload = {
        "planName": plan_name,
        "type": clockin_type,
        "signType": sign_type,
        "address": work_address,
        "geolocation": work_location,
        "remark": config.get("remark", ""),
        "images": "",
        "offset": 0,
        "allowOffset": allow_offset,
        "signSettingId": sign_setting_id,
    }

    _log(on_log, "[旧版1] 提交打卡")
    try:
        # 非幂等写请求：不自动重试
        resp = request_with_retry(
            session.post,
            "https://www.dgsx.chaoxing.com/form/mobile/saveSign",
            data=payload,
            retry_on_timeout=False,
        )
    except requests.exceptions.RequestException as e:
        return ClockinResult(False, f"[旧版1] 提交请求网络异常，无法确认结果（{type(e).__name__}）", api_version="old1", unconfirmed=True)

    return _judge_submit_result(resp, "旧版1", "old1", "打卡", on_log)


# --------------------------------------------------------------------------- #
# 旧版打卡 2（原 old_clockin2 重构）
# --------------------------------------------------------------------------- #
def _old_clockin2(
    session: requests.Session,
    clockin_type: str,
    config: dict,
    on_log: LogFn = None,
) -> ClockinResult:
    """旧版页面 2 打卡。遍历学校站点查找可打卡的计划。
    站点遍历与提交都走克隆 session：wfwfid Cookie 只写入克隆，不污染主 session。"""

    probe = _clone_session(session)
    _log(on_log, "[旧版2] 获取用户站点...")
    try:
        resp = request_with_retry(
            probe.get,
            "https://i.chaoxing.com/base/cacheUserOrg",
        )
        sites = resp.json().get("site", [])
    except (requests.exceptions.RequestException, ValueError) as e:
        return ClockinResult(False, f"[旧版2] 获取站点失败：{e}", api_version="old2")

    for site in sites:
        fid = str(site.get("fid", ""))
        probe.cookies.set("wfwfid", fid)

        try:
            resp = request_with_retry(
                probe.get,
                "https://www.dgsx.chaoxing.com/mobile/clockin/show",
            )
        except requests.exceptions.RequestException:
            continue

        txt = resp.text
        if resp.status_code != 200:
            continue
        if "alert('请先登录');" in txt:
            continue
        if 'alert("实习计划已进入总结期或实习已终止，无法签到");' in txt:
            continue
        if "用户登录状态异常，请重新登录！" in txt:
            continue

        try:
            clockin_id = re.search(
                r'<input id="clockinId" type="hidden" value="(.*)">', txt, re.I
            ).group(1)
            recruit_id = re.search(
                r'<input type="hidden" id="recruitId" value="(.*)" />', txt, re.I
            ).group(1)
            pcid = re.search(
                r'<input type="hidden" id="pcid" value="(.*)" />', txt, re.I
            ).group(1)
            pcmajorid = re.search(
                r'<input type="hidden" id="pcmajorid" value="(.*)" />', txt, re.I
            ).group(1)
            should = re.search(
                r'''<dd class="should_bntover" selid="(.*)" workStart='(.*)' workEnd='(.*)'>''',
                txt, re.I,
            ).groups()
            work_start, work_end = should[1], should[2]
            allow_offset = re.search(
                r'<input type="hidden" id="allowOffset" value="(.*)"/>', txt, re.I
            ).group(1)
            change_location = re.search(
                r'<input type="text" name="location" id="location" value="(.*)" hidden/>', txt, re.I
            ).group(1)

            # offset 逻辑照搬原脚本
            if re.search(r'<input id="workLocation" type="hidden" >', txt, re.I) is not None:
                offset = "NaN"
            elif re.search(r'<input id="workLocation" type="hidden" value="(.*)">', txt, re.I) is None:
                offset = "NaN"
            else:
                offset = re.search(
                    r'<input id="workLocation" type="hidden" value="(.*)">', txt, re.I
                ).group(1)
        except AttributeError:
            continue

        # 修复：原脚本 type 硬编码为 0，下班打卡走旧版链路会静默失效
        payload = {
            "id": clockin_id,
            "type": int(clockin_type),      # 旧版接口要整数
            "recruitId": recruit_id,
            "pcid": pcid,
            "pcmajorid": pcmajorid,
            "address": config.get("address", ""),
            "geolocation": config.get("location", ""),
            "remark": config.get("remark", ""),
            "workStart": work_start,
            "workEnd": work_end,
            "images": "",
            "allowOffset": allow_offset,
            "offset": offset,
            "offduty": 0,
            "changeLocation": change_location,
        }

        _log(on_log, f"[旧版2] 提交打卡（站点 fid={fid}）")
        try:
            # 非幂等写请求：不自动重试
            resp = request_with_retry(
                probe.post,
                "https://www.dgsx.chaoxing.com/mobile/clockin/addclockin2",
                data=payload,
                retry_on_timeout=False,
            )
        except requests.exceptions.RequestException as e:
            return ClockinResult(False, f"[旧版2] 提交请求网络异常，无法确认结果（{type(e).__name__}）", api_version="old2", unconfirmed=True)

        return _judge_submit_result(resp, "旧版2", "old2", "打卡", on_log)

    return ClockinResult(False, "[旧版2] 未找到可用的实习打卡任务", api_version="old2")


# --------------------------------------------------------------------------- #
# 编排入口
# --------------------------------------------------------------------------- #
def _legacy_fallback_enabled(config: dict) -> bool:
    """是否允许新版失败后回退旧版 1/2 链路。默认关闭；只认 JSON true 或字符串 "1"/"true"/"yes"/"on"。"""
    return str(config.get("legacy_fallback", False)).strip().lower() in ("1", "true", "yes", "on")


def clockin_main(
    session: requests.Session,
    clockin_type: str,          # "0"=上班, "1"=下班
    config: dict,
    on_log: LogFn = None,
) -> ClockinResult:
    """
    打卡主流程：拉计划 → 解析目标 → 【加锁】幂等检查 → 新版 → （可选，默认关闭）旧版1 → 旧版2。
    """
    # 1. 拉取计划列表
    plans = fetch_plans(session, on_log)
    if plans is None:
        return ClockinResult(False, "登录失效，请重新登录")
    if not plans:
        return ClockinResult(False, "未找到实习打卡任务")

    # 2. 确定要打哪一个（D8）
    plan = resolve_target_plan(plans, config.get("planId", ""), on_log)
    if plan is None:
        return ClockinResult(False, "无法确定目标计划，请在配置中指定 planId")

    # 3. 幂等检查与提交必须在同一把锁内完成：
    #    GUI 手动打卡与任务计划静默打卡是两个进程，若都先读到"未打卡"再各自提交，就会重复打卡。
    try:
        with acquire_checkin_lock(on_log=on_log):
            return _clockin_locked(session, plan, clockin_type, config, on_log)
    except CheckinLockError as exc:
        _log(on_log, f"[锁] {exc}", "WARNING")
        return ClockinResult(False, str(exc))


def _clockin_locked(
    session: requests.Session,
    plan: ClockinPlan,
    clockin_type: str,
    config: dict,
    on_log: LogFn,
) -> ClockinResult:
    """持有打卡锁期间执行：幂等检查 → 提交链。"""
    # 幂等检查（D4）：上班打过只拦上班、下班打过只拦下班；未签到属于正常可打状态
    today_status = today_clockin_status(session, plan.plan_id, on_log)
    if not today_status.ok:
        if "登录失效" in today_status.error_msg:
            return ClockinResult(False, "登录失效，请重新登录")
        # 查询失败时无法确认是否已打卡，为防重复提交直接停止，不发任何打卡请求
        return ClockinResult(False, f"获取今日打卡状态失败（{today_status.error_msg}），为防重复提交已停止")

    already = _already_signed_result(clockin_type, today_status)
    if already is not None:
        _log(on_log, f"[幂等] {already.message}，跳过本次提交")
        return already

    # 4. 三段回退链
    #    · 成功 / 已打卡跳过 / 无法确认 / HTTP明确拒绝 / 登录失效 → 立即返回，不再回退
    #    · 其余情况 → 回退到下一条链路，并把各链路的原因与原始返回汇总到最终结果里
    attempts: list[str] = []
    details: list[str] = []

    result = _new_clockin(session, plan, clockin_type, config, on_log, today_status=today_status)
    attempts.append(result.message)
    if result.detail:
        details.append(f"[新版原始返回] {result.detail[:2000]}")
    if result.success or result.already_done or result.unconfirmed or result.no_fallback or "登录失效" in result.message:
        return result

    # 旧版回退默认关闭：旧版 1 使用页面抓取的地址而非用户配置地址，旧版 2 会遍历站点并改写 cookie，
    # 在新版业务失败后盲目回退可能以错误地址 / 错误站点写入真实考勤。
    if not _legacy_fallback_enabled(config):
        _log(on_log, f"[回退] 新版未成功（{result.message}），legacy_fallback 未开启，不再尝试旧版链路")
        return result

    _log(on_log, f"[回退] 新版未成功（{result.message}），尝试旧版页面1")
    result = _old_clockin1(session, clockin_type, config, on_log)
    attempts.append(result.message)
    if result.detail:
        details.append(f"[旧版1原始返回] {result.detail[:2000]}")
    if result.success or result.unconfirmed or result.no_fallback:
        return result

    _log(on_log, f"[回退] 旧版1未成功（{result.message}），尝试旧版页面2")
    result = _old_clockin2(session, clockin_type, config, on_log)
    attempts.append(result.message)
    if result.detail:
        details.append(f"[旧版2原始返回] {result.detail[:2000]}")
    if result.success or result.unconfirmed or result.no_fallback or "登录失效" in result.message:
        return result

    return ClockinResult(
        False, "；".join(attempts),
        detail="\n".join(details)[:6000], api_version=result.api_version,
    )
