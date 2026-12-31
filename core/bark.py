"""
Bark 推送模块（iPhone 通知）。

仅在用户配置了 bark_url 时推送；任何网络超时、非预期响应、非法链接等异常一律记 WARNING 并返回失败，
绝不向外抛出、不影响打卡结果、静默模式退出码或失败弹窗逻辑。
本模块只依赖 core/net.py、core/logging.py、core/redact.py，供 GUI 与静默模式共同使用。
"""
from __future__ import annotations

from typing import Any, Callable
from urllib.parse import urlsplit

from core.logging import log_message
from core.net import make_session, request_with_retry
from core.redact import redact_secret

BARK_TIMEOUT = (3, 5)  # 连接 3 秒 / 读取 5 秒
BARK_GROUP = "学习通实习打卡"

ADVICE_TEXT = "请在学习通 App 中手动核对今日打卡记录"


# Bark 推送路径中的占位参数段（用于识别 .../<key>/title/body 这类后缀）
_BARK_PUSH_PATH_WORDS = frozenset({"title", "body", "subtitle", "标题", "内容", "副标题"})


def normalize_bark_url(url: str) -> str:
    """
    规范化 Bark 推送链接：
      · 去首尾空白与末尾 '/'；非空且非 http/https 开头时抛 ValueError（空值放行）；
      · 完整保留路径（含自建服务器子路径前缀，如 /bark/key2 保持不变）；
      · 去掉查询参数（?...）与片段（#...），并剥离密钥之后的推送参数占位后缀
        （如 .../<key>/title/body 中的末尾 title/body 段）；判断只看末尾占位词，不假设第 1 段就是密钥；
      · 路径中没有任何非空段（缺少设备密钥）时抛 ValueError。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if not text.lower().startswith(("http://", "https://")):
        raise ValueError("Bark 链接必须以 http:// 或 https:// 开头")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise ValueError("Bark 链接格式不正确") from exc
    if not parts.netloc:
        raise ValueError("Bark 链接缺少服务器地址")

    segments = [seg for seg in parts.path.split("/") if seg]
    # 从末尾剥离推送参数段（至少保留 1 段密钥），不动路径前缀
    while len(segments) > 1 and segments[-1].lower() in _BARK_PUSH_PATH_WORDS:
        segments.pop()

    if not segments:
        raise ValueError("Bark 链接缺少设备密钥，应形如 https://api.day.app/<device_key>")

    prefix = f"{parts.scheme.lower()}://{parts.netloc}"
    return prefix + "/" + "/".join(segments)


def mask_bark_url(url: str) -> str:
    """返回 'https://api.day.app/***abcd' 形式（保留域名与末 4 位），供日志脱敏使用。"""
    text = str(url or "").strip().rstrip("/")
    try:
        parts = urlsplit(text)
        if parts.scheme and parts.netloc:
            path = parts.path.lstrip("/")
            tail = path[-4:] if path else ""
            return f"{parts.scheme}://{parts.netloc}/***{tail}"
    except Exception:  # noqa: BLE001 —— 脱敏兜底绝不出错
        pass
    return "***"


def _write_log(on_log: Callable | None, msg: str, level: str = "INFO") -> None:
    """写日志：优先使用调用方传入的 on_log，未提供时使用 core/logging.log_message。"""
    try:
        if on_log is None:
            log_message(msg, level)
        else:
            try:
                on_log(msg, level)
            except TypeError:
                on_log(msg)
    except Exception:  # noqa: BLE001 —— 日志失败不影响主流程
        pass


def _sanitize(text: Any, cfg: dict | None, url: str) -> str:
    """把文本中可能夹带的 Bark 完整链接（含设备密钥）与登录密码替换为脱敏形式。"""
    s = str(text or "")
    masked = mask_bark_url(url)
    for item in {str((cfg or {}).get("bark_url") or "").strip(), str(url or "").strip()}:
        if item:
            s = s.replace(item, masked)
    return redact_secret(s, str((cfg or {}).get("password") or ""))


def send_bark_notification(
    cfg: dict,
    title: str,
    body: str,
    level: str = "active",
    on_log: Callable | None = None,
) -> tuple[bool, str]:
    """
    向配置的 Bark 链接发送一条 JSON 推送。
    返回 (ok, error_message)：未配置 bark_url 时直接返回 (True, "")，不发任何网络请求。
    任何异常只记 WARNING 并返回 (False, 原因)，绝不抛出。
    """
    try:
        raw_url = str((cfg or {}).get("bark_url") or "").strip()
        if not raw_url:
            return True, ""
        try:
            url = normalize_bark_url(raw_url)
        except ValueError as exc:
            reason = str(exc)
            _write_log(on_log, f"[bark] {reason}（链接已隐藏）", "WARNING")
            return False, reason

        payload = {
            "title": str(title or ""),
            "body": str(body or ""),
            "group": BARK_GROUP,
            "level": str(level or "active"),
        }
        masked_url = mask_bark_url(url)
        try:
            with make_session() as session:
                resp = request_with_retry(
                    session.post,
                    url,
                    json=payload,
                    timeout=BARK_TIMEOUT,
                    retries=2,
                    backoff=1.0,
                    retry_on_timeout=True,
                )
        except Exception as exc:  # noqa: BLE001 —— 网络异常一律降级为 WARNING
            reason = _sanitize(f"Bark 请求异常（{type(exc).__name__}）：{exc}", cfg, url)
            _write_log(on_log, f"[bark] 推送失败：{reason}（{masked_url}）", "WARNING")
            return False, reason

        status_code = getattr(resp, "status_code", "?")
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001 —— 非 JSON 响应按失败处理
            data = None

        if isinstance(data, dict) and data.get("code") == 200:
            _write_log(on_log, f"[bark] 推送成功（{masked_url}）", "INFO")
            return True, ""

        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("message") or data.get("msg") or "")
        reason = _sanitize(detail or f"Bark 服务端未返回成功（HTTP {status_code}）", cfg, url)
        _write_log(on_log, f"[bark] 推送失败：{reason}（{masked_url}）", "WARNING")
        return False, reason
    except Exception as exc:  # noqa: BLE001 —— 模块级兜底：绝不抛出
        reason = f"Bark 推送内部异常（{type(exc).__name__}）"
        try:
            log_message(f"[bark] {reason}，已忽略", "WARNING")
        except Exception:  # noqa: BLE001
            pass
        return False, reason


def notify_clockin_result(
    cfg: dict,
    result: Any,
    clockin_type: str,
    source: str,
    on_log: Callable | None = None,
    login_error: str = "",
    exception_text: str = "",
) -> None:
    """
    按打卡结果映射标题 / level / body 并发送 Bark 通知（result 为 None 且 login_error 非空表示登录失败；
    exception_text 非空用于静默模式 main() 兜底异常）。用 getattr 读字段避免与 core/clockin.py 循环 import。
    任何情况下都不抛出异常，bark_url 为空时直接返回。
    """
    try:
        if not str((cfg or {}).get("bark_url") or "").strip():
            return

        shift = "下班" if str(clockin_type) == "1" else "上班"
        source_text = "手动打卡" if source == "gui" else "定时打卡"
        need_advice = False

        if exception_text:
            title, level = "❌ 打卡程序异常", "timeSensitive"
            message, need_advice = exception_text, True
        elif login_error or result is None:
            title, level = "❌ 登录失败", "timeSensitive"
            message = login_error or str(getattr(result, "message", "") or "登录失败")
            need_advice = True
        else:
            already_done = bool(getattr(result, "already_done", False))
            unconfirmed = bool(getattr(result, "unconfirmed", False))
            success = bool(getattr(result, "success", False))
            message = str(getattr(result, "message", "") or "")
            if already_done:
                title, level = "ℹ️ 今日已打卡", "passive"
            elif unconfirmed:
                title, level = "⚠️ 打卡结果待确认", "timeSensitive"
                need_advice = True
            elif success:
                title, level = f"✅ {shift}打卡成功", "active"
            else:
                title, level = "❌ 打卡失败", "timeSensitive"
                need_advice = True

        password = str((cfg or {}).get("password") or "")
        safe_message = redact_secret(message, password)
        body = f"{safe_message}\n班次：{shift}｜来源：{source_text}"
        if need_advice:
            body = f"{body}\n{ADVICE_TEXT}"

        send_bark_notification(cfg, title, body, level=level, on_log=on_log)
    except Exception:  # noqa: BLE001 —— 推送绝不阻塞打卡流程
        try:
            log_message("[bark] 推送通知异常已忽略", "WARNING")
        except Exception:  # noqa: BLE001
            pass
