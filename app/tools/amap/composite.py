"""高德复合工具：search_places / plan_route / weather / place_detail (所在层: L3)

契约见 docs/phoenix-contract.md §21：
- 返回紧凑 JSON 字符串；数字用数字类型；高德空值（含 [] / "" / None）省略；不回折线和照片；
- 地点参数接受名称或“经度,纬度”，跨城歧义不猜；
- 失败统一返回 {"error": 原因, "code": ..., "candidates"?: [...]}，
  code 取 ambiguous_place / not_found / bad_request / upstream_error；
- 复用 client 与 impl 的坐标规整、地理编码、逆地理编码与路线函数。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.tools import BaseTool, StructuredTool

from app.tools.amap import client, impl

logger = logging.getLogger(__name__)

RouteMode = Literal["transit", "driving", "walking", "bicycling"]

_VALID_MODES = frozenset({"transit", "driving", "walking", "bicycling"})
_MAX_LIMIT = 10
_MAX_STEPS = 10
_MAX_ALTERNATIVES = 2
_MAX_FORECAST_DAYS = 4
_MAX_STEP_CHARS = 80
_MAX_CANDIDATES = 5
_MAX_POI_CANDIDATES = 4
_POI_RESOLVE_OFFSET = 10
_POI_AMBIGUITY_POOL_SIZE = 5
_STREET_ADDR_RE = re.compile(r"(路|街|道|巷|弄|里|村|段)\s*\d+\s*(号|弄)")
_BUSLINE_DIR_RE = re.compile(r"^(.+?)\s*[（(]([^()（）]+?)--([^()（）]+?)[）)]\s*$")


@dataclass(frozen=True)
class _ResolvedPlace:
    name: str
    location: str
    city: str
    citycode: str
    adcode: str
    district: str = ""
    is_coord: bool = False


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _err(message: str, code: str, candidates: list[str] | None = None) -> str:
    payload: dict[str, Any] = {"error": message, "code": code}
    if candidates:
        payload["candidates"] = candidates
    return _dumps(payload)


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _as_list(val: Any) -> list[Any]:
    return val if isinstance(val, list) else []


def _non_empty_str(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s or None


def _to_number(val: Any) -> int | float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return int(val) if val.is_integer() else round(val, 2)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
        if not math.isfinite(f):
            return None
        return int(f) if f.is_integer() else round(f, 2)
    return None


def _to_int(val: Any) -> int | None:
    num = _to_number(val)
    if num is None:
        return None
    return int(round(num))


def _put(target: dict[str, Any], key: str, val: Any) -> None:
    if val is None or val == "" or val == [] or val == {}:
        return
    target[key] = val


def _city_from_obj(obj: dict[str, Any]) -> str:
    return _non_empty_str(obj.get("city")) or _non_empty_str(obj.get("province")) or ""


def _poi_city(poi: dict[str, Any]) -> str:
    return _non_empty_str(poi.get("cityname")) or _non_empty_str(poi.get("pname")) or ""


def _place_ref(place: _ResolvedPlace) -> dict[str, str]:
    obj: dict[str, str] = {"name": place.name, "location": place.location}
    if place.district:
        obj["district"] = place.district
    return obj


def _strip_trailing_parens(name: str) -> str:
    s = name.strip()
    while s and s[-1] in ")）":
        close_ch = s[-1]
        open_ch = "(" if close_ch == ")" else "（"
        depth = 0
        idx = -1
        for i in range(len(s) - 1, -1, -1):
            if s[i] == close_ch:
                depth += 1
            elif s[i] == open_ch:
                depth -= 1
                if depth == 0:
                    idx = i
                    break
        if idx == -1:
            break
        s = s[:idx].strip()
    return s


def _is_same_poi_name(poi: dict[str, Any], target: str) -> bool:
    raw = _non_empty_str(poi.get("name")) or ""
    if not raw:
        return False
    return _strip_trailing_parens(raw) == target


def _extract_open_hours(poi: dict[str, Any], biz_ext: dict[str, Any]) -> str | None:
    return (
        _non_empty_str(biz_ext.get("open_time"))
        or _non_empty_str(biz_ext.get("opentime2"))
        or _non_empty_str(poi.get("open_time"))
    )


def _clip_text(text: str, limit: int = _MAX_STEP_CHARS) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def _format_distance(meters: int | None) -> str:
    if meters is None:
        return "距离未知"
    if meters >= 1000:
        km = meters / 1000
        return f"{km:.1f}公里" if km < 100 else f"{int(round(km))}公里"
    return f"{meters}米"


def _format_duration(seconds: int | None) -> str:
    if seconds is None:
        return "时间未知"
    mins = max(1, round(seconds / 60)) if seconds > 0 else 0
    if mins >= 60:
        h, m = divmod(mins, 60)
        return f"{h}小时{m}分钟" if m else f"{h}小时"
    return f"{mins}分钟"


def _format_wind(direction: Any, power: Any) -> str | None:
    wd = _non_empty_str(direction)
    wp = _non_empty_str(power)
    parts: list[str] = []
    if wd:
        if not wd.endswith("风") and wd not in ("无风", "旋转风", "未知"):
            parts.append(f"{wd}风")
        else:
            parts.append(wd)
    if wp:
        parts.append(wp if wp.endswith("级") else f"{wp}级")
    return "".join(parts) if parts else None


def _format_day_weather(weather: Any, wind_dir: Any, wind_power: Any) -> str | None:
    w = _non_empty_str(weather)
    wind = _format_wind(wind_dir, wind_power)
    if w and wind:
        return f"{w} {wind}"
    return w or wind


def _extract_poi(
    poi: dict[str, Any], *, include_distance: bool = False, include_business_area: bool = False
) -> dict[str, Any]:
    biz_ext = _as_dict(poi.get("biz_ext"))
    item: dict[str, Any] = {}
    _put(item, "id", _non_empty_str(poi.get("id")))
    _put(item, "name", _non_empty_str(poi.get("name")))
    _put(item, "type", _non_empty_str(poi.get("type")))
    _put(item, "address", _non_empty_str(poi.get("address")))
    _put(item, "location", _non_empty_str(poi.get("location")))
    if include_distance:
        _put(item, "distance_m", _to_int(poi.get("distance")))
    _put(item, "rating", _to_number(biz_ext.get("rating")))
    _put(item, "avg_cost_cny", _to_number(biz_ext.get("cost")))
    _put(item, "tel", _non_empty_str(poi.get("tel")))
    _put(item, "open_hours", _extract_open_hours(poi, biz_ext))
    if include_business_area:
        _put(item, "business_area", _non_empty_str(poi.get("business_area")))
    return item


async def _resolve_place_via_poi(
    text: str, city_clean: str | None, label: str
) -> tuple[_ResolvedPlace | None, str | None, bool]:
    """用 /v3/place/text 解析地点名。返回 (place, err_json, should_fallback_to_geo)。"""
    params: dict[str, str] = {
        "keywords": text,
        "offset": str(_POI_RESOLVE_OFFSET),
        "page": "1",
        "extensions": "all",
    }
    if city_clean is not None:
        params["city"] = city_clean
        params["citylimit"] = "true"
    data, http_err = await client.get("/v3/place/text", params)
    if data is None:
        logger.warning("[amap] POI 解析 %s '%s' 请求失败，退回地理编码: %s", label, text, http_err)
        return None, None, True
    if data.get("status") != "1":
        logger.warning(
            "[amap] POI 解析 %s '%s' 接口返回失败，退回地理编码: %s",
            label,
            text,
            data.get("info") or data.get("infocode") or "unknown",
        )
        return None, None, True

    valid_pois = [p for p in _as_list(data.get("pois")) if isinstance(p, dict) and _non_empty_str(p.get("location"))]
    if not valid_pois:
        if city_clean is None:
            sug_raw = _as_list(_as_dict(data.get("suggestion")).get("cities"))
            sug_cities = list(
                dict.fromkeys(name for c in sug_raw if isinstance(c, dict) and (name := _non_empty_str(c.get("name"))))
            )
            if sug_cities:
                shown = sug_cities[:_MAX_POI_CANDIDATES]
                names = "、".join(shown)
                return (
                    None,
                    _err(
                        f"{label} '{text}' 有歧义：匹配到多个城市（{names}），请补充城市后重试。",
                        "ambiguous_place",
                        candidates=shown,
                    ),
                    False,
                )
        return None, None, True

    exact = [p for p in valid_pois if _is_same_poi_name(p, text)]
    if city_clean is None:
        pool = exact if exact else valid_pois[:_POI_AMBIGUITY_POOL_SIZE]
        seen_cities: list[str] = []
        cand_labels: list[str] = []
        for p in pool:
            c = _poi_city(p)
            if not c or c in seen_cities:
                continue
            seen_cities.append(c)
            p_name = _non_empty_str(p.get("name")) or text
            cand_labels.append(f"{c} {p_name}")
        if len(seen_cities) > 1:
            shown = cand_labels[:_MAX_POI_CANDIDATES]
            names = "、".join(shown)
            return (
                None,
                _err(
                    f"{label} '{text}' 有歧义：匹配到多个城市（{names}），请补充城市后重试。",
                    "ambiguous_place",
                    candidates=shown,
                ),
                False,
            )

    chosen = exact[0] if exact else valid_pois[0]
    loc = _non_empty_str(chosen.get("location"))
    if loc is None:
        return None, None, True
    return (
        _ResolvedPlace(
            name=_non_empty_str(chosen.get("name")) or text,
            location=loc,
            city=_poi_city(chosen) or (city_clean or ""),
            citycode=_non_empty_str(chosen.get("citycode")) or "",
            adcode=_non_empty_str(chosen.get("adcode")) or "",
            district=_non_empty_str(chosen.get("adname")) or "",
        ),
        None,
        False,
    )


async def _resolve_place(
    val: str, city: str | None, label: str, *, prefer_poi: bool = True
) -> tuple[_ResolvedPlace | None, str | None]:
    """解析地点：坐标直接规整；非门牌名且 prefer_poi 时先查 /v3/place/text，失败或空则退回地理编码。"""
    coord = impl.normalize_coordinates(val)
    if coord is not None:
        return _ResolvedPlace(name=coord, location=coord, city="", citycode="", adcode="", is_coord=True), None
    text = (val or "").strip() if isinstance(val, str) else ""
    if not text:
        return None, _err(f"{label} 不能为空", "bad_request")
    city_clean = (city or "").strip() or None
    if prefer_poi and not _STREET_ADDR_RE.search(text):
        place, err_json, fallback = await _resolve_place_via_poi(text, city_clean, label)
        if not fallback:
            return place, err_json
    geo = await impl.maps_geo(text, city_clean)
    if "error" in geo:
        return None, _err(f"解析 {label} '{text}' 失败：{geo['error']}", "upstream_error")
    cands = geo.get("return") or []
    if not cands:
        return None, _err(f"未找到地点：{text}", "not_found")
    if city_clean is None:
        keys = list(dict.fromkeys(impl._city_key(c) for c in cands))
        if len(keys) > 1:
            cand_labels = [lbl for k in keys[:_MAX_CANDIDATES] if (lbl := impl._city_label(k))]
            names = "、".join(cand_labels) if cand_labels else "多个城市"
            return None, _err(
                f"{label} '{text}' 有歧义：匹配到多个城市（{names}），请补充城市后重试。",
                "ambiguous_place",
                candidates=cand_labels or None,
            )
    first = cands[0]
    loc = _non_empty_str(first.get("location"))
    if loc is None:
        return None, _err(f"无法获取地点坐标：{text}", "not_found")
    return (
        _ResolvedPlace(
            name=text,
            location=loc,
            city=_city_from_obj(first) or (city_clean or ""),
            citycode=_non_empty_str(first.get("citycode")) or "",
            adcode=_non_empty_str(first.get("adcode")) or "",
            district=_non_empty_str(first.get("district")) or "",
        ),
        None,
    )


async def _resolve_coord_city(location: str) -> str:
    regeo = await impl.maps_regeocode(location)
    if "error" in regeo:
        return ""
    return _city_from_obj(regeo)


def _cap_steps(steps: list[str]) -> list[str]:
    cleaned = [_clip_text(s) for s in steps if s and s.strip()]
    if len(cleaned) <= _MAX_STEPS:
        return cleaned
    omitted = len(cleaned) - (_MAX_STEPS - 1)
    return [*cleaned[: _MAX_STEPS - 1], f"其余 {omitted} 步已略"]


def _summarize_transit(transit: dict[str, Any]) -> tuple[list[str], int | None, int]:
    """把单条公交换乘方案压缩为简短步骤句，并返回 (steps, transfers, summed_distance_m)。"""
    steps: list[str] = []
    ride_legs = 0
    summed_dist = 0
    segments = _as_list(transit.get("segments"))
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        railway = _as_dict(seg.get("railway"))
        rail_name = _non_empty_str(railway.get("name"))
        bus = _as_dict(seg.get("bus"))
        buslines = _as_list(bus.get("buslines"))
        walking = _as_dict(seg.get("walking"))
        walk_dist = _to_int(walking.get("distance"))
        if walk_dist and walk_dist > 0:
            summed_dist += walk_dist

        if rail_name:
            trip = _non_empty_str(railway.get("trip"))
            label = f"乘{rail_name}" + (f"（{trip}）" if trip else "")
            steps.append(label)
            ride_legs += 1
            continue

        first_line = next((b for b in buslines if isinstance(b, dict) and _non_empty_str(b.get("name"))), None)
        if first_line is not None:
            line_name = _non_empty_str(first_line.get("name")) or ""
            line_dist = _to_int(first_line.get("distance"))
            if line_dist and line_dist > 0:
                summed_dist += line_dist
            dep = _as_dict(first_line.get("departure_stop"))
            arr = _as_dict(first_line.get("arrival_stop"))
            dep_name = _non_empty_str(dep.get("name"))
            arr_name = _non_empty_str(arr.get("name"))
            via_stops = _as_list(first_line.get("via_stops"))
            detail_parts: list[str] = []
            m_dir = _BUSLINE_DIR_RE.match(line_name)
            if m_dir is not None:
                display_line = m_dir.group(1).strip()
                terminus = m_dir.group(3).strip()
                detail_parts.append(f"开往{terminus}方向")
            else:
                display_line = line_name
            if dep_name and arr_name:
                detail_parts.append(f"{dep_name}→{arr_name}")
            if via_stops:
                detail_parts.append(f"{len(via_stops) + 1}站")
            if detail_parts:
                steps.append(f"乘{display_line}（{'，'.join(detail_parts)}）")
            else:
                steps.append(f"乘{display_line}")
            ride_legs += 1
            continue

        if walk_dist and walk_dist >= 100:
            steps.append(f"步行{walk_dist}米")

    if not steps:
        total_walk = _to_int(transit.get("walking_distance"))
        if total_walk and total_walk > 0:
            steps.append(f"步行{total_walk}米")
    transfers = max(0, ride_legs - 1) if ride_legs > 0 else None
    return steps, transfers, summed_dist


def _transit_alt_summary(idx: int, transit: dict[str, Any]) -> str:
    lines: list[str] = []
    segments = _as_list(transit.get("segments"))
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        railway = _as_dict(seg.get("railway"))
        rail_name = _non_empty_str(railway.get("name"))
        if rail_name:
            lines.append(rail_name)
            continue
        bus = _as_dict(seg.get("bus"))
        buslines = _as_list(bus.get("buslines"))
        first_line = next((b for b in buslines if isinstance(b, dict) and _non_empty_str(b.get("name"))), None)
        if first_line is not None:
            raw_name = _non_empty_str(first_line.get("name")) or ""
            lines.append(raw_name.split("(", 1)[0].split("（", 1)[0].strip() or raw_name)
    parts = [f"备选{idx}：{'→'.join(lines)}" if lines else f"备选{idx}：步行方案"]
    dur = _to_int(transit.get("duration"))
    if dur is not None:
        parts.append(f"约{_format_duration(dur)}")
    walk = _to_int(transit.get("walking_distance"))
    if walk is not None and walk > 0:
        parts.append(f"步行{walk}米")
    fare = _to_number(transit.get("cost"))
    if fare is not None:
        parts.append(f"票价{fare}元")
    return _clip_text("，".join(parts))


def _simple_alt_summary(idx: int, path: dict[str, Any], *, mode: str) -> str:
    dist = _to_int(path.get("distance"))
    dur = _to_int(path.get("duration"))
    parts = [f"备选{idx}：{_format_distance(dist)}", f"约{_format_duration(dur)}"]
    if mode == "driving":
        toll = _to_number(path.get("tolls"))
        if toll is not None and toll > 0:
            parts.append(f"过路费{toll}元")
    return _clip_text("，".join(parts))


async def _search_places(
    query: str,
    near: str = "",
    city: str = "",
    radius_m: int = 3000,
    limit: int = 5,
) -> str:
    clean_query = _non_empty_str(query)
    if clean_query is None:
        return _err("query 不能为空", "bad_request")
    if isinstance(limit, bool) or isinstance(radius_m, bool):
        return _err("limit 与 radius_m 必须是整数", "bad_request")
    try:
        safe_limit = min(max(1, int(limit)), _MAX_LIMIT)
        safe_radius = min(max(1, int(radius_m)), 50000)
    except (TypeError, ValueError):
        return _err("limit 与 radius_m 必须是整数", "bad_request")

    near_text = (near or "").strip()
    city_text = (city or "").strip()
    center_obj: dict[str, str] | None = None

    if near_text:
        center, err_json = await _resolve_place(near_text, city_text or None, "near", prefer_poi=True)
        if center is None:
            return err_json or _err("无法解析中心位置", "not_found")
        center_obj = _place_ref(center)
        data, http_err = await client.get(
            "/v3/place/around",
            {
                "location": center.location,
                "radius": str(safe_radius),
                "keywords": clean_query,
                "offset": str(safe_limit),
                "page": "1",
                "extensions": "all",
            },
        )
        action_label = "周边搜索"
    else:
        params: dict[str, str] = {
            "keywords": clean_query,
            "offset": str(safe_limit),
            "page": "1",
            "extensions": "all",
        }
        if city_text:
            params["city"] = city_text
            params["citylimit"] = "true"
        data, http_err = await client.get("/v3/place/text", params)
        action_label = "地点搜索"

    if data is None:
        return _err(http_err or f"{action_label}请求失败", "upstream_error")
    if data.get("status") != "1":
        return _err(f"{action_label}失败：{data.get('info') or data.get('infocode') or 'unknown'}", "upstream_error")

    raw_pois = _as_list(data.get("pois"))
    places = [
        _extract_poi(poi, include_distance=bool(near_text)) for poi in raw_pois[:safe_limit] if isinstance(poi, dict)
    ]
    out: dict[str, Any] = {}
    if center_obj is not None:
        out["center"] = center_obj
    out["places"] = places
    return _dumps(out)


async def _plan_route(
    origin: str,
    destination: str,
    mode: RouteMode,
    city: str = "",
    destination_city: str = "",
) -> str:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in _VALID_MODES:
        return _err(f"不支持的出行方式：{mode!r}，可选值：transit / driving / walking / bicycling", "bad_request")
    o_text = _non_empty_str(origin)
    d_text = _non_empty_str(destination)
    if o_text is None or d_text is None:
        return _err("origin 和 destination 不能为空", "bad_request")

    o_city_hint = (city or "").strip() or None
    d_city_hint = (destination_city or "").strip() or o_city_hint

    o_res, d_res = await asyncio.gather(
        _resolve_place(o_text, o_city_hint, "origin", prefer_poi=True),
        _resolve_place(d_text, d_city_hint, "destination", prefer_poi=True),
    )
    o_place, o_err = o_res
    if o_place is None:
        return o_err or _err("无法解析起点", "not_found")
    d_place, d_err = d_res
    if d_place is None:
        return d_err or _err("无法解析终点", "not_found")

    try:
        if clean_mode == "transit":
            o_city = o_place.city or (o_city_hint or "")
            d_city = d_place.city or ((destination_city or "").strip() or "")
            if not o_city and o_place.is_coord:
                o_city = await _resolve_coord_city(o_place.location)
            if not d_city and d_place.is_coord:
                d_city = await _resolve_coord_city(d_place.location)
            if not o_city and d_city:
                o_city = d_city
            if not d_city:
                d_city = o_city
            if not o_city:
                return _err("公交规划无法确定所在城市，请补充 city 参数。", "bad_request")
            raw = await impl._transit_by_coordinates(o_place.location, d_place.location, o_city, d_city)
        elif clean_mode == "driving":
            raw = await impl._driving_by_coordinates(o_place.location, d_place.location)
        elif clean_mode == "walking":
            raw = await impl._walking_by_coordinates(o_place.location, d_place.location)
        else:
            raw = await impl._bicycling_by_coordinates(o_place.location, d_place.location)
    except Exception as e:
        return _err(f"路线规划失败：{type(e).__name__}: {e}", "upstream_error")

    if "error" in raw:
        return _err(str(raw["error"]), "upstream_error")

    out: dict[str, Any] = {
        "mode": clean_mode,
        "origin": _place_ref(o_place),
        "destination": _place_ref(d_place),
    }

    if clean_mode == "transit":
        route = _as_dict(raw.get("route"))
        transits = [t for t in _as_list(route.get("transits")) if isinstance(t, dict)]
        if not transits:
            return _err("未找到可用的公共交通路线", "not_found")
        best = transits[0]
        raw_steps, transfers, summed_dist = _summarize_transit(best)
        dist_m = _to_int(route.get("distance"))
        if dist_m is None or dist_m <= 0:
            dist_m = summed_dist if summed_dist > 0 else None
        _put(out, "distance_m", dist_m)
        _put(out, "duration_s", _to_int(best.get("duration")))
        _put(out, "fare_cny", _to_number(best.get("cost")))
        _put(out, "walking_distance_m", _to_int(best.get("walking_distance")))
        if transfers is not None:
            out["transfers"] = transfers
        out["steps"] = _cap_steps(raw_steps)
        alts = [_transit_alt_summary(i, t) for i, t in enumerate(transits[1 : 1 + _MAX_ALTERNATIVES], 2)]
        _put(out, "alternatives", alts)
        return _dumps(out)

    container_dict = _as_dict(raw.get("data") if clean_mode == "bicycling" else raw.get("route"))
    paths = [p for p in _as_list(container_dict.get("paths")) if isinstance(p, dict)]
    if not paths:
        return _err("未找到可用路线", "not_found")
    best_path = paths[0]
    _put(out, "distance_m", _to_int(best_path.get("distance")))
    _put(out, "duration_s", _to_int(best_path.get("duration")))
    if clean_mode == "driving":
        _put(out, "toll_cny", _to_number(best_path.get("tolls")))
    raw_path_steps = _as_list(best_path.get("steps"))
    step_texts = [ins for s in raw_path_steps if isinstance(s, dict) and (ins := _non_empty_str(s.get("instruction")))]
    out["steps"] = _cap_steps(step_texts)
    alts = [_simple_alt_summary(i, p, mode=clean_mode) for i, p in enumerate(paths[1 : 1 + _MAX_ALTERNATIVES], 2)]
    _put(out, "alternatives", alts)
    return _dumps(out)


async def _weather(city: str) -> str:
    clean_city = _non_empty_str(city)
    if clean_city is None:
        return _err("city 不能为空", "bad_request")

    resolved_city_name = clean_city
    if re.fullmatch(r"\d{6}", clean_city):
        adcode = clean_city
    else:
        place, err_json = await _resolve_place(clean_city, None, "city", prefer_poi=False)
        if place is None:
            return err_json or _err(f"未找到城市：{clean_city}", "not_found")
        if not place.adcode:
            return _err(f"无法解析城市编码：{clean_city}", "not_found")
        adcode = place.adcode
        resolved_city_name = place.city or clean_city

    base_res, all_res = await asyncio.gather(
        client.get("/v3/weather/weatherInfo", {"city": adcode, "extensions": "base"}),
        client.get("/v3/weather/weatherInfo", {"city": adcode, "extensions": "all"}),
    )
    base_data, base_err = base_res
    all_data, all_err = all_res

    base_ok = base_data is not None and base_data.get("status") == "1"
    all_ok = all_data is not None and all_data.get("status") == "1"
    if not base_ok and not all_ok:
        detail = all_err or base_err
        if not detail and all_data is not None:
            detail = str(all_data.get("info") or all_data.get("infocode") or "unknown")
        if not detail and base_data is not None:
            detail = str(base_data.get("info") or base_data.get("infocode") or "unknown")
        return _err(f"获取天气失败：{detail or 'unknown'}", "upstream_error")

    now_obj: dict[str, Any] | None = None
    live_city = ""
    if base_ok and base_data is not None:
        lives = _as_list(base_data.get("lives"))
        first_live = next((item for item in lives if isinstance(item, dict)), None)
        if first_live is not None:
            live_city = _non_empty_str(first_live.get("city")) or ""
            now_cand: dict[str, Any] = {}
            _put(now_cand, "weather", _non_empty_str(first_live.get("weather")))
            _put(now_cand, "temp_c", _to_number(first_live.get("temperature")))
            _put(now_cand, "wind", _format_wind(first_live.get("winddirection"), first_live.get("windpower")))
            _put(now_cand, "humidity_pct", _to_int(first_live.get("humidity")))
            _put(now_cand, "reported_at", _non_empty_str(first_live.get("reporttime")))
            if now_cand:
                now_obj = now_cand

    forecast_items: list[dict[str, Any]] = []
    forecast_city = ""
    if all_ok and all_data is not None:
        forecasts = _as_list(all_data.get("forecasts"))
        first_fc = next((item for item in forecasts if isinstance(item, dict)), None)
        if first_fc is not None:
            forecast_city = _non_empty_str(first_fc.get("city")) or ""
            casts = _as_list(first_fc.get("casts"))
            for cast in casts[:_MAX_FORECAST_DAYS]:
                if not isinstance(cast, dict):
                    continue
                row: dict[str, Any] = {}
                _put(row, "date", _non_empty_str(cast.get("date")))
                _put(row, "day", _format_day_weather(cast.get("dayweather"), cast.get("daywind"), cast.get("daypower")))
                _put(
                    row,
                    "night",
                    _format_day_weather(cast.get("nightweather"), cast.get("nightwind"), cast.get("nightpower")),
                )
                _put(row, "temp_low_c", _to_int(cast.get("nighttemp")))
                _put(row, "temp_high_c", _to_int(cast.get("daytemp")))
                if row:
                    forecast_items.append(row)

    if now_obj is None and not forecast_items:
        return _err(f"未找到城市天气数据：{clean_city}", "not_found")

    out: dict[str, Any] = {"city": forecast_city or live_city or resolved_city_name}
    if now_obj is not None:
        out["now"] = now_obj
    out["forecast"] = forecast_items
    return _dumps(out)


async def _place_detail(id: str) -> str:
    clean_id = _non_empty_str(id)
    if clean_id is None:
        return _err("id 不能为空", "bad_request")
    data, http_err = await client.get("/v3/place/detail", {"id": clean_id})
    if data is None:
        return _err(http_err or "地点详情请求失败", "upstream_error")
    if data.get("status") != "1":
        return _err(f"获取地点详情失败：{data.get('info') or data.get('infocode') or 'unknown'}", "upstream_error")
    pois = _as_list(data.get("pois"))
    first = next((p for p in pois if isinstance(p, dict)), None)
    if first is None:
        return _err(f"未找到地点详情：{clean_id}", "not_found")
    return _dumps(_extract_poi(first, include_business_area=True))


search_places: BaseTool = StructuredTool.from_function(
    coroutine=_search_places,
    name="search_places",
    description=(
        "搜索地点（高德地图）。给了 near 时做周边搜索（返回 distance_m），否则做关键词搜索（给了 city 就限定在该城市）。"
        "地点参数接受名称或“经度,纬度”；评分、人均消费、电话、营业时间会在同一次搜索里返回，不需要逐个查详情。"
        "limit 默认 5，上限 10。"
    ),
)

plan_route: BaseTool = StructuredTool.from_function(
    coroutine=_plan_route,
    name="plan_route",
    description=(
        "规划两地出行路线（高德地图）。mode 必填，可选 transit（公交/地铁）、driving（驾车）、"
        "walking（步行）、bicycling（骑行）。origin 与 destination 直接传名称（尽量带城市）或“经度,纬度”，"
        "公交所需城市会自动从解析结果取得；有跨城歧义时会返回 candidates 列表。"
    ),
)

weather: BaseTool = StructuredTool.from_function(
    coroutine=_weather,
    name="weather",
    description="查询指定城市的实时天气与未来最多 4 天预报（高德地图）。city 传城市名或 6 位 adcode。",
)

place_detail: BaseTool = StructuredTool.from_function(
    coroutine=_place_detail,
    name="place_detail",
    description="按高德 POI id 查询单个地点的详细信息（电话、营业时间、评分、人均消费、商圈等）。",
)

TOOLS: list[BaseTool] = [search_places, plan_route, weather, place_detail]


def get_composite_tools() -> list[BaseTool]:
    return list(TOOLS)
