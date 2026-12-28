"""
只读结构检查：打印计划详情 / 打卡配置 / 今日记录的字段结构（脱敏），不提交任何打卡。

用途：新版提交返回 HTTP 400 "无权限" 时，确认 core/clockin.py 组装提交参数所依赖的字段来源
（uid / cxid / recruitId / pcid / isontimesign）在当前账号下是否仍然成立，并给出可与手机端
抓包结果对照的字段清单。只发起 GET 请求，不写入任何文件，不输出 Cookie 值与个人信息的明文。

用法（在已激活的环境或项目根目录下）：
    python tools/inspect_plan.py            # 使用 config/config.json 中配置的账号与 planId
    python tools/inspect_plan.py --plan-id 12345
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.auth import login  # noqa: E402
from core.config import load_config_ex  # noqa: E402
from core.clockin import fetch_plans, resolve_target_plan  # noqa: E402
from core.net import request_with_retry  # noqa: E402

# 这些键的值视为个人信息 / 凭据，只显示长度；planName 是计划名称（日志中已出现），保留
SENSITIVE_KEY = re.compile(
    r"(uid|user|name|phone|mobile|address|location|longitude|latitude|email|token|secret|key|pwd|password|remark|picture)",
    re.I,
)
PLAIN_KEYS = {"planName", "recruitName", "companyName", "recruitNames", "signSetting", "typename", "jobTypeName", "internshipModeStr", "planBmRange", "belongTerm"}
# 这些是打卡规则配置（JSON 字符串），需要完整输出以便与官方客户端行为对照
FULL_KEYS = {"signSetting"}
MAX_DEPTH = 4


def mask_scalar(key: str, value) -> str:
    if value is None:
        return "None"
    if isinstance(value, bool):
        return repr(value)
    if isinstance(value, (int, float)):
        # 小整数多为状态位 / 配置（如 planStatus、offset、isZzsx），大整数多为 ID，只保留末 4 位
        return repr(value) if abs(value) < 10000 else f"***{str(value)[-4:]}"
    text = str(value)
    if key in FULL_KEYS:
        return repr(text)
    if key in PLAIN_KEYS or not SENSITIVE_KEY.search(key):
        return repr(text[:60])
    return f"<str len={len(text)}>"


def describe(obj, indent: str = "", key: str = "", depth: int = 0) -> None:
    pad = "  " * depth
    if isinstance(obj, dict):
        print(f"{pad}{key + ': ' if key else ''}dict({len(obj)})")
        if depth >= MAX_DEPTH:
            return
        for k, v in obj.items():
            describe(v, indent, str(k), depth + 1)
    elif isinstance(obj, list):
        print(f"{pad}{key + ': ' if key else ''}list(len={len(obj)})")
        if obj and depth < MAX_DEPTH:
            describe(obj[0], indent, "[0]", depth + 1)
    else:
        print(f"{pad}{key}: {type(obj).__name__} = {mask_scalar(key, obj)}")


def get_json(session, url: str):
    resp = request_with_retry(session.get, url)
    redirected = resp.url != url
    try:
        return resp, resp.json(), redirected
    except ValueError:
        return resp, None, redirected


def main() -> int:
    parser = argparse.ArgumentParser(description="只读检查计划详情 / 打卡配置 / 今日记录结构（不打卡）")
    parser.add_argument("--plan-id", default=None, help="覆盖配置中的 planId")
    args = parser.parse_args()

    config, err = load_config_ex()
    if err:
        print(f"[错误] 配置无法读取：{err}")
        return 2
    if not config.get("username") or not config.get("password"):
        print("[错误] 配置中缺少账号或密码")
        return 2

    auth = login(config["username"], config["password"], config.get("schoolid", ""))
    if not auth.ok:
        print(f"[错误] 登录失败：{auth.error_msg}")
        return 3
    session = auth.session
    cookie_names = sorted({str(c.name) for c in session.cookies})
    print("== 登录 ==  成功；Cookie 名称：", ", ".join(cookie_names) or "(无)")

    plans = fetch_plans(session)
    if plans is None:
        print("[错误] 计划列表无法获取（登录失效或非 JSON）")
        return 1
    plan = resolve_target_plan(plans, args.plan_id or str(config.get("planId", "") or ""))
    if plan is None:
        print("[错误] 无法确定目标计划，请用 --plan-id 指定")
        return 1
    print(f"== 计划 == planId={plan.plan_id}, planUserId=***{plan.plan_user_id[-4:]}, "
          f"状态={plan.plan_status}/{plan.sx_status}, plan.uid=***{plan.uid[-4:]}")

    detail_url = (f"https://sx.chaoxing.com/internship/planUser/getDataById"
                  f"?planId={plan.plan_id}&planUserId={plan.plan_user_id}")
    resp, detail, redirected = get_json(session, detail_url)
    print(f"== 计划详情 == HTTP {resp.status_code}, 重定向={redirected}, result={detail.get('result') if detail else None!r}, "
          f"errorMsg={(detail or {}).get('errorMsg')!r}")
    detail_data = (detail or {}).get("data") if isinstance(detail, dict) else None
    if isinstance(detail_data, dict):
        describe(detail_data, key="data")
    else:
        print("   data 不是字典，结构无法展开")

    cfg_url = f"https://sx.chaoxing.com/internship/dgsxpc/{plan.plan_id}"
    resp, cfg, redirected = get_json(session, cfg_url)
    print(f"== 打卡配置 dgsxpc == HTTP {resp.status_code}, 重定向={redirected}, result={cfg.get('result') if cfg else None!r}")
    cfg_data = (cfg or {}).get("data") if isinstance(cfg, dict) else None
    if isinstance(cfg_data, dict):
        describe(cfg_data, key="data")

    today_url = f"https://sx.chaoxing.com/internship/clockin-user/get/stu/{plan.plan_id}/date?date={time.strftime('%Y-%m-%d')}"
    resp, rec_resp, redirected = get_json(session, today_url)
    rec = rec_resp.get("data") if isinstance(rec_resp, dict) and isinstance(rec_resp.get("data"), dict) else None
    print(f"== 今日记录 == HTTP {resp.status_code}, 重定向={redirected}, result={rec_resp.get('result') if rec_resp else None!r}, "
          f"errorMsg={(rec_resp or {}).get('errorMsg')!r}, 有记录={rec is not None}")
    if rec:
        describe(rec, key="data")

    # ---- 与 core/clockin.py 组包逻辑一致性检查（只输出布尔值，不输出 ID 明文） ----
    print("== 组包参数来源核对 ==")
    periods = (detail_data or {}).get("userPeriods") or []
    period0 = periods[0] if periods and isinstance(periods[0], dict) else {}
    pur = period0.get("planUserRecruit") if isinstance(period0.get("planUserRecruit"), dict) else {}
    recruit_vo = pur.get("recruitVo") if isinstance(pur.get("recruitVo"), dict) else {}
    detail_uid = (detail_data or {}).get("uid")
    print(f"   plan.uid == detail.uid : {str(plan.uid) == str(detail_uid)}")
    if rec:
        print(f"   record.cxid == plan.uid : {str(rec.get('cxid')) == str(plan.uid)}")
    recruit_candidates = {
        "record.recruitId": rec.get("recruitId") if rec else None,
        "detail.recruitId": (detail_data or {}).get("recruitId"),
        "planUserRecruit.recruitId": pur.get("recruitId"),
        "recruitVo.recruitId": recruit_vo.get("recruitId"),
        "recruitVo.id": recruit_vo.get("id"),
    }
    present = {k: str(v) for k, v in recruit_candidates.items() if v not in (None, "")}
    print(f"   recruitId 候选来源：{sorted(present)}；全部一致：{len(set(present.values())) <= 1}")
    pcid_candidates = {
        "record.pcid": rec.get("pcid") if rec else None,
        "dgsxpc.id": (cfg_data or {}).get("id"),
        "recruitVo.pcid": recruit_vo.get("pcid"),
    }
    present_pcid = {k: str(v) for k, v in pcid_candidates.items() if v not in (None, "")}
    print(f"   pcid 候选来源：{sorted(present_pcid)}；全部一致：{len(set(present_pcid.values())) <= 1}")
    print(f"   isontimesign={(cfg_data or {}).get('isontimesign')!r} → 提交接口应为 "
          f"{'addclockin' if (cfg_data or {}).get('isontimesign') else 'addclockinOnceInDay'}")
    print("   userPeriods 数量：", len(periods))

    # ---- 打卡地点规则：定位校验相关的键（verifyAddress=1 时服务端会按 offset 校验距离） ----
    print("== 定位 / 签到规则相关字段 ==")
    import math

    def haversine_m(lng1, lat1, lng2, lat2) -> float:
        r = 6371000.0
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return 2 * r * math.asin(math.sqrt(a))

    def parse_coord(text) -> tuple[float, float] | None:
        m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", str(text or ""))
        return (float(m.group(1)), float(m.group(2))) if m else None

    try:
        my_coord = parse_coord(config.get("location", ""))
    except Exception:
        my_coord = None
    rule_key = re.compile(r"(sign|location|address|long|lati|offset|distance|work|canclockin|anywhere|verify)", re.I)
    for source_name, source in (("recruitVo", recruit_vo), ("dgsxpc", cfg_data or {})):
        for k, v in (source or {}).items():
            if not rule_key.search(str(k)):
                continue
            line = f"   {source_name}.{k} = {mask_scalar(str(k), v)}"
            coord = parse_coord(v) if isinstance(v, str) else None
            if coord and my_coord:
                line += f"  → 与配置坐标相距约 {haversine_m(my_coord[0], my_coord[1], coord[0], coord[1]):.0f} 米（offset={cfg_data.get('offset') if cfg_data else '?'}）"
            print(line)
    if isinstance(recruit_vo, dict):
        print("   recruitVo 全部键名：", ", ".join(sorted(map(str, recruit_vo.keys()))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
