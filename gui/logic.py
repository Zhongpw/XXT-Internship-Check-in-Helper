"""
GUI 的纯业务辅助函数（不 import PyQt5）。

把配置合并/校验、日志脱敏、后台任务函数集中在这里的好处：
  · 后台线程绝不触碰任何 Qt 控件，所有参数都在界面主线程收集好后传入
  · 可以在不启动 QApplication 的环境下做完整的离线单元测试
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable

from core import config as config_module
from core.amap import search_location as amap_search_location
from core.auth import login as default_login
from core.clockin import (
    ClockinPlan,
    ClockinResult,
    clockin_main as default_clockin_main,
    fetch_plans as default_fetch_plans,
)
from core.net import USER_AGENT

IMAGE_UPLOAD_URL = "https://sx.chaoxing.com/internship/usts/file"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}

LogFn = Callable[[str], None]


def redact_secret(text: str, secret: str) -> str:
    """把异常或接口错误信息里可能夹带的明文密码替换为 ***。"""
    text = str(text or "")
    return text.replace(secret, "***") if secret else text


def parse_picture_ids(text_or_list: Any) -> list[str]:
    """把图片输入框文本（逗号分隔或 JSON 数组）解析为 objectid 字符串列表。"""
    if isinstance(text_or_list, list):
        return [str(v).strip() for v in text_or_list if str(v).strip()]
    text = str(text_or_list or "").strip()
    if not text:
        return []
    if text.startswith("[") or text.startswith("{"):
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise ValueError("pictureAry 的 JSON 数组格式不正确") from exc
        if not isinstance(value, list):
            raise ValueError("pictureAry 必须是数组")
        return [str(v).strip() for v in value if str(v).strip()]
    return [part.strip() for part in text.replace("，", ",").split(",") if part.strip()]


def normalize_location(location_text: str) -> str:
    """校验“经度,纬度”并规范化为六位小数的 'lng,lat'。"""
    text = str(location_text or "").strip().replace("，", ",")
    parts = text.split(",")
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise ValueError("经纬度格式应为：经度,纬度（例如 113.733731,34.777027）")
    try:
        lng, lat = float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise ValueError("经纬度必须是数字（经度,纬度）") from exc
    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
        raise ValueError("经纬度超出有效范围（经度 -180~180，纬度 -90~90）")
    return f"{lng:.6f},{lat:.6f}"


def build_form_config(base_config: dict[str, Any], form_values: dict[str, Any]) -> dict[str, Any]:
    """
    合并界面字段与已有配置（保留未知的未来扩展字段）并做本地校验。
    不合法时抛出 ValueError；不修改传入的 base_config。
    """
    cfg = dict(base_config or {})
    for key in (
        "username", "password", "schoolid", "planId", "clockin_type_default",
        "remark", "address", "location", "amap_key",
    ):
        if key in form_values:
            cfg[key] = str(form_values[key] or "").strip() if key != "password" else str(form_values[key] or "")
    if "pictureAry" in form_values:
        cfg["pictureAry"] = parse_picture_ids(form_values["pictureAry"])

    missing = config_module.validate_config(cfg)
    if missing:
        labels = {
            "username": "账号", "password": "密码", "address": "详细地址", "location": "经纬度",
        }
        raise ValueError("请填写必填项：" + "、".join(labels.get(f, f) for f in missing))

    cfg["location"] = normalize_location(cfg["location"])
    cfg["clockin_type_default"] = str(cfg.get("clockin_type_default") or "0")
    if cfg["clockin_type_default"] not in ("0", "1"):
        raise ValueError("默认打卡类型只能是上班或下班")
    cfg.setdefault("remark", "")
    cfg.setdefault("planId", "")
    cfg.setdefault("schoolid", "")
    cfg.setdefault("amap_key", "")
    return cfg


# --------------------------------------------------------------------------- #
# 后台线程任务函数（只使用传入的普通 Python 参数，不接触界面控件）
# --------------------------------------------------------------------------- #
def run_clockin_job(
    cfg: dict[str, Any],
    clockin_type: str,
    log: LogFn,
    login_fn: Callable | None = None,
    clockin_fn: Callable | None = None,
) -> ClockinResult:
    """登录并执行一次打卡；登录失败返回 ClockinResult(success=False)。"""
    if clockin_type not in ("0", "1"):
        raise ValueError("clockin_type 只能是 '0' 或 '1'")
    login_fn = login_fn or default_login
    clockin_fn = clockin_fn or default_clockin_main

    log("正在登录学习通…")
    auth = login_fn(cfg["username"], cfg["password"], cfg.get("schoolid", ""))
    if not auth.ok or auth.session is None:
        return ClockinResult(False, f"登录失败：{auth.error_msg}")
    # 必须使用 auth.session（携带认证 cookie），而不是另建空 session
    return clockin_fn(auth.session, clockin_type, cfg, on_log=log)


def run_fetch_plans_job(
    username: str,
    password: str,
    schoolid: str,
    log: LogFn,
    login_fn: Callable | None = None,
    fetch_fn: Callable | None = None,
) -> list[ClockinPlan]:
    """登录并拉取实习计划列表；失败抛异常由 worker 捕获。"""
    if not username or not password:
        raise ValueError("请先填写账号和密码")
    login_fn = login_fn or default_login
    fetch_fn = fetch_fn or default_fetch_plans

    log("正在登录学习通…")
    auth = login_fn(username, password, schoolid)
    if not auth.ok or auth.session is None:
        raise RuntimeError(f"登录失败：{auth.error_msg}")
    plans = fetch_fn(auth.session, on_log=log)
    if plans is None:
        raise RuntimeError("获取实习计划失败：登录已失效或网络异常")
    if not plans:
        raise RuntimeError("当前账号下未找到实习计划")
    return plans


def run_upload_picture_job(
    username: str,
    password: str,
    schoolid: str,
    filepath: str,
    log: LogFn,
    login_fn: Callable | None = None,
) -> str:
    """上传打卡照片到学习通文件接口，返回 objectid。"""
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        raise ValueError("不支持的图片格式，请选择 jpg/png/gif/webp/bmp 图片")
    try:
        import filetype  # 可选增强校验；未安装时按扩展名兜底
        guessed = filetype.guess(filepath)
        if guessed is not None and guessed.extension.lower() not in ("jpg", "png", "gif", "webp", "bmp"):
            raise ValueError("文件内容不是有效图片")
    except ImportError:
        pass

    login_fn = login_fn or default_login
    log("正在登录以准备上传图片…")
    auth = login_fn(username, password, schoolid)
    if not auth.ok or auth.session is None:
        raise RuntimeError(f"登录失败：{auth.error_msg}")
    log("正在上传图片…")
    with open(filepath, "rb") as f:
        res = auth.session.post(
            IMAGE_UPLOAD_URL,
            headers={"User-Agent": USER_AGENT},
            files={"file": f},
            timeout=(5, 30),
        )
    if res.url != IMAGE_UPLOAD_URL:
        raise RuntimeError("上传被重定向，登录状态可能已失效")
    data = res.json()
    if data.get("result") != 0 or not data.get("data", {}).get("objectid"):
        raise RuntimeError(f"上传失败：{data.get('errorMsg', '返回中缺少 objectid')}")
    return str(data["data"]["objectid"])


def run_place_search_job(keyword: str, amap_key: str, city: str, search_fn: Callable | None = None) -> list:
    """高德 POI 搜索任务；无关键词时返回空列表。"""
    if not keyword.strip() or not amap_key.strip():
        return []
    search_fn = search_fn or amap_search_location
    return search_fn(keyword.strip(), amap_key.strip(), city=city.strip())
