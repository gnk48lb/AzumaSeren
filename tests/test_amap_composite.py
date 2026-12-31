"""高德 4 个复合工具离线测试（httpx.MockTransport，不发真实网络请求）。"""

import json

import httpx
import pytest

from app import config
from app.tools.amap import client as amap_client
from app.tools.amap import composite


@pytest.fixture
async def install_handler(monkeypatch):
    monkeypatch.setattr(config, "AMAP_API_KEY", "TEST_KEY_FOR_COMPOSITE")
    clients: list[httpx.AsyncClient] = []

    def install(handler):
        c = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://restapi.amap.com")
        clients.append(c)
        amap_client.set_client(c)

    yield install
    amap_client.set_client(None)
    for c in clients:
        await c.aclose()


async def test_search_places_keyword_and_empty_omission(install_handler):
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert request.url.path == "/v3/place/text"
        assert request.url.params["extensions"] == "all"
        assert request.url.params["city"] == "上海"
        assert request.url.params["citylimit"] == "true"
        assert request.url.params["offset"] == "5"
        pois = [
            {
                "id": f"B00{i}",
                "name": f"本帮菜馆{i}",
                "type": "餐饮服务;中餐厅;本帮菜",
                "address": f"中山东一路{i}号",
                "location": f"121.490{i},31.239{i}",
                "tel": "021-63210000" if i == 0 else [],
                "biz_ext": {
                    "rating": "4.7" if i == 0 else [],
                    "cost": "168" if i == 0 else "",
                    "open_time": "11:00-22:00" if i == 0 else [],
                },
                "photos": [{"url": "https://example.com/photo.jpg"}],
                "polyline": "121.4,31.2;121.5,31.3",
            }
            for i in range(6)  # 返回 6 条，验证截断到 limit=5
        ]
        return httpx.Response(200, json={"status": "1", "pois": pois})

    install_handler(handler)
    raw = await composite.search_places.ainvoke({"query": "本帮菜", "city": "上海"})
    assert len(captured) == 1
    assert " " not in raw  # 紧凑 JSON（测试数据不含空格）
    assert len(raw) <= 1500
    assert "photos" not in raw and "polyline" not in raw

    data = json.loads(raw)
    assert "center" not in data
    assert len(data["places"]) == 5
    first = data["places"][0]
    assert first == {
        "id": "B000",
        "name": "本帮菜馆0",
        "type": "餐饮服务;中餐厅;本帮菜",
        "address": "中山东一路0号",
        "location": "121.4900,31.2390",
        "rating": 4.7,
        "avg_cost_cny": 168,
        "tel": "021-63210000",
        "open_hours": "11:00-22:00",
    }
    second = data["places"][1]
    assert "tel" not in second
    assert "rating" not in second
    assert "avg_cost_cny" not in second
    assert "open_hours" not in second


async def test_search_places_around_and_limit_clamp(install_handler):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v3/place/text":
            assert request.url.params["keywords"] == "外滩"
            assert request.url.params["city"] == "上海"
            assert request.url.params["citylimit"] == "true"
            assert request.url.params["offset"] == "10"
            assert request.url.params["extensions"] == "all"
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "name": "外滩",
                            "location": "121.492127,31.233516",
                            "cityname": "上海市",
                            "citycode": "021",
                            "adcode": "310101",
                            "adname": "黄浦区",
                        }
                    ],
                },
            )
        if request.url.path == "/v3/place/around":
            assert request.url.params["location"] == "121.492127,31.233516"
            assert request.url.params["offset"] == "10"  # limit=20 被夹紧到 10
            assert request.url.params["radius"] == "1500"
            assert request.url.params["extensions"] == "all"
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "id": "P1",
                            "name": "老正兴",
                            "type": "餐饮服务;中餐厅;本帮菜",
                            "address": "福州路556号",
                            "location": "121.48,31.23",
                            "distance": "350",
                            "biz_ext": {"rating": "4.5", "cost": "120.5", "open_time": []},
                            "tel": [],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    install_handler(handler)
    data = json.loads(
        await composite.search_places.ainvoke(
            {"query": "本帮菜", "near": "外滩", "city": "上海", "radius_m": 1500, "limit": 20}
        )
    )
    assert paths == ["/v3/place/text", "/v3/place/around"]
    assert data["center"] == {"name": "外滩", "location": "121.492127,31.233516", "district": "黄浦区"}
    assert data["places"] == [
        {
            "id": "P1",
            "name": "老正兴",
            "type": "餐饮服务;中餐厅;本帮菜",
            "address": "福州路556号",
            "location": "121.48,31.23",
            "distance_m": 350,
            "rating": 4.5,
            "avg_cost_cny": 120.5,
        }
    ]


