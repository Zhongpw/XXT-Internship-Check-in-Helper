"""
脱敏工具 —— 全项目共用。

把可能夹带明文密码的文本（异常信息、接口错误、弹窗内容）替换为 ***。
GUI、静默模式、CLI 三个入口在写日志 / 写 last_error.txt / 弹窗前都必须经过这里。
"""
from __future__ import annotations


def redact_secret(text: str, secret: str) -> str:
    """把异常或接口错误信息里可能夹带的明文密码替换为 ***。"""
    text = str(text or "")
    return text.replace(secret, "***") if secret else text
