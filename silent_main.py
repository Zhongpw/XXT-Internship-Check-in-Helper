"""
静默入口 — 由 后台打卡.exe 构建目标引用。

【关键约束】本文件不得 import 任何 GUI 模块（PyQt5、tkinter）。
任何 GUI 的 import 都必须藏在函数里也不行——PyInstaller 静态分析
会无条件打包所有被引用的模块。

流程: 加载配置 → 校验 → 建 session → 登录 → 幂等检查 → 随机抖动 → 打卡 → 退出

退出码:
    0 = 成功，或今日已打卡（无需再打）
    1 = 打卡失败（已弹窗通知）
    2 = 配置缺失 / 目录不可写
    3 = 登录失败 / 无法确定目标计划
"""
import argparse
import random
import sys
import os

# 把项目根加入 sys.path，确保 core/ 可被导入
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.paths import BASE_DIR, check_writable, ensure_dirs
from core.config import load_config, validate_config
from core.auth import login
from core.clockin import clockin_main
from core.logging import log_message

LAST_ERROR_PATH = os.path.join(BASE_DIR, "logs", "last_error.txt")


def _notify_failure(msg: str) -> None:
    """
    失败通知。
    成功时完全静默（不弹任何窗口），失败时用 Windows 消息框主动告知。
    零依赖实现：ctypes 调 MessageBoxW。
    """
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, "学习通打卡失败", 0x30)
    except Exception:
        pass  # 通知失败不应影响退出码


def _write_last_error(msg: str) -> None:
    """写 last_error.txt，供 GUI 下次启动时提示。"""
    try:
        os.makedirs(os.path.dirname(LAST_ERROR_PATH), exist_ok=True)
        with open(LAST_ERROR_PATH, "w", encoding="utf-8") as f:
            f.write(msg)
    except OSError:
        pass


def main():
    parser = argparse.ArgumentParser(description="学习通实习打卡 — 静默模式")
    parser.add_argument("--type", choices=["0", "1"], default="0",
                        help="0=上班打卡, 1=下班打卡")
    args = parser.parse_args()

    # 1. 目录检测（D2）
    ok, err = ensure_dirs()
    if not ok:
        print(f"[silent] 目录创建失败: {err}", file=sys.stderr)
        return 2

    ok, err = check_writable()
    if not ok:
        print(f"[silent] {err}", file=sys.stderr)
        return 2

    # 2. 加载 + 校验配置
    config = load_config()
    missing = validate_config(config)
    if missing:
        msg = f"配置缺失：{', '.join(missing)}，请在「打卡助手.exe」中填写"
        log_message(msg, "ERROR")
        _write_last_error(msg)
        _notify_failure(msg)
        return 2

    clockin_type = args.type

    # 3. 登录
    log_message(f"静默模式启动，type={'上班' if clockin_type == '0' else '下班'}")
    auth = login(config["username"], config["password"], config.get("schoolid", ""))
    if not auth.ok:
        msg = f"登录失败：{auth.error_msg}"
        log_message(msg, "ERROR")
        _write_last_error(msg)
        _notify_failure(msg)
        return 3
    session = auth.session  # login() 返回的 session 已携带认证 cookie

    log_message("登录成功")

    # 4. 幂等检查、今日状态查询与目标计划解析统一在 clockin_main 内完成，避免重复请求
    # 5. 随机抖动（D5）—— 避免整点整秒的机器特征
    #    注：若用户今日已打该班次，clockin_main 会在提交前直接返回 already_done，不产生提交请求
    jitter = random.randint(0, 180)
    if jitter > 0:
        log_message(f"随机延迟 {jitter} 秒")
        import time
        time.sleep(jitter)

    # 6. 执行打卡（内部含幂等检查，已打卡则安全跳过提交）
    result = clockin_main(session, clockin_type, config, on_log=log_message)

    if result.already_done:
        log_message(f"今日已打卡，无需重复提交：{result.message}")
        return 0
    elif result.success:
        log_message(f"打卡成功（{result.api_version}）: {result.message}")
        return 0
    elif result.unconfirmed:
        # 请求已发出但无法确认成败：同样通知用户，但措辞区分于"确认失败"
        msg = f"{result.message}。服务器返回的内容已写入日志"
        log_message(msg, "ERROR")
        _write_last_error(msg)
        _notify_failure(msg)
        return 1
    else:
        msg = f"打卡失败：{result.message}"
        log_message(msg, "ERROR")
        _write_last_error(msg)
        _notify_failure(msg)
        return 1


if __name__ == "__main__":
    sys.exit(main())