async def test_search_places_ambiguity_and_bad_request(install_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/place/text"
        return httpx.Response(
            200,
            json={
                "status": "1",
                "pois": [
                    {"name": "万达广场", "cityname": "北京市", "location": "116.4,39.9"},
                    {"name": "万达广场", "cityname": "上海市", "location": "121.4,31.2"},
                ],
            },
        )

    install_handler(handler)
    amb = json.loads(await composite.search_places.ainvoke({"query": "咖啡", "near": "万达广场"}))
    assert amb["code"] == "ambiguous_place"
    assert amb["candidates"] == ["北京市 万达广场", "上海市 万达广场"]

    bad = json.loads(await composite.search_places.ainvoke({"query": "   "}))
    assert bad["code"] == "bad_request"


async def test_plan_route_transit_auto_city(install_handler):
    transit_params: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/place/text":
            kw = request.url.params["keywords"]
            if kw == "虹桥火车站":
                return httpx.Response(
                    200,
                    json={
                        "status": "1",
                        "pois": [
                            {
                                "name": "虹桥火车站",
                                "cityname": [],  # 空数组时回落到 pname
                                "pname": "上海市",
                                "adname": "闵行区",
                                "location": "121.320,31.194",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "name": "外滩",
                            "cityname": "上海市",
                            "adname": "黄浦区",
                            "location": "121.492127,31.233516",
                        }
                    ],
                },
            )
        if request.url.path == "/v3/direction/transit/integrated":
            transit_params.update(dict(request.url.params))
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "route": {
                        "origin": "121.320,31.194",
                        "destination": "121.492127,31.233516",
                        "distance": "18500",
                        "transits": [
                            {
                                "duration": "2400",
                                "cost": "5",
                                "walking_distance": "650",
                                "segments": [
                                    {
                                        "walking": {"distance": "200", "steps": []},
                                        "bus": {
                                            "buslines": [
                                                {
                                                    "name": "地铁10号线",
                                                    "departure_stop": {"name": "虹桥火车站"},
                                                    "arrival_stop": {"name": "南京东路"},
                                                    "distance": "17500",
                                                    "duration": "2000",
                                                    "via_stops": [{"name": "s1"}, {"name": "s2"}],
                                                }
                                            ]
                                        },
                                    },
                                    {
                                        "walking": {"distance": "450", "steps": []},
                                        "bus": {"buslines": []},
                                    },
                                ],
                            },
                            {
                                "duration": "2700",
                                "cost": "4",
                                "walking_distance": "800",
                                "segments": [
                                    {
                                        "bus": {
                                            "buslines": [{"name": "地铁2号线(徐泾东--浦东国际机场)", "via_stops": []}]
                                        }
                                    }
                                ],
                            },
                            {
                                "duration": "3100",
                                "cost": "6",
                                "walking_distance": "500",
                                "segments": [{"bus": {"buslines": [{"name": "虹桥枢纽4路", "via_stops": []}]}}],
                            },
                            {
                                "duration": "3500",
                                "cost": "7",
                                "walking_distance": "900",
                                "segments": [{"bus": {"buslines": [{"name": "999路", "via_stops": []}]}}],
                            },
                        ],
                    },
                },
            )
        return httpx.Response(404)

    install_handler(handler)
    raw = await composite.plan_route.ainvoke({"origin": "虹桥火车站", "destination": "外滩", "mode": "transit"})
    assert len(raw) <= 1200
    assert transit_params["city"] == "上海市"
    assert transit_params["cityd"] == "上海市"

    data = json.loads(raw)
    assert data["mode"] == "transit"
    assert data["origin"] == {"name": "虹桥火车站", "location": "121.320,31.194", "district": "闵行区"}
    assert data["destination"] == {"name": "外滩", "location": "121.492127,31.233516", "district": "黄浦区"}
    assert data["distance_m"] == 18500
    assert data["duration_s"] == 2400
    assert data["fare_cny"] == 5
    assert data["walking_distance_m"] == 650
    assert data["transfers"] == 0
    assert data["steps"] == ["乘地铁10号线（虹桥火车站→南京东路，3站）", "步行450米"]
    assert len(data["alternatives"]) == 2
    assert "地铁2号线" in data["alternatives"][0]


