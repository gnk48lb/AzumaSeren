"""
tests/smoke_amap_contract.py

离线契约测试（S2-1：12 个细粒度工具与快照已移除，改为验证 4 个高德复合工具契约与坐标规整）：
1. 验证 amap.get_tools() 返回 4 个复合工具（search_places / plan_route / weather / place_detail）。
2. 每个工具的 description 含中文且不含 Args:/Returns:。
3. 工具参数 schema 与 composite 实现签名契约一致性。
4. plan_route 的 mode 枚举与必填字段。
5. 坐标规整函数验证（去空白、全角转半角、小数位截断等）。
"""

import asyncio
import inspect
import sys

import app.tools.amap as amap
from app.tools.amap import composite, impl

EXPECTED_TOOL_NAMES = {"search_places", "plan_route", "weather", "place_detail"}


async def test_snapshot_file_consistency():
    tools = amap.get_tools()
    assert len(tools) == 4, f"高德复合工具数量应为 4，实际为 {len(tools)}"
    assert {t.name for t in tools} == EXPECTED_TOOL_NAMES


async def test_tools_contract():
    tools = amap.get_tools()
    assert len(tools) == 4, f"get_tools() 返回数量应为 4，实际为 {len(tools)}"
    assert {t.name for t in tools} == EXPECTED_TOOL_NAMES
    assert not any(t.name.startswith("maps_") for t in tools), "不应再注册细粒度 maps_* 工具"

    for t in tools:
        assert any("\u4e00" <= c <= "\u9fff" for c in t.description), f"{t.name} description 应含中文"
        assert "Args:" not in t.description, f"{t.name} description 不应含 Args:"
        assert "Returns:" not in t.description, f"{t.name} description 不应含 Returns:"

    tools_by_name = {t.name: t for t in tools}
    route_schema = tools_by_name["plan_route"].args_schema.model_json_schema()
    assert set(route_schema["required"]) == {"origin", "destination", "mode"}
    assert set(route_schema["properties"]["mode"]["enum"]) == {"transit", "driving", "walking", "bicycling"}


async def test_schema_matches_impl_signature():
    impl_map = {
        "search_places": composite._search_places,
        "plan_route": composite._plan_route,
        "weather": composite._weather,
        "place_detail": composite._place_detail,
    }
    for t in amap.get_tools():
        sig = inspect.signature(impl_map[t.name]).parameters
        schema = t.args_schema.model_json_schema()
        props = schema["properties"]
        req = schema.get("required", [])
        assert set(props) <= set(sig), f"{t.name}: schema 里有实现不接受的参数 {set(props) - set(sig)}"
        assert set(req) <= set(props), t.name
        need = {k for k, p in sig.items() if p.default is inspect.Parameter.empty}
        assert need <= set(req), f"{t.name}: 实现必填参数没在 schema.required 里 {need - set(req)}"


async def test_coord_validation():
    assert impl.is_coordinates("116.48,39.99") is True
    assert impl.is_coordinates(" 116.48, 39.99 ") is True
    assert impl.is_coordinates("市府路1号") is False


async def test_coordinate_normalization():
    from app.tools.amap import impl

    assert impl.normalize_coordinates("116.481488,39.990464") == "116.481488,39.990464"
    assert impl.normalize_coordinates(" 116.48 , 39.99 ") == "116.48,39.99"
    assert impl.normalize_coordinates("116.48，39.99") == "116.48,39.99"
    assert impl.normalize_coordinates("-0.5,39.99") == "-0.5,39.99"
    assert impl.normalize_coordinates("116.48148812,39.99046499") == "116.481488,39.990465"
    for invalid in ["市府路1号", "", "116.48", "116.48,39.99,10", "望京SOHO", None, 5]:
        assert impl.normalize_coordinates(invalid) is None, f"{invalid} 应返回 None"


SCENARIOS = [
    ("快照文件一致性检查", test_snapshot_file_consistency),
    ("12 个工具名称/描述/Schema 契约验证", test_tools_contract),
    ("工具参数签名契约验证", test_schema_matches_impl_signature),
    ("坐标格式拦截规则验证", test_coord_validation),
    ("坐标规整函数验证", test_coordinate_normalization),
]


def main():
    print("=" * 70)
    print("开始运行高德本地 Tool 契约离线冒烟测试...")
    print("=" * 70)
    passed = 0
    failed = 0

    for name, test_func in SCENARIOS:
        try:
            asyncio.run(test_func())
            print(f"  [PASS] {name}")
            passed += 1
        except Exception as e:
            print(f"  [FAIL] {name}: {e}")
            failed += 1

    print("=" * 70)
    print(f"测试结果汇总: PASS: {passed}/{len(SCENARIOS)}, FAIL: {failed}/{len(SCENARIOS)}")
    print("=" * 70)
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
