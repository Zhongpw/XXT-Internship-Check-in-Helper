"""
敏感字段保护 —— 两种可配置的落盘加密方案（均不引入第三方依赖），由 config 的 secret_store 选择：
  · "dpapi"（默认）：Windows DPAPI（ctypes 调用 crypt32）。落盘格式 "dpapi:" + base64
      仅能由加密时的 Windows 账户解密；其它账户 / 机器上的 config.json 无法解密，会得到明确可读的错误。
      非 Windows 平台无法加密：保留明文并由调用方记录 WARNING（本项目仅面向 Windows）。
  · "keyfile"：随机 32 字节密钥文件 + HMAC-SHA256 计数器流加密（encrypt-then-MAC）。
      落盘格式 "keyfile:" + base64(nonce ‖ 密文 ‖ tag)。
      密钥文件位于用户目录 %LOCALAPPDATA%\\XXT-CheckinHelper\\secret.key（不在项目目录 / logs/ 下，
      不会被一起打包、提交或分享）。安全代价：拿到该文件的人即可解密；它防的是"配置文件被单独拷走 /
      误提交"，不防拥有当前 Windows 账户权限的人。

两种方案都不会静默降级为明文：加密失败由调用方拒绝保存并给出可读错误。
旧版明文配置仍可读取，由 core/config.load_config_ex() 按当前 secret_store 自动迁移为密文；
已在另一种方案下加密的密文也能读取（按前缀分派解密），并在下一次加载时迁移为当前方案。
"""
from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import hmac
import os
import sys
from ctypes import wintypes

DPAPI_PREFIX = "dpapi:"
KEYFILE_PREFIX = "keyfile:"
SECRET_STORES = ("dpapi", "keyfile")
DEFAULT_SECRET_STORE = "dpapi"

_CRYPTPROTECT_UI_FORBIDDEN = 0x1  # 禁止弹出任何 UI

DPAPI_UNAVAILABLE_MSG = "当前平台不支持 DPAPI，密码将以明文保存"
DPAPI_87_HINT = (
    "Win32 错误码 87：DPAPI 参数无效或当前系统拒绝了本进程的 DPAPI 调用。"
    "可在 config.json 中设置 \"secret_store\": \"keyfile\" 改用密钥文件方案，"
    "或运行 python tools/dpapi_diagnose.py 复测"
)
KEYFILE_DIR_NAME = "XXT-CheckinHelper"
KEYFILE_NAME = "secret.key"
_KEYFILE_HEADER = "XXT-CHECKIN-SECRET-KEY v1"
_NONCE_LEN = 16
_TAG_LEN = 32


class SecretDecryptError(Exception):
    """加密 / 解密失败。message 为可直接展示给用户的可读文本。"""


# --------------------------------------------------------------------------- #
# 方案选择
# --------------------------------------------------------------------------- #

def normalize_secret_store(value: object) -> str:
    """返回合法的 secret_store；缺省为 dpapi。非法取值抛 ValueError（不静默回退）。"""
    text = "" if value is None else str(value).strip().lower()
    if not text:
        return DEFAULT_SECRET_STORE
    if text not in SECRET_STORES:
        raise ValueError(f'secret_store 取值无效（"{value}"），仅支持 "dpapi" 或 "keyfile"')
    return text


def expected_prefix(store: str) -> str:
    return KEYFILE_PREFIX if store == "keyfile" else DPAPI_PREFIX


# --------------------------------------------------------------------------- #
# Windows DPAPI
# --------------------------------------------------------------------------- #

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def is_dpapi_available() -> bool:
    return sys.platform == "win32"


def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    return blob, buf