async def test_plan_route_transit_coord_auto_regeocode(install_handler):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v3/geocode/regeo":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "regeocode": {"addressComponent": {"province": "北京市", "city": [], "district": "海淀区"}},
                },
            )
        if request.url.path == "/v3/direction/transit/integrated":
            assert request.url.params["city"] == "北京市"
            assert request.url.params["cityd"] == "北京市"
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "route": {
                        "distance": "5000",
                        "transits": [{"duration": "900", "cost": [], "walking_distance": "300", "segments": []}],
                    },
                },
            )
        return httpx.Response(404)

    install_handler(handler)
    data = json.loads(
        await composite.plan_route.ainvoke({"origin": "116.3,39.9", "destination": "116.4,39.9", "mode": "transit"})
    )
    assert "/v3/geocode/regeo" in paths
    assert data["distance_m"] == 5000
    assert data["duration_s"] == 900
    assert "fare_cny" not in data  # 空数组已省略


async def test_plan_route_driving_steps_capped_and_toll(install_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/direction/driving"
        return httpx.Response(
            200,
            json={
                "status": "1",
                "route": {
                    "origin": "116.3,39.9",
                    "destination": "116.5,39.9",
                    "paths": [
                        {
                            "distance": "20000",
                            "duration": "1800",
                            "tolls": "15",
                            "steps": [{"instruction": f"第{i}步直行"} for i in range(1, 15)],
                        },
                        {"distance": "22000", "duration": "1900", "tolls": "0", "steps": []},
                    ],
                },
            },
        )

    install_handler(handler)
    data = json.loads(
        await composite.plan_route.ainvoke({"origin": "116.3,39.9", "destination": "116.5,39.9", "mode": "driving"})
    )
    assert data["mode"] == "driving"
    assert data["distance_m"] == 20000
    assert data["duration_s"] == 1800
    assert data["toll_cny"] == 15
    assert len(data["steps"]) == 10
    assert data["steps"][-1] == "其余 5 步已略"
    assert len(data["alternatives"]) == 1
    assert "过路费" not in data["alternatives"][0]


async def test_plan_route_walking_and_bicycling(install_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/direction/walking":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "route": {
                        "origin": "116.3,39.9",
                        "destination": "116.31,39.9",
                        "paths": [{"distance": "800", "duration": "600", "steps": [{"instruction": "向东步行800米"}]}],
                    },
                },
            )
        if request.url.path == "/v4/direction/bicycling":
            return httpx.Response(
                200,
                json={
                    "errcode": 0,
                    "data": {
                        "origin": "116.3,39.9",
                        "destination": "116.31,39.9",
                        "paths": [{"distance": 900, "duration": 240, "steps": [{"instruction": "向东骑行900米"}]}],
                    },
                },
            )
        return httpx.Response(404)

    install_handler(handler)
    walk = json.loads(
        await composite.plan_route.ainvoke({"origin": "116.3,39.9", "destination": "116.31,39.9", "mode": "walking"})
    )
    assert walk["distance_m"] == 800 and walk["duration_s"] == 600 and walk["steps"] == ["向东步行800米"]

    bike = json.loads(
        await composite.plan_route.ainvoke({"origin": "116.3,39.9", "destination": "116.31,39.9", "mode": "bicycling"})
    )
    assert bike["distance_m"] == 900 and bike["duration_s"] == 240 and bike["steps"] == ["向东骑行900米"]


async def test_plan_route_errors(install_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/place/text":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {"name": "火车站", "cityname": "北京市", "location": "116.1,39.1"},
                        {"name": "火车站", "cityname": "廊坊市", "location": "116.7,39.5"},
                    ],
                },
            )
        return httpx.Response(200, json={"status": "0", "info": "ENGINE_RESPONSE_DATA_ERROR", "infocode": "20803"})

    install_handler(handler)
    bad_mode = json.loads(await composite._plan_route("116.3,39.9", "116.4,39.9", "subway"))  # type: ignore[arg-type]
    assert bad_mode["code"] == "bad_request"

    amb = json.loads(
        await composite.plan_route.ainvoke({"origin": "火车站", "destination": "116.4,39.9", "mode": "driving"})
    )
    assert amb["code"] == "ambiguous_place"
    assert amb["candidates"] == ["北京市 火车站", "廊坊市 火车站"]

    upstream = json.loads(
        await composite.plan_route.ainvoke({"origin": "116.3,39.9", "destination": "116.4,39.9", "mode": "walking"})
    )
    assert upstream["code"] == "upstream_error"


