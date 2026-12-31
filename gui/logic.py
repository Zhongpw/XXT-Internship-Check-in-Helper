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

import requests

from core import config as config_module
from core.amap import search_location as amap_search_location
from core.bark import normalize_bark_url, notify_clockin_result
from core.auth import login as default_login
from core.clockin import (
    ClockinPlan,
    ClockinResult,
    clockin_main as default_clockin_main,
    fetch_plans as default_fetch_plans,
)
from core.config import normalize_location
from core.net import post_file_no_retry
# 脱敏实现已下沉到 core/redact.py，这里保留同名引用供 MainWindow 继续使用 logic.redact_secret
from core.redact import redact_secret

IMAGE_UPLOAD_URL = "https://sx.chaoxing.com/internship/usts/file"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}

LogFn = Callable[[str], None]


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


# normalize_location 已下沉到 core/config.py，静默模式与 GUI 共用同一实现；
# 这里通过顶部 from core.config import normalize_location 保留 logic.normalize_location 名称。


def build_form_config(base_config: dict[str, Any], form_values: dict[str, Any]) -> dict[str, Any]:
    """
    合并界面字段与已有配置（保留未知的未来扩展字段）并做本地校验。
    不合法时抛出 ValueError；不修改传入的 base_config。
    """
    cfg = dict(base_config or {})
    for key in (
        "username", "password", "schoolid", "planId", "clockin_type_default",
        "remark", "address", "location", "amap_key", "bark_url",
    ):
        if key in form_values:
            cfg[key] = str(form_values[key] or "").strip() if key != "password" else str(form_values[key] or "")
    # Bark 链接去掉首尾空白与末尾 "/"，非 http/https 抛 ValueError（空值放行）
    cfg["bark_url"] = normalize_bark_url(str(cfg.get("bark_url") or ""))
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


DPAPI_87_SWITCH_TITLE = "当前系统无法使用 DPAPI 加密"
DPAPI_87_SWITCH_TEXT = (
    "保存失败：这台电脑拒绝了本程序的 DPAPI 调用（Windows 错误码 87），密码等敏感字段（含 Bark 链接）无法以 dpapi 方案加密保存。\n\n"
    "是否改用 keyfile 方案（在 %LOCALAPPDATA%\\XXT-CheckinHelper\\secret.key 生成随机密钥加密保存）？\n"
    "· 密码、Bark 链接等敏感字段仍以密文落盘，不会以明文保存\n"
    "· 密钥文件与你的 Windows 账户绑定，请勿删除或分享\n"
    "· 选择「否」则不保存，表单中填写的内容会保留"
)


def is_dpapi_87_error(message: str) -> bool:
    """保存错误是否为本机 DPAPI 被拒绝（错误 87）；只有这种情况才允许在界面上显式询问是否切换方案。"""
    return "错误码 87" in str(message or "")


def with_keyfile_store(cfg: dict[str, Any]) -> dict[str, Any]:
    """返回 secret_store=keyfile 的副本，不修改入参。"""
    return dict(cfg) | {"secret_store": "keyfile"}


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
        err_msg = f"登录失败：{auth.error_msg}"
        # 推送必须在打卡结果已确定之后、且在 clockin_main 打卡锁之外执行
        notify_clockin_result(cfg, None, clockin_type, "gui", on_log=log, login_error=err_msg)
        return ClockinResult(False, err_msg)
    # 必须使用 auth.session（携带认证 cookie），而不是另建空 session
    result = clockin_fn(auth.session, clockin_type, cfg, on_log=log)
    notify_clockin_result(cfg, result, clockin_type, "gui", on_log=log)
    return result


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
    # 走 core/net.py 统一封装：上传为写操作，超时不自动重试
    try:
        res = post_file_no_retry(auth.session, IMAGE_UPLOAD_URL, filepath)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError(f"上传请求网络异常（{type(exc).__name__}），请手动核对图片列表后再试") from exc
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
