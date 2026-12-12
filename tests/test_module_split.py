# -*- coding: utf-8 -*-
"""模块拆分(2026-12)守卫 + 迁出模块的单元测试。

守卫部分专门防"拆分后悄悄失效"这一类回归(它们不会报错, 只会让测试变得空洞):
  - 数据源接缝(_get_dtm 等)只能经 flood_terrain.<名字> 调用, 否则对它打桩只对部分调用方生效;
  - 测试不得把"只经兼容门面导入、app.py 自身并不调用"的名字打桩到 app 上;
  - 各 flood_* 模块可以单独 import, 模块之间无环, 也不反向依赖 app。
单元部分用合成栅格直接测迁出的纯函数(A*、分级阈值、损失曲线、专题图产品等), 不依赖 dem/ 与 flood_out/。
断言行为而不断言源码字符串(守卫里的静态扫描除外, 它们检查的是调用约定本身)。"""
import ast
import datetime
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401,E402  PROJ 冲突修复(须在 import rasterio 之前)
import rasterio  # noqa: E402
from PIL import Image, ImageFont  # noqa: E402
from rasterio.transform import from_origin  # noqa: E402

from backend.floodviz.core import clock as app_clock  # noqa: E402

from backend.floodviz import app as app  # noqa: E402
from backend.floodviz.domain import evacuation as flood_evacuation  # noqa: E402
from backend.floodviz.domain import impact as flood_impact  # noqa: E402
from backend.floodviz.domain import rain as flood_rain  # noqa: E402
from backend.floodviz.domain import sim as flood_sim  # noqa: E402
from backend.floodviz.domain import terrain as flood_terrain  # noqa: E402
from backend.floodviz.domain import thematic as flood_thematic  # noqa: E402
from backend.floodviz.domain import warning as flood_warning  # noqa: E402
from backend.floodviz.core.config import (DEPTH_THRESH, M_PER_DEG_LAT, M_PER_DEG_LON_EQUATOR,  # noqa: E402
                             RETURNS_FALLBACK, RUNOFF_COEF)

FLOOD_MODULES = ("backend.floodviz.domain.terrain", "backend.floodviz.domain.impact",
                 "backend.floodviz.domain.warning", "backend.floodviz.domain.evacuation",
                 "backend.floodviz.domain.thematic", "backend.floodviz.domain.rain",
                 "backend.floodviz.domain.sim")
MODULE_FILES = {name: Path(sys.modules[name].__file__) for name in FLOOD_MODULES}
DOMAIN_DIR = Path(ROOT, "backend", "floodviz", "domain")
APP_FILE = Path(ROOT, "backend", "floodviz", "app.py")
SEAMS = ("_get_dtm", "_get_flood_model", "_load_depth_tif", "_get_buildings", "_get_pop")
# 各模块按约定各自定义的模块级名字, 不属于"迁出的定义"
PER_MODULE = {"ROOT", "_log"}


# ---------------- 拆分守卫 ----------------
def _bare_names(path, names):
    """源码里作为裸名字出现的 names: (行号, 名字)。排除属性访问 x.name 与 import 语句内部。"""
    found, prev, in_import = [], None, False
    for tok in tokenize.generate_tokens(io.StringIO(path.read_text(encoding="utf-8")).readline):
        starts_import = (tok.type == tokenize.NAME and tok.string in ("import", "from") and not in_import
                         and (prev is None or prev.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)))
        if starts_import:
            in_import = True
        is_attr = prev is not None and prev.type == tokenize.OP and prev.string == "."
        if tok.type == tokenize.NAME and tok.string in names and not is_attr and not in_import:
            found.append((tok.start[0], tok.string))
        if tok.type == tokenize.NEWLINE:
            in_import = False
        if tok.type not in (tokenize.NL, tokenize.COMMENT, tokenize.ENCODING):
            prev = tok
    return found


def _top_level_names(path):
    """模块顶层直接绑定的名字(函数/类/普通赋值; 不含模块级推导式泄漏的循环变量)。"""
    names = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names |= {n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name)}
    return names


def test_seams_exist_and_are_only_reached_through_their_module():
    """接缝是测试替换数据源的唯一入口: 定义在 flood_terrain, 其它模块(含 app.py)只能写 flood_terrain.xxx。"""
    terrain = MODULE_FILES["backend.floodviz.domain.terrain"]
    assert set(SEAMS) <= _top_level_names(terrain), "接缝名已变化, 请同步本测试与 flood_terrain 文件头说明"
    offenders = {}
    for path in sorted(Path(ROOT, "backend").rglob("*.py")):
        if path != terrain:
            hits = _bare_names(path, SEAMS)
            if hits:
                offenders[path.relative_to(ROOT).as_posix()] = hits
    assert not offenders, "以下文件用裸名字调用数据源接缝, 对 flood_terrain 打桩对它们不生效: %s" % offenders