async def test_weather_now_and_forecast_and_empty_humidity(install_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/geocode/geo":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "geocodes": [
                        {"province": "上海市", "city": "上海市", "adcode": "310000", "location": "121.4,31.2"}
                    ],
                },
            )
        if request.url.path == "/v3/weather/weatherInfo":
            if request.url.params["extensions"] == "base":
                return httpx.Response(
                    200,
                    json={
                        "status": "1",
                        "lives": [
                            {
                                "city": "上海市",
                                "weather": "晴",
                                "temperature": "22",
                                "winddirection": "东南",
                                "windpower": "≤3",
                                "humidity": [],
                                "reporttime": "2026-12-31 12:00:00",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "forecasts": [
                        {
                            "city": "上海市",
                            "casts": [
                                {
                                    "date": f"2026-12-0{i}",
                                    "dayweather": "晴",
                                    "nightweather": "多云",
                                    "daytemp": str(18 + i),
                                    "nighttemp": str(10 + i),
                                    "daywind": "东",
                                    "daypower": "3",
                                    "nightwind": "东",
                                    "nightpower": "2",
                                }
                                for i in range(1, 6)
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    install_handler(handler)
    data = json.loads(await composite.weather.ainvoke({"city": "上海"}))
    assert data["city"] == "上海市"
    assert data["now"] == {
        "weather": "晴",
        "temp_c": 22,
        "wind": "东南风≤3级",
        "reported_at": "2026-12-31 12:00:00",
    }
    assert "humidity_pct" not in data["now"]
    assert len(data["forecast"]) == 4
    assert data["forecast"][0] == {
        "date": "2026-12-01",
        "day": "晴 东风3级",
        "night": "多云 东风2级",
        "temp_low_c": 11,
        "temp_high_c": 19,
    }


async def test_weather_errors_and_partial_live_failure(install_handler):
    mode = {"fail_base": True, "fail_all": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/weather/weatherInfo":
            if request.url.params["extensions"] == "base" and mode["fail_base"]:
                return httpx.Response(200, json={"status": "0", "info": "DAILY_QUERY_OVER_LIMIT"})
            if request.url.params["extensions"] == "all":
                if mode["fail_all"]:
                    return httpx.Response(200, json={"status": "0", "info": "INVALID_USER_KEY"})
                return httpx.Response(
                    200,
                    json={
                        "status": "1",
                        "forecasts": [
                            {
                                "city": "北京市",
                                "casts": [
                                    {
                                        "date": "2026-12-31",
                                        "dayweather": "晴",
                                        "nightweather": "晴",
                                        "daytemp": "5",
                                        "nighttemp": "-4",
                                        "daywind": [],
                                        "daypower": [],
                                    }
                                ],
                            }
                        ],
                    },
                )
        return httpx.Response(404)

    install_handler(handler)
    partial = json.loads(await composite.weather.ainvoke({"city": "110100"}))
    assert "now" not in partial
    assert partial["city"] == "北京市"
    assert partial["forecast"][0]["day"] == "晴"

    mode["fail_all"] = True
    failed = json.loads(await composite.weather.ainvoke({"city": "110100"}))
    assert failed["code"] == "upstream_error"


async def test_resolve_place_prefers_poi_over_geocode_and_skips_geo(install_handler):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v3/place/text":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "name": "外滩观景台",
                            "cityname": "上海市",
                            "citycode": "021",
                            "adcode": "310101",
                            "adname": "黄浦区",
                            "location": "121.491000,31.234000",
                        },
                        {
                            "name": "外滩(黄浦江畔)",
                            "cityname": "上海市",
                            "citycode": "021",
                            "adcode": "310101",
                            "adname": "黄浦区",
                            "location": "121.492127,31.233516",
                        },
                    ],
                },
            )
        if request.url.path == "/v3/geocode/geo":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "geocodes": [{"province": "上海市", "city": "上海市", "location": "121.497253,31.238235"}],
                },
            )
        if request.url.path == "/v3/place/around":
            assert request.url.params["location"] == "121.492127,31.233516"
            return httpx.Response(200, json={"status": "1", "pois": []})
        return httpx.Response(404)

    install_handler(handler)
    data = json.loads(await composite.search_places.ainvoke({"query": "本帮菜", "near": "外滩", "city": "上海"}))
    assert paths == ["/v3/place/text", "/v3/place/around"]
    assert data["center"] == {
        "name": "外滩(黄浦江畔)",
        "location": "121.492127,31.233516",
        "district": "黄浦区",
    }


async def test_resolve_place_street_address_uses_geocode_only(install_handler):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v3/geocode/geo":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "geocodes": [
                        {
                            "province": "上海市",
                            "city": "上海市",
                            "district": "黄浦区",
                            "adcode": "310101",
                            "citycode": "021",
                            "location": "121.4901,31.2392",
                        }
                    ],
                },
            )
        if request.url.path == "/v3/place/around":
            assert request.url.params["location"] == "121.4901,31.2392"
            return httpx.Response(200, json={"status": "1", "pois": []})
        return httpx.Response(404)

    install_handler(handler)
    data = json.loads(await composite.search_places.ainvoke({"query": "咖啡", "near": "中山东一路1号", "city": "上海"}))
    assert paths == ["/v3/geocode/geo", "/v3/place/around"]
    assert data["center"] == {"name": "中山东一路1号", "location": "121.4901,31.2392", "district": "黄浦区"}


