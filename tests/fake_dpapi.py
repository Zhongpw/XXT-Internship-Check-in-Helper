"""
测试用假 DPAPI：不依赖当前进程能否真正调用 crypt32，让配置加密 / 迁移 / 解密失败等逻辑可离线确定性验证。

真实 DPAPI 往返由 tests/test_p1_engineering.DpapiRealRoundTripTest 单独覆盖（环境不可用时 skip 并说明）。
"""
from __future__ import annotations

from unittest import mock

from core import secrets

_MARK = b"FAKE\x00"


def fake_call(func_name: str, data: bytes) -> bytes:
    if func_name == "CryptProtectData":
        return _MARK + data
    if not data.startswith(_MARK):
        raise secrets.SecretDecryptError(
            "CryptUnprotectData 失败（Win32 错误码 13）：数据不是由当前 Windows 账户加密，或文件已损坏"
        )
    return data[len(_MARK):]


def patch_fake_dpapi() -> mock._patch["secrets._call"]:  # type: ignore[name-defined]
    return mock.patch.object(secrets, "_call", side_effect=fake_call)
