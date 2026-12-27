"""
打卡互斥锁 —— 防止 GUI 手动打卡与任务计划静默打卡同时提交。

两个 exe 各自独立进程、各自独立 session，幂等检查都读到"未打卡"后会各提交一次。
因此在"幂等检查 → 提交"整段外部套一把基于 BASE_DIR 的文件锁：
  · os.open(O_CREAT | O_EXCL) 保证同一时刻只有一个进程能创建锁文件
  · 锁文件随进程结束删除；进程崩溃残留的锁超过 STALE_SECONDS 视为过期并清理
  · 创建锁失败（权限等）时拒绝提交：宁可停止也不盲目提交
"""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from typing import Callable, Optional

from core.paths import LOG_DIR

CHECKIN_LOCK_PATH = os.path.join(LOG_DIR, "checkin.lock")
STALE_SECONDS = 15 * 60  # 远大于一次打卡最坏耗时（含读接口重试）

LogFn = Optional[Callable[[str], None]]


class CheckinLockError(Exception):
    """无法取得打卡锁。message 为可直接展示给用户的可读文本。"""


def _mtime_text(path: str) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(os.path.getmtime(path)))
    except OSError:
        return "未知时间"


def _is_stale(path: str) -> bool:
    try:
        return time.time() - os.path.getmtime(path) > STALE_SECONDS
    except OSError:
        return False


def _log(fn: LogFn, msg: str) -> None:
    if fn:
        try:
            fn(msg)
        except Exception:  # noqa: BLE001 —— 日志失败不能影响锁语义
            pass


@contextmanager
def acquire_checkin_lock(on_log: LogFn = None):
    """
    取得打卡锁；取不到抛 CheckinLockError（调用方据此返回"另一进程正在打卡"）。
    上下文退出时删除锁文件（尽力而为，失败只记日志）。
    """
    path = CHECKIN_LOCK_PATH
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            raise CheckinLockError(f"无法创建日志目录以存放打卡锁（{exc}），为防重复提交已停止") from exc

    fd: int | None = None
    for _attempt in range(2):  # 第二轮仅用于"清理过期锁后再试一次"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if not _is_stale(path):
                raise CheckinLockError(f"另一进程正在打卡（锁文件 checkin.lock 创建于 {_mtime_text(path)}），本次已跳过提交")
            _log(on_log, f"[锁] 发现过期锁文件（创建于 {_mtime_text(path)}），已清理并重试")
            try:
                os.remove(path)
            except OSError as exc:
                raise CheckinLockError(f"打卡锁已过期但无法删除（{exc}），请手动删除 {path}") from exc
        except OSError as exc:
            raise CheckinLockError(f"无法创建打卡锁 {path}（{exc}），为防重复提交已停止") from exc

    if fd is None:  # 理论上到不了：两轮都失败会先抛 FileExistsError / OSError
        raise CheckinLockError("无法创建打卡锁，为防重复提交已停止")

    try:
        os.write(fd, json.dumps({"pid": os.getpid(), "time": time.strftime("%Y-%m-%d %H:%M:%S")}).encode("utf-8"))
    except OSError:
        pass  # 锁文件内容仅供排查，写入失败不影响互斥语义
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    try:
        yield path
    finally:
        try:
            os.remove(path)
        except OSError as exc:
            _log(on_log, f"[锁] 释放失败，请手动删除 {path}（{exc}）")