async def test_resolve_place_poi_empty_and_failure_fallback_to_geocode(install_handler, caplog):
    mode = {"case": "empty"}
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v3/place/text":
            if mode["case"] == "empty":
                return httpx.Response(200, json={"status": "1", "pois": [], "suggestion": {"cities": []}})
            return httpx.Response(500, text="boom")
        if request.url.path == "/v3/geocode/geo":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "geocodes": [{"province": "上海市", "city": "上海市", "location": "121.45,31.22"}],
                },
            )
        if request.url.path == "/v3/place/around":
            return httpx.Response(200, json={"status": "1", "pois": []})
        return httpx.Response(404)

    install_handler(handler)
    data = json.loads(await composite.search_places.ainvoke({"query": "茶馆", "near": "冷门小亭", "city": "上海"}))
    assert paths == ["/v3/place/text", "/v3/geocode/geo", "/v3/place/around"]
    assert data["center"] == {"name": "冷门小亭", "location": "121.45,31.22"}

    paths.clear()
    mode["case"] = "error"
    with caplog.at_level("WARNING", logger="app.tools.amap.composite"):
        data2 = json.loads(await composite.search_places.ainvoke({"query": "茶馆", "near": "冷门小亭", "city": "上海"}))
    assert paths == ["/v3/place/text", "/v3/geocode/geo", "/v3/place/around"]
    assert data2["center"]["location"] == "121.45,31.22"
    assert any("退回地理编码" in r.message for r in caplog.records)


async def test_resolve_place_poi_cross_city_ambiguity_and_suggestion_cities(install_handler):
    mode = {"case": "exact_multi"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/place/text"
        if mode["case"] == "exact_multi":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {"name": "万达广场", "cityname": "北京市", "location": "116.1,39.9"},
                        {"name": "万达广场(CBD店)", "cityname": "北京市", "location": "116.2,39.9"},
                        {"name": "万达广场(五角场)", "cityname": "上海市", "location": "121.5,31.3"},
                        {"name": "万达广场", "cityname": "广州市", "location": "113.3,23.1"},
                        {"name": "万达广场", "cityname": "杭州市", "location": "120.1,30.2"},
                        {"name": "万达广场", "cityname": "南京市", "location": "118.8,31.9"},
                    ],
                },
            )
        if mode["case"] == "partial_multi":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {"name": "奥林匹克公园A", "cityname": "北京市", "location": "116.3,40.0"},
                        {"name": "奥林匹克公园B", "cityname": "上海市", "location": "121.4,31.2"},
                    ],
                },
            )
        if mode["case"] == "exact_wins":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "name": "人民广场(地铁站)",
                            "cityname": "上海市",
                            "adname": "黄浦区",
                            "location": "121.47,31.23",
                        },
                        {"name": "人民广场商圈", "cityname": "北京市", "location": "116.4,39.9"},
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "1",
                "pois": [],
                "suggestion": {"cities": [{"name": "北京市"}, {"name": "上海市"}]},
            },
        )

    install_handler(handler)
    amb_exact = json.loads(await composite.search_places.ainvoke({"query": "咖啡", "near": "万达广场"}))
    assert amb_exact["code"] == "ambiguous_place"
    assert amb_exact["candidates"] == [
        "北京市 万达广场",
        "上海市 万达广场(五角场)",
        "广州市 万达广场",
        "杭州市 万达广场",
    ]

    mode["case"] = "partial_multi"
    amb_partial = json.loads(await composite.search_places.ainvoke({"query": "咖啡", "near": "奥林匹克"}))
    assert amb_partial["code"] == "ambiguous_place"
    assert amb_partial["candidates"] == ["北京市 奥林匹克公园A", "上海市 奥林匹克公园B"]

    mode["case"] = "suggestion"
    amb_sug = json.loads(await composite.search_places.ainvoke({"query": "咖啡", "near": "中央公园"}))
    assert amb_sug["code"] == "ambiguous_place"
    assert amb_sug["candidates"] == ["北京市", "上海市"]

    mode["case"] = "exact_wins"
    place, err_json = await composite._resolve_place("人民广场", None, "origin", prefer_poi=True)
    assert err_json is None and place is not None
    assert place.name == "人民广场(地铁站)" and place.city == "上海市" and place.district == "黄浦区"