def _call(func_name: str, data: bytes) -> bytes:
    if not is_dpapi_available():
        raise SecretDecryptError(DPAPI_UNAVAILABLE_MSG)
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        func = getattr(crypt32, func_name)
    except (OSError, AttributeError) as exc:
        raise SecretDecryptError(f"无法加载 crypt32（{exc}）") from exc

    descr_type = (
        ctypes.POINTER(wintypes.LPWSTR)
        if func_name == "CryptUnprotectData"
        else wintypes.LPCWSTR
    )
    func.argtypes = [
        ctypes.POINTER(_DataBlob), descr_type, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    func.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    src, _src_buf = _blob(data)
    out = _DataBlob()
    # Win32 签名：pDataIn, szDataDescr/ppszDataDescr, pOptionalEntropy, pvReserved, pPromptStruct, dwFlags, pDataOut
    ok = func(ctypes.byref(src), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        code = ctypes.get_last_error()
        if code == 87:
            hint = DPAPI_87_HINT
        elif func_name == "CryptUnprotectData":
            hint = "数据不是由当前 Windows 账户加密，或文件已损坏"
        else:
            hint = "系统拒绝加密"
        raise SecretDecryptError(f"{func_name} 失败（{hint}）")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


# --------------------------------------------------------------------------- #
# 密钥文件方案
# --------------------------------------------------------------------------- #

def keyfile_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, KEYFILE_DIR_NAME)


def keyfile_path() -> str:
    return os.path.join(keyfile_dir(), KEYFILE_NAME)


def _read_key_file(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            lines = f.read().split(b"\n")
    except OSError as exc:
        raise SecretDecryptError(f"无法读取密钥文件（{path}：{exc}）") from exc
    try:
        if lines[0].strip() != _KEYFILE_HEADER.encode("ascii"):
            raise ValueError("文件头不匹配")
        key = base64.b64decode(lines[1].strip(), validate=True)
        if len(key) != 32:
            raise ValueError("密钥长度不是 32 字节")
        return key
    except (IndexError, ValueError, binascii.Error) as exc:
        raise SecretDecryptError(
            f"密钥文件已损坏或不是本程序的密钥文件（{path}）。"
            "请删除该文件后在界面中重新填写密码并保存（已有的 keyfile: 密文将无法解密）"
        ) from exc


def _load_or_create_key(create: bool) -> bytes:
    path = keyfile_path()
    if not os.path.exists(path):
        if not create:
            raise SecretDecryptError(
                f"找不到密钥文件（{path}），无法解密。请恢复该文件，或在界面中重新填写密码并保存"
            )
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # O_EXCL：GUI 与静默任务同时首次运行时，只有一个进程能创建密钥，另一个读取已创建的那把
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return _read_key_file(path)
        except OSError as exc:
            raise SecretDecryptError(f"无法创建密钥文件（{path}：{exc}）") from exc
        try:
            with os.fdopen(fd, "wb") as f:
                f.write((_KEYFILE_HEADER + "\n").encode("ascii"))
                f.write(base64.b64encode(os.urandom(32)))
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            raise SecretDecryptError(f"写入密钥文件失败（{path}：{exc}），请检查目录权限后重试") from exc
    return _read_key_file(path)


def _hmac_stream(key: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _keyfile_encrypt(plain: bytes) -> bytes:
    key = _load_or_create_key(create=True)
    nonce = os.urandom(_NONCE_LEN)
    enc_key = hmac.new(key, b"enc" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(key, b"mac" + nonce, hashlib.sha256).digest()
    stream = _hmac_stream(enc_key, len(plain))
    cipher = bytes(p ^ s for p, s in zip(plain, stream))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return nonce + cipher + tag


def _keyfile_decrypt(raw: bytes) -> bytes:
    if len(raw) < _NONCE_LEN + _TAG_LEN:
        raise SecretDecryptError("密文长度不合法，数据已损坏")
    nonce, cipher, tag = raw[:_NONCE_LEN], raw[_NONCE_LEN:-_TAG_LEN], raw[-_TAG_LEN:]
    key = _load_or_create_key(create=False)
    mac_key = hmac.new(key, b"mac" + nonce, hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest(), tag):
        raise SecretDecryptError("密文校验失败：密钥文件与加密时不匹配，或数据已被篡改")
    enc_key = hmac.new(key, b"enc" + nonce, hashlib.sha256).digest()
    stream = _hmac_stream(enc_key, len(cipher))
    return bytes(c ^ s for c, s in zip(cipher, stream))


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #

def protect_secret(plain: str, store: str = DEFAULT_SECRET_STORE) -> str:
    """
    按方案加密为可写入 JSON 的字符串。空值原样返回。
    dpapi 方案在非 Windows 平台返回明文（调用方负责告警）；keyfile 方案任何失败都抛 SecretDecryptError。
    """
    plain = "" if plain is None else str(plain)
    if not plain:
        return ""
    if normalize_secret_store(store) == "keyfile":
        return KEYFILE_PREFIX + base64.b64encode(_keyfile_encrypt(plain.encode("utf-8"))).decode("ascii")
    if not is_dpapi_available():
        return plain
    return DPAPI_PREFIX + base64.b64encode(_call("CryptProtectData", plain.encode("utf-8"))).decode("ascii")


def unprotect_secret(stored: str, field_name: str = "") -> tuple[str, str]:
    """
    解密落盘值（按前缀分派，与当前 secret_store 无关）。返回 (明文, 错误信息)；错误信息非空时明文为空串。
    兼容旧版明文：不带任何已知前缀的值原样返回。
    """
    stored = "" if stored is None else str(stored)
    if not stored:
        return "", ""
    if stored.startswith(DPAPI_PREFIX):
        try:
            raw = base64.b64decode(stored[len(DPAPI_PREFIX):], validate=True)
            value = _call("CryptUnprotectData", raw)
        except (ValueError, SecretDecryptError) as exc:
            reason = exc if isinstance(exc, SecretDecryptError) else f"密文不是合法 base64（{exc}）"
            return "", _decrypt_error(field_name, f"{reason}。该配置可能由其他 Windows 账户加密，或当前系统拒绝 DPAPI 调用")
    elif stored.startswith(KEYFILE_PREFIX):
        try:
            raw = base64.b64decode(stored[len(KEYFILE_PREFIX):], validate=True)
            value = _keyfile_decrypt(raw)
        except (ValueError, SecretDecryptError) as exc:
            reason = exc if isinstance(exc, SecretDecryptError) else f"密文不是合法 base64（{exc}）"
            return "", _decrypt_error(field_name, f"{reason}。密钥文件丢失或更换后，旧的 keyfile: 密文无法恢复")
    else:
        return stored, ""  # 旧版明文配置
    try:
        return value.decode("utf-8"), ""
    except UnicodeDecodeError:
        return "", _decrypt_error(field_name, "解密结果不是有效 UTF-8 文本")


def _decrypt_error(field_name: str, reason: str) -> str:
    where = f"配置中的 {field_name}" if field_name else "配置"
    return f"无法解密{where}（{reason}）。请在「打卡助手.exe」中重新填写并保存。"
