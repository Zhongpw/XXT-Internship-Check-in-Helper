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
from core.config import load_config_ex, normalize_location, validate_config
from core.auth import login
from core.clockin import clockin_main
from core.bark import notify_clockin_result
from core.logging import log_message
from core.redact import redact_secret

LAST_ERROR_PATH = os.path.join(BASE_DIR, "logs", "last_error.txt")


def _fail(msg: str, password: str, exit_code: int) -> int:
    """失败统一出口：先用当前密码脱敏，再写日志 / last_error.txt / 弹窗。"""
    msg = redact_secret(msg, password)
    log_message(msg, "ERROR")
    _write_last_error(msg)
    _notify_failure(msg)
    return exit_code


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


def main() -> int:
    """入口：任何未预期异常都要留痕（日志 / last_error.txt / 弹窗）并以非零退出码结束，不能静默消失。"""
    try:
        return _main()
    except Exception as exc:  # noqa: BLE001 —— 静默模式最后的兜底
        cfg: dict = {}
        try:
            cfg = load_config_ex()[0]
            secret = str(cfg.get("password") or "")
        except Exception:  # noqa: BLE001
            secret = ""
        msg = redact_secret(f"程序异常退出：{type(exc).__name__}: {exc}", secret)
        try:
            notify_clockin_result(
                cfg, None, str(cfg.get("clockin_type_default") or "0"), "silent",
                exception_text=msg,
            )
        except Exception:  # noqa: BLE001 —— 推送异常绝不影响退出码与弹窗
            pass
        try:
            log_message(msg, "ERROR")
        except Exception:  # noqa: BLE001
            pass
        _write_last_error(msg)
        _notify_failure(msg)
        return 1


def _main() -> int:
    parser = argparse.ArgumentParser(description="学习通实习打卡 — 静默模式")
    parser.add_argument("--type", choices=["0", "1"], default=None,
                        help="0=上班打卡, 1=下班打卡（不传则使用配置中的 clockin_type_default）")
    args = parser.parse_args()

    # 1. 目录检测（D2）：无控制台 exe 中 stderr 不可见，失败时必须弹窗提示
    ok, err = ensure_dirs()
    if not ok:
        msg = f"目录创建失败：{err}"
        print(f"[silent] {msg}", file=sys.stderr)
        return _fail(msg, "", 2)

    ok, err = check_writable()
    if not ok:
        print(f"[silent] {err}", file=sys.stderr)
        return _fail(err, "", 2)

    # 2. 加载 + 校验配置（配置损坏 / 密文无法解密时 load_config_ex 给出可读错误）
    config, config_error = load_config_ex()
    secret = str(config.get("password") or "")
    if config_error:
        return _fail(config_error, secret, 2)
    missing = validate_config(config)
    if missing:
        return _fail(f"配置缺失：{', '.join(missing)}，请在「打卡助手.exe」中填写", secret, 2)
    # 经纬度格式与 GUI 共用同一校验：不合法直接拦截，不发出任何请求
    try:
        normalize_location(config["location"])
    except ValueError as exc:
        return _fail(f"配置中的经纬度不合法：{exc}，请在「打卡助手.exe」中修正", secret, 2)

    clockin_type = args.type
    if clockin_type is None:
        clockin_type = str(config.get("clockin_type_default", "0") or "0").strip()
    if clockin_type not in ("0", "1"):
        return _fail(
            f"配置中的 clockin_type_default 不合法：{clockin_type!r}（仅支持 '0' 或 '1'），请在「打卡助手.exe」中修正",
            secret, 2,
        )

    def _safe_log(msg: str, level: str = "INFO") -> str:
        return log_message(redact_secret(msg, secret), level)

    # 3. 登录
    _safe_log(f"静默模式启动，type={'上班' if clockin_type == '0' else '下班'}")
    auth = login(config["username"], config["password"], config.get("schoolid", ""))
    if not auth.ok:
        try:
            notify_clockin_result(config, None, clockin_type, "silent", on_log=_safe_log,
                                  login_error=f"登录失败：{auth.error_msg}")
        except Exception:  # noqa: BLE001 —— 推送不影响 _fail 与退出码
            pass
        return _fail(f"登录失败：{auth.error_msg}", secret, 3)
    session = auth.session  # login() 返回的 session 已携带认证 cookie

    _safe_log("登录成功")

    # 4. 幂等检查、今日状态查询与目标计划解析统一在 clockin_main 内完成，避免重复请求
    # 5. 随机抖动（D5）—— 避免整点整秒的机器特征
    #    注：若用户今日已打该班次，clockin_main 会在提交前直接返回 already_done，不产生提交请求
    jitter = random.randint(0, 180)
    if jitter > 0:
        _safe_log(f"随机延迟 {jitter} 秒")
        import time
        time.sleep(jitter)

    # 6. 执行打卡（内部含幂等检查，已打卡则安全跳过提交）
    result = clockin_main(session, clockin_type, config, on_log=_safe_log)
    # clockin_main 已释放打卡锁，此处推送不会持有锁，也不会改变后续退出码与 _fail 逻辑
    try:
        notify_clockin_result(config, result, clockin_type, "silent", on_log=_safe_log)
    except Exception:  # noqa: BLE001
        pass

    if result.already_done:
        _safe_log(f"今日已打卡，无需重复提交：{result.message}")
        return 0
    elif result.success:
        _safe_log(f"打卡成功（{result.api_version}）: {result.message}")
        return 0
    elif result.unconfirmed:
        # 请求已发出但无法确认成败：同样通知用户，但措辞区分于"确认失败"
        return _fail(f"{result.message}。服务器返回的内容已写入日志", secret, 1)
    else:
        return _fail(f"打卡失败：{result.message}", secret, 1)


if __name__ == "__main__":
    sys.exit(main())