async def test_weather_uses_geocode_and_never_calls_poi_search(install_handler):
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v3/geocode/geo":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "geocodes": [
                        {"province": "上海市", "city": "上海市", "adcode": "310000", "location": "121.4,31.2"}
                    ],
                },
            )
        if request.url.path == "/v3/weather/weatherInfo":
            if request.url.params["extensions"] == "base":
                return httpx.Response(
                    200,
                    json={"status": "1", "lives": [{"city": "上海市", "weather": "晴", "temperature": "20"}]},
                )
            return httpx.Response(200, json={"status": "1", "forecasts": [{"city": "上海市", "casts": []}]})
        return httpx.Response(404)

    install_handler(handler)
    res = json.loads(await composite.weather.ainvoke({"city": "上海"}))
    assert "/v3/place/text" not in paths
    assert paths.count("/v3/geocode/geo") == 1
    assert res["city"] == "上海市"


def test_summarize_transit_formats_direction_and_preserves_other_names():
    transit = {
        "segments": [
            {
                "bus": {
                    "buslines": [
                        {
                            "name": "地铁2号线(蟠祥路·国家会计学院--浦东1号2号航站楼)",
                            "departure_stop": {"name": "虹桥火车站"},
                            "arrival_stop": {"name": "陆家嘴"},
                            "distance": "20000",
                            "via_stops": [{"name": f"s{i}"} for i in range(11)],
                        }
                    ]
                }
            },
            {
                "bus": {
                    "buslines": [
                        {
                            "name": "地铁4号线(环线)",
                            "departure_stop": {"name": "世纪大道"},
                            "arrival_stop": {"name": "中山公园"},
                            "distance": "12000",
                            "via_stops": [{"name": "a"}],
                        }
                    ]
                }
            },
        ]
    }
    steps, transfers, _dist = composite._summarize_transit(transit)
    assert transfers == 1
    assert steps == [
        "乘地铁2号线（开往浦东1号2号航站楼方向，虹桥火车站→陆家嘴，12站）",
        "乘地铁4号线(环线)（世纪大道→中山公园，2站）",
    ]


async def test_place_detail_normal_not_found_and_error(install_handler):
    def handler(request: httpx.Request) -> httpx.Response:
        poi_id = request.url.params.get("id")
        if poi_id == "B001":
            return httpx.Response(
                200,
                json={
                    "status": "1",
                    "pois": [
                        {
                            "id": "B001",
                            "name": "老饭店",
                            "type": "餐饮服务;中餐厅;本帮菜",
                            "address": "福佑路242号",
                            "location": "121.492,31.227",
                            "tel": "021-63552275",
                            "business_area": "豫园",
                            "biz_ext": {"rating": "4.6", "cost": "135", "open_time": "11:00-21:00"},
                            "photos": [{"url": "https://example.com/a.jpg"}],
                        }
                    ],
                },
            )
        if poi_id == "EMPTY":
            return httpx.Response(200, json={"status": "1", "pois": []})
        return httpx.Response(500, text="server boom")

    install_handler(handler)
    ok = json.loads(await composite.place_detail.ainvoke({"id": "B001"}))
    assert ok == {
        "id": "B001",
        "name": "老饭店",
        "type": "餐饮服务;中餐厅;本帮菜",
        "address": "福佑路242号",
        "location": "121.492,31.227",
        "tel": "021-63552275",
        "open_hours": "11:00-21:00",
        "rating": 4.6,
        "avg_cost_cny": 135,
        "business_area": "豫园",
    }
    assert "photos" not in ok

    missing = json.loads(await composite.place_detail.ainvoke({"id": "EMPTY"}))
    assert missing["code"] == "not_found"

    err = json.loads(await composite.place_detail.ainvoke({"id": "BOOM"}))
    assert err["code"] == "upstream_error"