def test_tests_never_patch_facade_only_names_on_app():
    """只经兼容门面导入、app.py 自身不调用的名字: setattr(app, 名字) 改不到任何调用方, 测试却照样通过。"""
    tree = ast.parse(APP_FILE.read_text(encoding="utf-8"))
    facade = {a.name for node in tree.body if isinstance(node, ast.ImportFrom) and node.module in FLOOD_MODULES
              for a in node.names}
    facade_only = {n for n in facade if not _bare_names(APP_FILE, {n})}
    assert set(SEAMS) <= facade_only, "接缝名应只经门面导入"
    patch = re.compile(r"\bsetattr\(\s*app\s*,\s*['\"](\w+)['\"]|(?<![\w.])app\.(\w+)\s*=(?!=)")
    offenders = []
    for path in sorted(Path(ROOT, "tests").glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
            for match in patch.finditer(line):
                name = match.group(1) or match.group(2)
                if name in facade_only:
                    offenders.append("%s:%d %s" % (path.name, lineno, name))
    assert not offenders, ("这些用例把已迁出的定义打桩在 app 上, 打桩不会生效. "
                           "请改为作用于它所属的模块(数据源接缝用 flood_terrain): %s" % offenders)


def test_app_facade_still_exposes_every_moved_definition():
    for mod in FLOOD_MODULES:
        for name in _top_level_names(MODULE_FILES[mod]) - PER_MODULE:
            assert getattr(app, name, None) is getattr(sys.modules[mod], name), "app.%s 不再指向 %s.%s" % (name, mod, name)


def test_flood_modules_import_graph_is_acyclic_and_app_is_a_leaf():
    imports = {}
    for mod in FLOOD_MODULES:
        deps = set()
        for node in ast.walk(ast.parse(MODULE_FILES[mod].read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                deps |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                deps.add(node.module)
        imports[mod] = deps
        assert "backend.floodviz.app" not in deps, "%s 不得反向依赖 app" % mod
    order = []
    while len(order) < len(FLOOD_MODULES):       # Kahn 拓扑排序: 每轮至少能取出一个不依赖剩余模块的模块
        ready = [m for m in FLOOD_MODULES if m not in order and not (imports[m] & set(FLOOD_MODULES) - set(order))]
        assert ready, "flood_* 模块之间存在循环 import: %s" % [m for m in FLOOD_MODULES if m not in order]
        order += ready


@pytest.mark.parametrize("mod", FLOOD_MODULES)
def test_flood_module_imports_standalone(mod):
    """单独 import 也必须成立(含 PROJ 修复先于 rasterio), 否则只能靠 app.py 的导入顺序侥幸工作。"""
    env = dict(os.environ, PYTHONPATH=ROOT, PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-c", "import %s" % mod], cwd=ROOT, env=env,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert result.returncode == 0, result.stderr[-800:]


# ---------------- 合成数据工具 ----------------
GRID = from_origin(113.300, 23.200, 0.001, -0.001)     # 0.001° 像元, 左上角 (113.300E, 23.200N)


def cell(r, c):
    """第 (r, c) 格的中心经纬度。"""
    lon, lat = GRID @ (c + 0.5, r + 0.5)
    return float(lon), float(lat)


def building(name, r, c, height=30.0, btype="住宅"):
    lon, lat = cell(r, c)
    return {"name": name, "lon": lon, "lat": lat, "height_m": height, "btype": btype, "area_m2": 600.0}


class _FakeModel:
    """确定性假模型: 陆格水深 = 径流深(扣排水), 供不依赖 DTM 的计算核心测试使用。"""

    def __init__(self, z):
        self.z = z
        self._dep_lab = np.ones(z.size, dtype="int32")

    def flood(self, q, area, drain_depth_m=0.0):
        depth = np.where(self.z > 0, max(q - drain_depth_m, 0.0), 0.0).astype("float32")
        level = round(float(q) * 10, 3)
        return depth, {"water_level_m": level, "levels": [{"dep": 1, "W_m": level}]}


def fake_terrain(monkeypatch, z, transform=GRID, buildings=()):
    monkeypatch.setattr(flood_terrain, "_get_dtm", lambda: (z, transform))
    monkeypatch.setattr(flood_terrain, "_get_flood_model", lambda: (_FakeModel(z), transform))
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: list(buildings))
    monkeypatch.setattr(flood_terrain, "_get_pop", lambda: None)


# ---------------- flood_terrain ----------------
def test_load_depth_tif_missing_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(flood_terrain, "ROOT", str(tmp_path))
    assert flood_terrain._load_depth_tif(100) is None


def test_get_dtm_missing_raises_actionable_error(monkeypatch, tmp_path):
    monkeypatch.setattr(flood_terrain, "ROOT", str(tmp_path))
    monkeypatch.setattr(flood_terrain, "_dtm_m", flood_terrain._Memo())
    with pytest.raises(RuntimeError, match="study_dtm.tif 缺失"):
        flood_terrain._get_dtm()


def test_sample_grid_uses_floor_and_bounds():
    arr = np.arange(25, dtype="float32").reshape(5, 5)
    assert flood_terrain._sample_grid(arr, GRID, *cell(0, 0)) == 0.0
    assert flood_terrain._sample_grid(arr, GRID, *cell(3, 3)) == arr[3, 3]
    assert flood_terrain._sample_grid(arr, GRID, 112.0, 23.0) is None            # 西侧越界
    assert flood_terrain._sample_grid(arr, GRID, 113.0, 23.1) is None            # 北侧越界
    assert flood_terrain._sample_grid(arr, None, *cell(0, 0)) is None            # 变换不可用不抛异常
    # floor 而非向零截断: 原点外半格(-0.5)不得回绕成第 0 格造成假命中
    assert flood_terrain._sample_grid(arr, GRID, 113.300 - 0.0005, cell(0, 0)[1]) is None


def test_zone_ratios_excludes_river_and_shallow_water():
    z = np.ones((4, 4), dtype="float32")
    z[0, :] = 0.0                                               # 第 0 行是河道
    depth = np.zeros((4, 4), dtype="float32")
    depth[1, 0] = DEPTH_THRESH + 0.01                           # 计入
    depth[2, 1] = DEPTH_THRESH - 0.01                           # 薄水不计
    zones = flood_terrain._zone_ratios(z, depth, grid=2)
    assert zones == [50.0, 0.0, 0.0, 0.0]                        # 左上区: 陆地 2 格, 淹 1 格


def test_building_type_rules():
    assert flood_terrain._building_type("天河体育馆", 10) == "公共"
    assert flood_terrain._building_type("某中心", 120) == "商业综合体"
    assert flood_terrain._building_type("某大厦", 70) == "商办"
    assert flood_terrain._building_type("某小区", 30) == "住宅"


def test_ring_area_m2_scales_with_latitude_and_shape():
    square = [(113.0, 23.0), (113.001, 23.0), (113.001, 23.001), (113.0, 23.001), (113.0, 23.0)]
    area = flood_terrain._ring_area_m2(square, 23.0)
    expected = 1e-6 * M_PER_DEG_LON_EQUATOR * np.cos(np.radians(23.0)) * M_PER_DEG_LAT
    assert area == pytest.approx(expected, rel=1e-6)
    assert flood_terrain._ring_area_m2(square, 60.0) == pytest.approx(expected / np.cos(np.radians(23.0)) * 0.5, rel=1e-6)
    triangle = [(113.0, 23.0), (113.001, 23.0), (113.0, 23.001), (113.0, 23.0)]
    assert flood_terrain._ring_area_m2(triangle, 23.0) == pytest.approx(area / 2, rel=1e-6)


def test_get_pop_reads_grid_and_degrades_on_corrupt_file(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(flood_terrain, "ROOT", str(tmp_path))
    monkeypatch.setattr(flood_terrain, "_pop_m", flood_terrain._Memo())
    assert flood_terrain._get_pop() is None                       # 文件不存在: 调用方走密度估算
    (tmp_path / "dem").mkdir()
    path = tmp_path / "dem" / "study_pop.tif"
    path.write_bytes(b"not a tiff")
    monkeypatch.setattr(flood_terrain, "_pop_m", flood_terrain._Memo())
    with caplog.at_level("WARNING", logger="flood"):
        assert flood_terrain._get_pop() is None                   # 文件损坏: 记告警后降级, 不抛异常
    assert any("study_pop.tif 读取失败" in record.getMessage() for record in caplog.records)
    with rasterio.open(path, "w", driver="GTiff", height=3, width=3, count=1, dtype="float32",
                       transform=GRID, crs="EPSG:4326") as dst:
        dst.write(np.full((1, 3, 3), 7.5, dtype="float32"))
    monkeypatch.setattr(flood_terrain, "_pop_m", flood_terrain._Memo())
    pop = flood_terrain._get_pop()
    assert pop.shape == (3, 3) and pop.dtype == np.float32 and (pop == 7.5).all()


# ---------------- flood_impact ----------------
def test_interp_curve_interpolates_and_saturates():
    pts = [(0.0, 0.0), (1.0, 0.10), (2.0, 0.30)]
    assert flood_impact._interp_curve(pts, -1.0) == 0.0           # 左端饱和
    assert flood_impact._interp_curve(pts, 0.5) == pytest.approx(0.05)
    assert flood_impact._interp_curve(pts, 1.5) == pytest.approx(0.20)
    assert flood_impact._interp_curve(pts, 9.0) == 0.30           # 右端饱和


def test_loss_rate_threshold_and_hazus_points():
    assert flood_impact._loss_rate(0.0) == 0.0 and flood_impact._loss_rate(DEPTH_THRESH) == 0.0
    assert flood_impact._loss_rate(1 * 0.3048, curve="hazus") == pytest.approx(0.09, abs=1e-9)   # 1ft ≈ 9%
    assert flood_impact._loss_rate(5 * 0.3048, curve="hazus") == pytest.approx(0.38, abs=1e-9)   # 5ft ≈ 38%
    assert flood_impact._loss_rate(99.0, curve="hazus") == 0.56  # 超出表列按末段饱和
    assert 0 < flood_impact._loss_rate(0.5) < flood_impact._loss_rate(1.5) < 0.85


def test_building_loss_floor_rule_and_fallbacks():
    rate = flood_impact._loss_rate(0.5)
    assert flood_impact._building_loss({"height_m": 32.0, "area_m2": 1000.0, "btype": "住宅"}, 0.0) == 0.0
    # 32m / 3.2 = 10 层 × 1000 m² × 8500 元 = 8500 万元重置价值 × 损失率
    assert flood_impact._building_loss({"height_m": 32.0, "area_m2": 1000.0, "btype": "住宅"}, 0.5) == pytest.approx(8500.0 * rate)
    unknown = {"height_m": 0.0, "area_m2": 1000.0, "btype": "未知"}     # 无高度按 6 层; 未知类型按住宅单价
    assert flood_impact._building_loss(unknown, 0.5) == pytest.approx(5100.0 * rate)


def test_hotspot_stats_empty_mask_ranking_and_shallow_skip():
    depth = np.zeros((6, 6), dtype="float32")
    transform = from_origin(113.3, 23.2, 0.001, -0.001)
    assert flood_impact.hotspot_stats(np.zeros((6, 6), dtype=bool), depth, transform) == []
    mask = np.zeros((6, 6), dtype=bool)
    mask[0:3, 0:3] = True
    mask[4, 4] = True
    depth[mask] = 1.0
    top = flood_impact.hotspot_stats(mask, depth, transform, top=1)
    assert len(top) == 1 and top[0]["area_km2"] > 0 and top[0]["max_depth_m"] == 1.0 and len(top[0]["bbox"]) == 4
    assert len(flood_impact.hotspot_stats(mask, depth, transform, top=8)) == 2
    mask[5, 5], depth[5, 5] = True, 0.0                          # 掩膜内水深未超阈值的斑块不进榜单
    items = flood_impact.hotspot_stats(mask, depth, transform, top=8)
    assert len(items) == 2 and all(item["max_depth_m"] > 0 for item in items)


def test_impact_stats_population_grid_or_density_estimate(monkeypatch):
    z = np.ones((4, 4), dtype="float32")
    depth = np.zeros((4, 4), dtype="float32")
    depth[0, 0] = 0.6
    pop = np.zeros((4, 4))
    pop[0, 0] = 120.0
    fake_terrain(monkeypatch, z, buildings=[building("甲", 0, 0), building("乙", 3, 3)])
    monkeypatch.setattr(flood_terrain, "_get_pop", lambda: pop)
    out = flood_impact.impact_stats(depth, GRID)
    assert out["pop_source"] == "worldpop" and out["affected_population"] == 120
    assert out["affected_buildings"] == 1 and out["buildings_total"] == 2
    assert out["top_buildings"][0]["name"] == "甲" and out["loss_by_type_wan"].keys() == {"住宅"}
    monkeypatch.setattr(flood_terrain, "_get_pop", lambda: None)
    out = flood_impact.impact_stats(depth, GRID)
    assert out["pop_source"] == "estimate"
    assert out["affected_population"] == pytest.approx(out["flooded_land_km2"] * flood_terrain.POP_DENSITY, abs=20)
    monkeypatch.setattr(flood_terrain, "_get_pop", lambda: np.zeros((2, 2)))    # 格网形状不符 -> 不采用
    assert flood_impact.impact_stats(depth, GRID)["pop_source"] == "estimate"


# ---------------- flood_warning ----------------
@pytest.mark.parametrize("ratio,level", [(20, "红色"), (19.9, "橙色"), (14, "橙色"), (13.9, "黄色"),
                                         (8, "黄色"), (7.9, "蓝色"), (3, "蓝色"), (2.9, "无"), (0, "无")])
def test_zone_level_thresholds(ratio, level):
    assert flood_warning._zone_level({"ratio": ratio}) == level


@pytest.mark.parametrize("area,level", [(1.6, "红色"), (1.3, "橙色"), (1.0, "黄色"), (0.6, "蓝色"), (0.59, "无")])
def test_city_level_thresholds(area, level):
    assert flood_warning._city_level_by_area(area) == level


def test_compute_warning_is_consistent_with_its_own_thresholds(monkeypatch):
    z = np.ones((6, 6), dtype="float32")
    depth = np.zeros((6, 6), dtype="float32")
    depth[:3, :] = 0.5
    monkeypatch.setattr(flood_terrain, "_get_dtm", lambda: (z, GRID))
    out = flood_warning._compute_warning(z, depth, "百年一遇")
    assert out["scenario"] == "百年一遇"
    assert out["city_level"] == flood_warning._city_level_by_area(out["flooded_area_km2"])
    assert out["city_rank"] == flood_warning._WARN_RANK[out["city_level"]]
    assert len(out["zones"]) == 9 and out["zones"][0]["level"] == "红色" and out["zones"][8]["level"] == "无"
    assert out["zones"][0]["ratio_pct"] == 100.0 and out["zones"][0]["max_depth_m"] == 0.5
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", out["published_at"])
    assert out["color"].startswith("#") and out["advice"]


# ---------------- flood_evacuation ----------------
def test_astar_rejects_blocked_start_and_unreachable_goal():
    blocked = np.zeros((5, 5), dtype=bool)
    blocked[0, 0] = True
    assert flood_evacuation._astar(blocked, (0, 0), (4, 4)) is None
    blocked = np.zeros((5, 5), dtype=bool)
    blocked[:, 2] = True                                           # 整列竖墙
    assert flood_evacuation._astar(blocked, (0, 0), (0, 4)) is None


def test_astar_path_is_continuous_and_goes_around_walls():
    blocked = np.zeros((7, 7), dtype=bool)
    blocked[1:5, 3] = True                                         # 中间竖墙, 仅顶行/底部两行留口
    path = flood_evacuation._astar(blocked, (3, 0), (3, 6))
    assert path[0] == (3, 0) and path[-1] == (3, 6)
    assert all(not blocked[r, c] for r, c in path)
    assert all(max(abs(a[0] - b[0]), abs(a[1] - b[1])) == 1 for a, b in zip(path, path[1:]))
    assert any(c == 3 and r in (0, 5, 6) for r, c in path)          # 必须从缺口穿过第 3 列


def test_astar_weighs_cell_cost():
    cost = lambda r, c: 50.0 if (r, c) == (2, 2) else 1.0            # noqa: E731
    path = flood_evacuation._astar(np.zeros((5, 5), dtype=bool), (2, 0), (2, 4), cost=cost)
    assert (2, 2) not in path and path[0] == (2, 0) and path[-1] == (2, 4)


def test_nearest_cell_ring_search():
    mask = np.zeros((9, 9), dtype=bool)
    assert flood_evacuation._nearest_cell(mask, 4, 4, max_ring=3) is None
    mask[4, 7] = True
    assert flood_evacuation._nearest_cell(mask, 4, 4) == (4, 7)     # 第 3 圈命中
    mask[4, 4] = True
    assert flood_evacuation._nearest_cell(mask, 4, 4) == (4, 4)     # 自身即所求


def test_island_labels_counts_components_with_8_neighbours():
    lab, sizes = flood_evacuation._island_labels(np.array([[0, 1, 0], [0, 1, 0], [0, 1, 0]], dtype=bool))
    assert sorted(sizes) == [3, 3] and lab[0, 0] != lab[0, 2] and lab[0, 0] == lab[2, 0] and (lab[:, 1] == -1).all()
    assert flood_evacuation._island_labels(np.array([[0, 1], [1, 0]], dtype=bool))[1] == [2]     # 对角相邻算连通


def test_pick_shelters_prefers_public_then_high_and_skips_flooded():
    base = dict(lon=113.3, lat=23.1, height_m=20.0)
    flooded = dict(base, name="图书馆", depth=0.5)
    low = dict(base, name="住宅", depth=0.0)
    high = dict(base, name="写字楼", height_m=120.0, depth=0.0)
    public = dict(base, name="体育中心", depth=0.0)
    no_depth = dict(base, name="学校")                             # 缺 depth 字段视为未受淹
    picked = flood_evacuation._pick_shelters([flooded, low, high, public, no_depth], k=6)
    by_name = {p["name"]: p for p in picked}
    assert set(by_name) == {"体育中心", "学校", "写字楼"}
    assert by_name["学校"]["type"] == "公共设施避难" and by_name["写字楼"]["type"] == "高层竖向避难"
    unnamed = flood_evacuation._pick_shelters([dict(base, name="", height_m=80.0)], k=6)
    assert [p["name"] for p in unnamed] == ["避难建筑1"]
    assert flood_evacuation._pick_shelters([], 6) == [] and flood_evacuation._pick_shelters([flooded], 6) == []


def _evac_grid():
    """30×30: 第 15 列是河道(不可通行), 把陆地切成左右两岛; 左上角 5×5 淹水 0.3m(易涝点)。"""
    z = np.ones((30, 30), dtype="float32")
    z[:, 15] = 0.0
    depth = np.zeros((30, 30), dtype="float32")
    depth[0:5, 0:5] = 0.3
    return z, depth


def test_evacuation_build_routes_to_shelter_on_same_island(monkeypatch):
    z, depth = _evac_grid()
    fake_terrain(monkeypatch, z, buildings=[building("某学校", 20, 5)])
    res = flood_evacuation._evacuation_build(100, 4, depth)
    assert [s["name"] for s in res["shelters"]] == ["某学校"]
    assert len(res["routes"]) == 1 and res["stranded"] == []
    route = res["routes"][0]
    assert route["to"]["type"] == "避难场所" and route["distance_m"] > 0
    assert route["points"][0] == [*map(lambda v: round(v, 6), cell(2, 2))]      # 从易涝点格心出发
    assert route["points"][-1] == [*map(lambda v: round(v, 6), cell(20, 5))]    # 到避难场所格心
    assert 2 <= len(route["points"]) <= 61                                         # 抽稀后的路径点数有界
    assert res["shelters"][0]["height_m"] == 30.0 and "strategy" in res


def test_evacuation_build_marks_island_without_shelter_as_stranded(monkeypatch):
    z, depth = _evac_grid()
    fake_terrain(monkeypatch, z, buildings=[building("某学校", 20, 20)])          # 避难所在河对岸
    res = flood_evacuation._evacuation_build(100, 4, depth)
    assert res["routes"] == [] and len(res["stranded"]) == 1
    assert res["stranded"][0]["area_km2"] > 0 and "舟艇救援" in res["stranded"][0]["reason"]


def test_evacuation_build_reports_when_nothing_is_dry(monkeypatch):
    z = np.ones((6, 6), dtype="float32")
    fake_terrain(monkeypatch, z, buildings=[building("某学校", 2, 2)])
    res = flood_evacuation._evacuation_build(100, 4, np.full((6, 6), 0.5, dtype="float32"))
    assert res["shelters"] == res["routes"] == res["stranded"] == [] and "无干燥" in res["note"]


def test_evacuation_core_missing_depth_and_cache(monkeypatch):
    monkeypatch.setattr(flood_evacuation, "_evac_m", flood_evacuation._Memo())
    monkeypatch.setattr(flood_terrain, "_load_depth_tif", lambda T: None)
    assert flood_evacuation._evacuation_core(100) is None
    z, depth = _evac_grid()
    monkeypatch.setattr(flood_terrain, "_load_depth_tif", lambda T: depth)
    fake_terrain(monkeypatch, z, buildings=[building("某学校", 20, 5)])
    monkeypatch.setattr(flood_evacuation, "_evac_m", flood_evacuation._Memo())    # None 也会被缓存, 换数据源后重置
    first = flood_evacuation._evacuation_core(100)
    assert first is flood_evacuation._evacuation_core(100)                      # 命中进程级缓存
    assert first is not flood_evacuation._evacuation_core(100, 2)                # 路线上限不同则另算


# ---------------- flood_sim ----------------
def test_bathtub_returns_display_level_and_field(monkeypatch):
    z = np.ones((3, 3), dtype="float32")
    fake_terrain(monkeypatch, z)
    level, depth = flood_sim._bathtub(z, 0.2)
    assert level == pytest.approx(2.0) and (depth == 0.2).all()


def test_online_sim_core_reports_extent_and_drain_effect(monkeypatch):
    z = np.ones((6, 6), dtype="float32")
    z[0, :] = 0.0                                                  # 第 0 行是河道
    fake_terrain(monkeypatch, z)
    out = flood_sim._online_sim_core(200, 0.5, top=3)
    assert out["runoff_depth_m"] == pytest.approx(0.1) and out["flooded_cells"] == 30
    assert out["max_depth_m"] == pytest.approx(0.1) and out["flooded_area_km2"] > 0
    assert len(out["extent"]["features"]) == 1
    assert out["extent"]["features"][0]["properties"]["W"] == pytest.approx(1.0)
    assert len(out["zones"]) == 9 and "impact" in out and "hotspots" in out
    drained = flood_sim._online_sim_core(200, 0.5, drain_mm=150)   # 排水 150mm > 径流 100mm: 不再淹没
    assert drained["flooded_cells"] == 0 and drained["extent"]["features"] == [] and drained["hotspots"] == []


def test_hydrograph_core_onset_monotonic_rise_and_outside_area(monkeypatch):
    fake_terrain(monkeypatch, np.ones((4, 4), dtype="float32"))
    out = flood_sim._hydrograph_core(*cell(1, 1), 300, 0.8)
    assert len(out["series"]) == 16 and out["flooded"] and out["onset_t_h"] == 7.5
    depths = [s["depth_m"] for s in out["series"]]
    assert depths == sorted(depths) and out["peak_depth_m"] == pytest.approx(depths[-1])
    first_wet = next(s for s in out["series"] if s["depth_m"] > DEPTH_THRESH)
    assert first_wet["t_h"] == out["onset_t_h"]                    # 起涨时刻 = 首个超阈值时次
    assert out["series"][-1]["t_h"] == 24.0
    assert flood_sim._hydrograph_core(110.0, 20.0, 300, 0.8) == {"error": "该点不在研究区陆域范围内"}
    fake_terrain(monkeypatch, np.zeros((4, 4), dtype="float32"))     # 水域格点同样拒绝
    assert "error" in flood_sim._hydrograph_core(*cell(1, 1), 300, 0.8)


def test_design_rain_reads_scenarios_with_fallback_table(monkeypatch, tmp_path):
    monkeypatch.setattr(flood_sim, "ROOT", str(tmp_path))
    assert flood_sim._design_rain(100) == float(RETURNS_FALLBACK[100])
    (tmp_path / "flood_out").mkdir()
    (tmp_path / "flood_out" / "scenarios.json").write_text(
        json.dumps([{"return_period_y": 100, "rain_mm": 333.3}]), encoding="utf-8")
    assert flood_sim._design_rain(100) == 333.3
    assert flood_sim._design_rain(50) == float(RETURNS_FALLBACK[50])          # 情景表缺项 -> 回退表


def test_ensemble_core_is_deterministic_and_bounded(monkeypatch):
    fake_terrain(monkeypatch, np.ones((5, 5), dtype="float32"))
    rain = DEPTH_THRESH * 1000 / RUNOFF_COEF                        # 让成员恰好跨过淹没阈值
    monkeypatch.setattr(flood_sim, "_design_rain", lambda T: rain)

    def run():
        monkeypatch.setattr(flood_sim, "_ens_m", flood_sim._Memo())
        return flood_sim._ensemble_core(100, n=12)

    out, again = run(), run()
    assert out["n"] == 12 and out["rain_mm"] == pytest.approx(rain)
    assert out["prob"].shape == (5, 5) and ((out["prob"] >= 0) & (out["prob"] <= 1)).all()
    assert np.allclose(out["prob"], out["prob"][0, 0]) and 0 < out["prob"][0, 0] < 1   # 成员间互有高低
    assert out["W_p10"] <= out["W_p50"] <= out["W_p90"] and out["area_min_km2"] <= out["area_max_km2"]
    np.testing.assert_allclose(out["prob"], again["prob"])                     # 固定种子: 可复现
    assert {k: again[k] for k in ("W_p10", "W_p50", "W_p90", "area_min_km2", "area_max_km2")} == {
        k: out[k] for k in ("W_p10", "W_p50", "W_p90", "area_min_km2", "area_max_km2")}


# ---------------- flood_rain ----------------
def test_om_now_index_pick_latest_past_hour_and_clamps():
    om = {"times": ["2026-12-11T23:00", "2026-12-12T00:00", "2026-12-12T01:00"], "precip": []}
    shanghai = datetime.timezone(datetime.timedelta(hours=8))
    at = lambda h, m=30: datetime.datetime(2026, 12, 12, h, m, tzinfo=shanghai)   # noqa: E731
    assert flood_rain._om_now_index(om, at(1)) == 2                # 当前整点
    assert flood_rain._om_now_index(om, at(0, 5)) == 1             # 取不晚于当前时刻的时次
    assert flood_rain._om_now_index(om, datetime.datetime(2026, 12, 10, tzinfo=shanghai)) == 0   # 不早于首时次


def test_om_now_index_rejects_naive_time_and_empty_series():
    with pytest.raises(ValueError, match="时区"):
        flood_rain._om_now_index({"times": ["2026-12-12T00:00"], "precip": []}, datetime.datetime(2026, 12, 12))
    with pytest.raises(ValueError, match="为空"):
        flood_rain._om_now_index({"times": [], "precip": []}, flood_rain._now_cn())


def test_intensity_level_thresholds():
    assert flood_rain._intensity_level(0.0) == ("无雨", "天气平静")
    assert [flood_rain._intensity_level(v)[0] for v in (0.1, 2.5, 8, 16, 60)] == ["小雨", "中雨", "大雨", "暴雨", "暴雨"]


# ---------------- flood_thematic ----------------
def _theme_grid():
    z = np.ones((6, 6), dtype="float32")
    z[0, :] = 0.0                                                  # 第 0 行是河道
    depth = np.zeros((6, 6), dtype="float32")
    depth[1:3, 1:3] = 0.3                                          # 4 格低危
    depth[3:5, 3:5] = 1.2                                          # 4 格高危
    return depth, z


def test_theme_hazard_bins_partition_land_cells(monkeypatch):
    depth, z = _theme_grid()
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: [])
    rgb, flood_any, legend, counts, flooded_fac = flood_thematic._theme_product_layers(depth, z, GRID, "hazard")
    assert len(legend) == len(flood_thematic._HAZ_BINS) == len(counts)
    assert counts == [4, 0, 4, 0] and sum(counts) == int(flood_any.sum()) == 8
    assert not flood_any[0].any() and flooded_fac == []            # 河道不计入
    assert rgb[1, 1].tolist() != [0, 0, 0] and rgb[5, 0].tolist() == [0, 0, 0]


def test_theme_extent_bins_and_unknown_product(monkeypatch):
    depth, z = _theme_grid()
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: [])
    rgb, flood_any, legend, counts, flooded_fac = flood_thematic._theme_product_layers(depth, z, GRID, "extent")
    assert len(legend) == len(flood_thematic._THEME_BINS) and int(flood_any.sum()) == 8 and not flood_any[0].any()
    other = flood_thematic._theme_product_layers(depth, z, GRID, "unknown")
    np.testing.assert_array_equal(other[0], rgb)
    np.testing.assert_array_equal(other[1], flood_any)


def test_theme_facilities_lists_flooded_public_buildings(monkeypatch):
    depth, z = _theme_grid()

    def at(name, r, c, btype):
        lon, lat = cell(r, c)
        return {"name": name, "lon": lon, "lat": lat, "height_m": 30.0, "btype": btype}
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: [
        at("图书馆", 3, 3, "公共"), at("", 1, 1, "公共"), at("学校", 5, 0, "公共"), at("商场", 3, 3, "商业综合体")])
    rgb, flood_any, legend, counts, flooded_fac = flood_thematic._theme_product_layers(depth, z, GRID, "facilities")
    assert [f["name"] for f in flooded_fac] == ["图书馆", "公共设施"]        # 按水深降序; 缺名补默认
    assert flooded_fac[0]["depth_m"] == 1.2 and flooded_fac[1]["depth_m"] == 0.3
    assert counts == [] and int(flood_any.sum()) == 8
    assert legend[0] == ("#e53935", "受淹公共设施 (2 栋)") and legend[1][1] == "未受淹公共设施"
    assert rgb[2, 2].tolist() == [185, 222, 248] and rgb[5, 0].tolist() == [0, 0, 0]


@pytest.mark.parametrize("product,title", [("extent", None), ("hazard", "自定义标题"), ("facilities", None)])
def test_theme_map_png_renders_same_bytes_for_same_input(monkeypatch, product, title):
    depth, z = _theme_grid()
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: [])
    monkeypatch.setattr(flood_thematic.app_clock, "file_mtime_text", lambda path, fmt=None: "2026-01-01 00:00")
    png = flood_thematic._theme_map_png(100, title, product, depth, z, GRID)
    assert png == flood_thematic._theme_map_png(100, title, product, depth, z, GRID)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(png)) as im:
        assert im.format == "PNG" and im.size == (1430, 1000)
    other = flood_thematic._theme_map_png(100, title, "hazard" if product != "hazard" else "extent", depth, z, GRID)
    assert other != png, "不同产品应得到不同的图"


