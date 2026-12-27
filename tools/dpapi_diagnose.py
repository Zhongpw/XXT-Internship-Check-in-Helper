"""
DPAPI 最小诊断脚本（只读、不改任何配置）。运行:
    python tools/dpapi_diagnose.py

逐项核对 CryptProtectData / CryptUnprotectData 的 ctypes 绑定，并与 .NET ProtectedData 交叉验证，
用于区分"代码绑定问题"与"当前进程 / 系统策略限制"。不打印任何配置内容，只打印调用结果与错误码。
"""
from __future__ import annotations

import base64
import ctypes
import os
import platform
import struct
import sys
from ctypes import wintypes


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def blob(data: bytes) -> tuple[DATA_BLOB, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def load(dll_name: str, use_last_error: bool):
    if use_last_error:
        lib = ctypes.WinDLL(dll_name, use_last_error=True)
    else:
        lib = ctypes.WinDLL(dll_name)
    k32 = ctypes.WinDLL("kernel32")
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p
    return lib, k32


def protect(data: bytes, *, argtypes: bool, use_last_error: bool, flags: int) -> tuple[bool, int, bytes]:
    lib, k32 = load("crypt32", use_last_error)
    f = lib.CryptProtectData
    f.restype = wintypes.BOOL
    if argtypes:
        f.argtypes = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(DATA_BLOB),
                      ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
    src, _b = blob(data)
    out = DATA_BLOB()
    ctypes.set_last_error(0)
    ok = bool(f(ctypes.byref(src), None, None, None, None, flags, ctypes.byref(out)))
    err = ctypes.get_last_error() if use_last_error else ctypes.GetLastError()
    cipher = b""
    if ok:
        cipher = ctypes.string_at(out.pbData, out.cbData)
        k32.LocalFree(out.pbData)
    return ok, err, cipher


def unprotect(cipher: bytes, *, use_last_error: bool) -> tuple[bool, int, bytes]:
    lib, k32 = load("crypt32", use_last_error)
    f = lib.CryptUnprotectData
    f.restype = wintypes.BOOL
    f.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(DATA_BLOB),
                  ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
    src, _b = blob(cipher)
    out = DATA_BLOB()
    ctypes.set_last_error(0)
    ok = bool(f(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)))
    err = ctypes.get_last_error() if use_last_error else ctypes.GetLastError()
    plain = b""
    if ok:
        plain = ctypes.string_at(out.pbData, out.cbData)
        k32.LocalFree(out.pbData)
    return ok, err, plain


def main() -> int:
    print("== 环境 ==")
    print("python:", sys.version.split()[0], "| 位数:", struct.calcsize("P") * 8, "bit |", sys.executable)
    print("os:", platform.platform())
    print("sizeof(DATA_BLOB):", ctypes.sizeof(DATA_BLOB), "| 对齐:", DATA_BLOB.pbData.offset, "(64 位下应为 8)")

    data = "hello-dpapi".encode("utf-8")
    print(f"\n== CryptProtectData（输入 {len(data)} 字节）==")
    ok_any = False
    for argtypes in (True, False):
        for flags in (0x0, 0x1):
            ok, err, _ = protect(data, argtypes=argtypes, use_last_error=True, flags=flags)
            print(f"  argtypes={argtypes!s:5} flags=0x{flags:x} -> ok={ok} GetLastError={err}")
            ok_any |= ok
    ok, err, cipher = protect(data, argtypes=True, use_last_error=False, flags=0x0)
    print(f"  use_last_error=False 经典写法 -> ok={ok} GetLastError={err}")

    print("\n== 交叉验证：用 Python 解密 .NET 生成的密文 ==")
    dotnet_b64 = os.environ.get("DPAPI_DOTNET_BLOB")
    if dotnet_b64:
        ok, err, plain = unprotect(base64.b64decode(dotnet_b64), use_last_error=True)
        print(f"  CryptUnprotectData(.NET blob) -> ok={ok} GetLastError={err} plain={plain!r}")
    else:
        print("  （未提供 DPAPI_DOTNET_BLOB，跳过；见下方 PowerShell 命令）")

    print("\n== DPAPI 主密钥目录可访问性（只列目录名，不读内容）==")
    appdata = os.environ.get("APPDATA", "")
    protect_dir = os.path.join(appdata, "Microsoft", "Protect")
    try:
        print("  ", protect_dir, "->", os.listdir(protect_dir))
    except OSError as exc:
        print("  无法访问", protect_dir, "->", exc)

    print("\n== 结论 ==")
    print("  Python 侧 CryptProtectData:", "可用" if ok_any else "失败")
    return 0 if ok_any else 1


if __name__ == "__main__":
    sys.exit(main())
