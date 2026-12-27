"""
网络层：统一 session 工厂 + 超时 + 重试。

所有 HTTP 请求必须经过本模块，禁止在业务代码里直接 requests.get/post。
原因：打包后的静默 exe 如果卡住不退出，计划任务会不断堆积。
"""
from __future__ import annotations

import time
from typing import Callable

import requests

# 与原脚本保持一致的 UA（学习通接口校验 UA）
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 12; Redmi K30 Pro Zoom Edition Build/SKQ1.211006.001; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/95.0.4638.74 Mobile Safari/537.36 "
    "(device:Redmi K30 Pro Zoom Edition) Language/zh_CN com.chaoxing.mobile/ChaoXingStudy_3_6.2.8_android_phone_1050_234 "
    "(@Kalimdor)_8c0587fc07ee4c25bdbbb5d7a90d8152"
)

# 超时设置（连接 5s / 读取 15s）
TIMEOUT = (5, 15)


def make_session() -> requests.Session:
    """创建配置好 headers 与默认超时的 session。"""
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def request_with_retry(
    fn: Callable[..., requests.Response],
    *args,
    retries: int = 3,
    backoff: float = 30.0,
    retry_on_timeout: bool = True,
    **kwargs,
) -> requests.Response:
    """
    带重试的请求封装。超时异常重试最多 retries 次，间隔 backoff 秒。
    所有调用统一注入 timeout=TIMEOUT（调用方不必再传）。

    retry_on_timeout=False：写请求（打卡提交等非幂等接口）必须传此值。
    超时 / 连接异常意味着请求可能已被服务端处理，再发一次就是重复提交，
    所以只尝试一次，异常直接抛给调用方（由调用方标记为 unconfirmed）。
    """
    kwargs.setdefault("timeout", TIMEOUT)
    if not isinstance(retries, int) or retries < 1:
        # retries=0 会让循环一次都不执行，最后 `raise None` 抛出难懂的 TypeError
        raise ValueError(f"retries 必须 >= 1，当前为 {retries!r}")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except requests.exceptions.Timeout as e:
            last_err = e
            if not retry_on_timeout:
                break  # 写请求：结果未知，不再发第二次
            if attempt < retries:
                time.sleep(backoff)
        except requests.exceptions.ConnectionError as e:
            last_err = e
            if not retry_on_timeout:
                break  # 写请求：连接异常也可能发生在请求已发出之后
            if attempt < retries:
                time.sleep(backoff)
    # 重试耗尽，抛出最后一个异常
    raise last_err  # type: ignore[misc]


UPLOAD_TIMEOUT = (5, 30)  # 图片上传：读取超时放宽到 30s


def post_file_no_retry(session: requests.Session, url: str, filepath: str, field: str = "file") -> requests.Response:
    """
    上传文件（multipart/form-data）。上传是写操作：超时 / 连接异常后不自动重试
    （retry_on_timeout=False），避免同一张图片被重复上传产生多个 objectid。
    调用方负责判断 res.url 是否仍是 url（被重定向即视为登录失效）。
    """
    with open(filepath, "rb") as f:
        return request_with_retry(
            session.post, url,
            headers={"User-Agent": USER_AGENT},
            files={field: f},
            timeout=UPLOAD_TIMEOUT,
            retry_on_timeout=False,
        )