def test_theme_facilities_product_draws_points_for_every_public_building(monkeypatch):
    depth, z = _theme_grid()

    def at(name, r, c, btype):
        lon, lat = cell(r, c)
        return {"name": name, "lon": lon, "lat": lat, "height_m": 30.0, "btype": btype}
    buildings = [at("图书馆", 3, 3, "公共"), at("学校", 5, 0, "公共"), at("商场", 3, 3, "商业综合体")]
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: list(buildings))
    monkeypatch.setattr(flood_thematic.app_clock, "file_mtime_text", lambda path, fmt=None: "2026-01-01 00:00")
    with_dry_school = flood_thematic._theme_map_png(100, None, "facilities", depth, z, GRID)
    buildings[:] = [at("图书馆", 3, 3, "公共"), at("商场", 3, 3, "商业综合体")]   # 去掉未受淹的公共设施
    assert flood_thematic._theme_map_png(100, None, "facilities", depth, z, GRID) != with_dry_school
    buildings.append(at("商城", 5, 0, "商业综合体"))                             # 同位置换成非公共建筑: 图不变
    assert flood_thematic._theme_map_png(100, None, "facilities", depth, z, GRID) != with_dry_school


def test_load_cjk_font_env_hint_bad_file_and_default_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("FLOOD_CJK_FONT", str(tmp_path))            # 路径存在但不是字体 -> 跳过, 继续探测
    assert flood_thematic._load_cjk_font(12) is not None
    real_truetype = ImageFont.truetype

    def no_font_file(path, *args, **kwargs):                       # 文件路径一律打不开; 只放行 PIL 内嵌(BytesIO)的默认字体
        if isinstance(path, (str, os.PathLike)):
            raise OSError("not a font")
        return real_truetype(path, *args, **kwargs)
    monkeypatch.setattr(ImageFont, "truetype", no_font_file)       # 系统候选全部失效 -> load_default() 兜底
    font = flood_thematic._load_cjk_font(12)                        # 与 Pillow 自带默认字体同类型(版本间基类不同, 不写死类名)
    assert type(font) is type(ImageFont.load_default()) and hasattr(font, "getbbox")


# ---------------- app_clock ----------------
def test_file_mtime_text_missing_file_falls_back_to_now(tmp_path):
    text = app_clock.file_mtime_text(str(tmp_path / "missing.tif"))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", text)
    parsed = datetime.datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=app_clock.CN_TZ)
    assert abs(parsed - app_clock.now()) < datetime.timedelta(minutes=2)


def test_file_mtime_text_is_beijing_time_regardless_of_host_timezone(tmp_path):
    path = tmp_path / "result.tif"
    path.write_bytes(b"x")
    os.utime(path, (1700000000, 1700000000))                       # 2023-11-14 22:13:20 UTC
    assert app_clock.file_mtime_text(str(path)) == "2023-11-15 06:13"
    assert app_clock.file_mtime_text(str(path), app_clock.FORMAT_TEXT) == "2023-11-15 06:13:20"
