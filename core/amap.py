"""
高德 Web Service API 薄封装。

仅依赖 requests，无需额外 SDK。所有函数都需要 amap_key；
空 key 直接返回空结果（不抛异常）——调用方应提前检查 key 是否配置。
API 调用失败同样返回空结果，但会写一条 WARNING 日志（高德 Key 经脱敏，不会落盘）。

坐标系：高德返回 GCJ-02（火星坐标），与本软件默认处理方式一致，
调用方无需做转换。

POI 搜索 API: https://lbs.amap.com/api/webservice/guide/api/newpoisearch
逆地理编码:    https://lbs.amap.com/api/webservice/guide/api/georegeo
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.logging import log_message
from core.net import make_session, request_with_retry
from core.redact import redact_secret

POI_SEARCH_URL = "https://restapi.amap.com/v3/place/text"
REGEOCODE_URL = "https://restapi.amap.com/v3/geocode/regeo"


@dataclass
class PlaceCandidate:
    """单个地址候选项。"""
    name: str
    address: str
    lng: float
    lat: float

    def to_display(self) -> str:
        return f"{self.name} — {self.address}"


def _has_key(amap_key: str) -> bool:
    return bool(amap_key and amap_key.strip())


def _get_json(url: str, params: dict[str, Any], amap_key: str, api_name: str) -> dict | None:
    """
    用 make_session() 统一发 GET（超时 / UA 由 core/net.py 注入，只读接口允许超时重试）。
    任何异常只记录异常类型名（不打印含 key 的 URL），返回 None。
    """
    try:
        resp = request_with_retry(make_session().get, url, params=params)
        data = resp.json()
    except Exception as exc:  # noqa: BLE001 —— 选址辅助功能，不能因高德侧异常中断主流程
        log_message(redact_secret(
            f"[amap] {api_name} 请求失败（{type(exc).__name__}），本次选址不可用", amap_key), "WARNING")
        return None
    if not isinstance(data, dict):
        log_message(f"[amap] {api_name} 返回不是 JSON 对象", "WARNING")
        return None
    return data


def search_location(
    keyword: str,
    amap_key: str,
    city: str = "",
    size: int = 10,
) -> list[PlaceCandidate]:
    """
    POI 文本搜索。匹配的位置列表，高德按相关度排序。
    key 为空返回 []，API 错误返回 []（不抛异常）。
    """
    if not _has_key(amap_key):
        return []

    params: dict[str, Any] = {
        "key": amap_key.strip(),
        "keywords": keyword,
        "offset": size,
        "page": 1,
        "extensions": "base",
        "output": "JSON",
    }
    if city:
        params["city"] = city
        params["citylimit"] = "true"

    data = _get_json(POI_SEARCH_URL, params, amap_key, "POI 搜索")
    if not data or data.get("status") != "1":
        return []

    pois = data.get("pois") or []
    results: list[PlaceCandidate] = []
    for poi in pois:
        loc = poi.get("location", "")
        if "," not in loc:
            continue
        try:
            lng, lat = float(loc.split(",")[0]), float(loc.split(",")[1])
        except ValueError:
            continue
        results.append(PlaceCandidate(
            name=poi.get("name", "").strip(),
            address=poi.get("address", "") or poi.get("pname", ""),
            lng=lng,
            lat=lat,
        ))
    return results


def regeocode(lng: float, lat: float, amap_key: str) -> dict | None:
    """
    逆地理编码：经纬度 → 结构化地址信息。
    返回响应中的 regeocode 字段，失败返回 None。
    """
    if not _has_key(amap_key):
        return None

    params = {
        "key": amap_key.strip(),
        "location": f"{lng},{lat}",
        "extensions": "base",
        "output": "JSON",
    }
    data = _get_json(REGEOCODE_URL, params, amap_key, "逆地理编码")
    if not data or data.get("status") != "1":
        return None
    return data.get("regeocode")
