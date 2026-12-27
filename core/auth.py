"""
登录模块：创建认证 session。

对应原脚本 clockin_main() 中的：
    session.post('https://passport2.chaoxing.com/api/login?name=...&pwd=...')
现改为 params= 交给 requests 做 URL 编码，不再手工拼接查询串。
"""
from __future__ import annotations

import requests

from core.net import make_session, request_with_retry

LOGIN_URL = "https://passport2.chaoxing.com/api/login"


class AuthResult:
    """登录结果。"""
    __slots__ = ("ok", "session", "error_msg")

    def __init__(self, ok: bool, session: requests.Session | None = None, error_msg: str = ""):
        self.ok = ok
        self.session = session
        self.error_msg = error_msg


def login(username: str, password: str, schoolid: str = "") -> AuthResult:
    """
    登录学习通，返回携带认证 cookie 的 session。
    网络异常时返回 error_msg，不抛出。
    """
    session = make_session()
    # 用 params 交给 requests 编码：含 & + = # % 等字符的密码不会再截断查询串
    params = {"name": username, "pwd": password, "schoolid": schoolid, "verify": "0"}

    try:
        resp = request_with_retry(session.post, LOGIN_URL, params=params)
        data = resp.json()
    except requests.exceptions.RequestException as e:
        # requests 的异常文本会带完整请求 URL（含 pwd=），不能原样返回；
        # 只保留异常类型名，调用方写入日志 / 弹窗前还需经 redact_secret 脱敏
        return AuthResult(False, error_msg=f"登录请求失败：{type(e).__name__}")
    except ValueError:
        return AuthResult(False, error_msg="登录响应不是有效 JSON")

    if data.get("result"):
        return AuthResult(True, session=session)
    return AuthResult(False, error_msg=data.get("errorMsg", "登录失败，请检查账号密码"))
