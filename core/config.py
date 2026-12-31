"""
配置加载 / 保存 / 校验。

字段说明见 config/config.example.json。

安全约定：
  · password / amap_key / bark_url 落盘前加密（core/secrets.py），读取时按密文前缀解密；加密方案由
    secret_store 选择："dpapi"（默认，Windows DPAPI）或 "keyfile"（用户目录随机密钥文件）。
    旧版明文配置可正常读取，并在下一次加载 / 保存时自动迁移为当前方案的密文；
    已用另一方案加密的密文同样可读，并在下一次加载时迁移为当前方案。
    任何方案加密失败都拒绝保存（不会静默降级为明文）并给出可读错误。
  · 保存采用"写临时文件 + os.replace"原子替换：GUI 保存与静默任务并发时不会读到半截文件。
  · 解析失败不再 print（无控制台 exe 中 print 会丢失），而是写入 logs/ 并通过 load_config_ex 返回可读错误。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from core.paths import CONFIG_PATH
from core.logging import log_message
from core.secrets import (
    DPAPI_PREFIX, KEYFILE_PREFIX, DEFAULT_SECRET_STORE, expected_prefix, is_dpapi_available,
    normalize_secret_store, protect_secret, unprotect_secret,
)

# 全部可配置字段及其默认值（新用户拿到的空配置）
DEFAULT_CONFIG: dict[str, Any] = {
    "username": "",
    "password": "",
    "schoolid": "",
    "address": "",
    "location": "",
    "remark": "",
    "pictureAry": [],
    # --- 以下为桌面软件新增字段 ---
    "planId": "",          # 目标实习计划 ID；空则自动选"唯一进行中"的计划
    "amap_key": "",        # 高德 API Key；留空则选址退化为纯手动
    "bark_url": "",        # Bark 推送链接（可选）；留空不推送，落盘加密保存
    "clockin_type_default": "0",   # 静默模式默认打卡类型：0=上班 1=下班
    "legacy_fallback": False,      # 新版提交业务失败后是否回退旧版 1/2 链路；默认关闭
    "secret_store": DEFAULT_SECRET_STORE,  # 敏感字段落盘加密方案："dpapi"（默认）| "keyfile"
}

# 必填字段（缺失则打卡无法执行）
REQUIRED_FIELDS = ("username", "password", "address", "location")

# 落盘时加密的敏感字段
SECRET_FIELDS = ("password", "amap_key", "bark_url")


def normalize_location(location_text: Any) -> str:
    """校验"经度,纬度"并规范化为六位小数的 'lng,lat'；GUI 与静默模式共用同一实现。"""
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


def _tmp_path() -> str:
    return CONFIG_PATH + ".tmp"


def _remove_tmp() -> None:
    try:
        os.remove(_tmp_path())
    except OSError:
        pass


def _atomic_replace(tmp: str, dest: str, attempts: int = 20, delay: float = 0.05) -> None:
    """
    Windows 下若另一进程正好用 open() 读着目标文件（未加 FILE_SHARE_DELETE），
    os.replace 会抛 PermissionError（WinError 5）。读者只是瞬时持有句柄，短暂重试即可成功；
    重试耗尽仍失败则把异常抛给调用方（旧文件保持完好）。
    """
    for attempt in range(1, attempts + 1):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(delay)


def _read_text(path: str, attempts: int = 20, delay: float = 0.05) -> str:
    """
    Windows 下 os.replace 目标文件的瞬间，读者 open() 可能得到 PermissionError（WinError 5）。
    写入侧已对 PermissionError 重试；读取侧同样短暂重试，耗尽后把异常抛给调用方按读取失败处理。
    """
    for attempt in range(1, attempts + 1):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def load_config_ex() -> tuple[dict[str, Any], str]:
    """
    加载配置。返回 (config, error_message)。
    error_message 非空表示配置不可用（读取失败 / JSON 损坏 / 密文无法解密），已写入 logs/。
    缺失字段用默认值补齐；文件不存在则返回全默认且无错误。
    """
    config = DEFAULT_CONFIG.copy()
    try:
        raw = _read_text(CONFIG_PATH)
    except FileNotFoundError:
        return config, ""
    except (OSError, UnicodeDecodeError) as exc:
        error = f"无法读取配置文件 {CONFIG_PATH}：{exc}"
        log_message(f"[config] {error}", "ERROR")
        return config, error

    try:
        user_config = json.loads(raw)
    except json.JSONDecodeError as exc:
        error = f"配置文件不是合法 JSON（第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}），请检查 {CONFIG_PATH} 或在界面中重新保存配置"
        log_message(f"[config] {error}", "ERROR")
        return config, error
    if not isinstance(user_config, dict):
        error = f"配置文件顶层必须是 JSON 对象，当前为 {type(user_config).__name__}，请检查 {CONFIG_PATH}"
        log_message(f"[config] {error}", "ERROR")
        return config, error
    config.update(user_config)

    # secret_store 取值非法时拒绝继续（不静默回退到 dpapi，也不覆盖用户的配置文件）
    try:
        store = normalize_secret_store(config.get("secret_store"))
    except ValueError as exc:
        error = f"{exc}，请检查 {CONFIG_PATH} 中的 secret_store"
        log_message(f"[config] {error}", "ERROR")
        config["secret_store"] = DEFAULT_SECRET_STORE
        return config, error
    config["secret_store"] = store
    want_prefix = expected_prefix(store)

    # 解密敏感字段（按前缀分派）；旧版明文与其它方案的密文保持可用，并触发自动迁移
    error = ""
    needs_migration = False
    for name in SECRET_FIELDS:
        value = config.get(name)
        if not isinstance(value, str):
            value = "" if value is None else str(value)
        if value.startswith((DPAPI_PREFIX, KEYFILE_PREFIX)):
            plain, err = unprotect_secret(value, name)
            if err:
                error = error or err  # 保留第一个敏感字段的解密错误，避免被后一字段覆盖
                config[name] = ""  # 解不出来的密文不能当明文用
                log_message(f"[config] {err}", "ERROR")
            else:
                config[name] = plain
                if not value.startswith(want_prefix):
                    needs_migration = True  # 另一种方案加密的密文 → 迁移为当前方案
        else:
            config[name] = value
            if value:
                needs_migration = True  # 旧版明文 → 迁移为当前方案

    if needs_migration and not error and (store == "keyfile" or is_dpapi_available()):
        ok, err = save_config(config)
        if ok:
            log_message(f"[config] 已将 password / amap_key / bark_url 自动迁移为 {store} 加密存储", "INFO")
        else:
            log_message(f"[config] 敏感字段加密迁移失败（{err}），本次仍以明文运行", "WARNING")
    return config, error


def load_config() -> dict[str, Any]:
    """加载配置（兼容旧调用方：只要 dict）。错误已写入 logs/，需要可读错误请用 load_config_ex。"""
    return load_config_ex()[0]


def save_config(config: dict[str, Any]) -> tuple[bool, str]:
    """
    保存配置到 JSON（原子替换）。
    返回 (ok, error_message)。不会抛出异常——调用方不需要 try/except。
    password / amap_key / bark_url 非空时按 secret_store 方案以密文落盘；加密失败一律返回错误、不写文件
    （绝不退化为明文）。仅 dpapi 方案在非 Windows 平台无法加密时保留明文并记 WARNING。
    """
    tmp = _tmp_path()
    try:
        from core.paths import ensure_dirs
        ok, err = ensure_dirs()
        if not ok:
            return False, err
        parent = os.path.dirname(CONFIG_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)

        try:
            store = normalize_secret_store(config.get("secret_store"))
        except ValueError as exc:
            return False, f"{exc}，配置未保存"
        want_prefix = expected_prefix(store)

        to_save = dict(config)
        to_save["secret_store"] = store
        for name in SECRET_FIELDS:
            plain = str(to_save.get(name) or "")
            if not plain:
                to_save[name] = ""
                continue
            try:
                to_save[name] = protect_secret(plain, store)
            except Exception as exc:  # noqa: BLE001 —— 加密失败不能退化成明文落盘
                return False, f"加密 {name} 失败：{exc}，配置未保存"
            if not to_save[name].startswith(want_prefix):
                log_message(f"[config] {name} 将以明文保存（当前平台不支持 DPAPI）", "WARNING")

        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(to_save, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        _atomic_replace(tmp, CONFIG_PATH)  # 同卷原子替换：读者要么看到旧文件，要么看到新文件
        return True, ""
    except OSError as e:
        _remove_tmp()
        return False, f"写入配置失败：{e}"


def validate_config(config: dict[str, Any] | None = None) -> list[str]:
    """
    返回缺失的必填字段名列表。空列表表示校验通过。
    经纬度格式校验请另行调用 normalize_location（它抛 ValueError 并给出可读原因）。
    """
    if config is None:
        config = load_config()
    missing = [f for f in REQUIRED_FIELDS if not str(config.get(f, "")).strip()]
    return missing
