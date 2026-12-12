# -*- coding: utf-8 -*-
"""离线管线与工具脚本的加固回归(2026-12): 每条对应一个已核实的缺陷, 均先红后绿。
全部使用 tmp_path 与合成数据: 不联网、不重训、不写入仓库内的数据文件。"""
import ast
import builtins
import json
import sys
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401,E402  PROJ 冲突修复(须在 import rasterio 之前)
import rasterio
from rasterio.transform import from_origin
from backend.floodviz.ml import satellite as sat_data
from pipeline import fetch_pop, realevent_beijiang, train_unet, water_level_inversion
from tools import download_web_libs, export_geoscene, fetch_facilities, make_cogs, tile_flood


# ---------------- [P0] 人口格网重采样必须保持总量 ----------------
def test_population_resample_conserves_total():
    """WorldPop 是"人/像元"。双线性重采样保持的是像元值而不是总量: 目标像元数是源的 9 倍时,
    逐像元值不变、合计放大 9 倍 —— /api/impact 的受影响人口随之放大。"""
    pop = np.full((2, 2), 100.0, "float32")                      # 4 个 0.001° 源像元, 共 400 人
    src_tf = from_origin(113.30, 23.10, 0.001, 0.001)
    dst_tf = from_origin(113.30, 23.10, 0.001 / 3, 0.001 / 3)    # 6×6: 每个源像元含 9 个目标像元
    crs = rasterio.crs.CRS.from_epsg(4326)
    out = fetch_pop.resample_population(pop, src_tf, crs, dst_tf, crs, (6, 6))
    assert out.shape == (6, 6) and out.dtype == "float32"
    assert abs(float(out.sum()) - 400.0) < 4.0, out.sum()        # 旧实现: 3600
    assert np.all(out > 11) and np.all(out < 11.3)               # 每个目标像元 ≈ 100/9


def test_population_resample_keeps_nodata_as_zero():
    """像元面积随纬度变化(逐行换算); 源窗口里的 0(nodata)重采样后仍是 0。"""
    pop = np.zeros((2, 4), "float32")                             # 左半 2 列每像元 100 人(共 400), 右半为 nodata
    pop[:, :2] = 100.0
    src_tf = from_origin(113.30, 23.10, 0.001, 0.001)
    dst_tf = from_origin(113.30, 23.10, 0.0005, 0.0005)           # 4×8: 每个源像元含 2×2 个目标像元, 范围不变
    crs = rasterio.crs.CRS.from_epsg(4326)
    out = fetch_pop.resample_population(pop, src_tf, crs, dst_tf, crs, (4, 8))
    assert abs(float(out.sum()) - 400.0) < 2.0, out.sum()
    np.testing.assert_allclose(out[:, 0], 25.0, rtol=1e-3)         # 双线性只在 100→0 的分界处过渡, 两端应精确
    assert np.all(out[:, 7] == 0)


# ---------------- [P1] XYZ 瓦片双线性采样的外缘半像元带 ----------------
def test_bilinear_sample_matches_analytic_ramp_inside():
    src = np.arange(16, dtype="float32").reshape(4, 4)
    src = (src // 4) * 10 + (src % 4)                            # 10*row + col(线性面, 双线性应精确还原)
    row = np.array([[0.3], [2.75]])
    col = np.array([[0.6, 1.0]])
    np.testing.assert_allclose(tile_flood.bilinear_sample(src, row, col),
                               [[3.6, 4.0], [28.1, 28.5]], atol=1e-5)


def test_bilinear_sample_clamps_in_outer_half_pixel_band():
    """基点钳位到栅格内后, 权重必须按钳位后的基点重算; 否则外缘半像元带会取到相邻一行
    (顶边 row∈[-0.5,0) 时结果在 src[0] 与 src[1] 之间跳变), 边界处出现一条假的深/浅水带。"""
    src = np.array([[1, 2], [3, 4]], "float32")
    rows = np.array([-0.75, -0.5, -0.25, 0.0, 0.25, 0.75, 1.0, 1.25, 1.5, 1.75])
    cols = np.zeros_like(rows)
    np.testing.assert_allclose(tile_flood.bilinear_sample(src, rows, cols),
                               [0, 1, 1, 1, 1.5, 2.5, 3, 3, 0, 0])


def test_bilinear_sample_clamps_columns_too():
    src = np.array([[1, 2], [3, 4]], "float32")
    cols = np.array([-0.25, 0.25, 1.25])
    rows = np.zeros_like(cols)
    np.testing.assert_allclose(tile_flood.bilinear_sample(src, rows, cols), [1, 1.25, 2])


# ---------------- [P2] 事件注册表: 损坏时不得被静默清空 ----------------
def test_register_event_updates_in_place_and_keeps_others(tmp_path, monkeypatch):
    monkeypatch.setattr(realevent_beijiang, "OUTBASE", str(tmp_path))
    realevent_beijiang.register_event("yingde", "英德", str(tmp_path / "yingde"))
    realevent_beijiang.register_event("meizhou", "梅州", str(tmp_path / "meizhou"))
    realevent_beijiang.register_event("meizhou", "梅州(更新)", str(tmp_path / "meizhou"))
    registry = json.loads((tmp_path / "events.json").read_text(encoding="utf-8"))
    assert registry["default"] == "yingde"
    assert [(e["id"], e["name"], e["dir"]) for e in registry["events"]] == [
        ("yingde", "英德", "yingde"), ("meizhou", "梅州(更新)", "meizhou")]


def test_register_event_refuses_to_clobber_corrupt_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(realevent_beijiang, "OUTBASE", str(tmp_path))
    (tmp_path / "events.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError):
        realevent_beijiang.register_event("meizhou", "梅州", str(tmp_path / "meizhou"))
    assert (tmp_path / "events.json").read_text(encoding="utf-8") == "{not-json"


# ---------------- [P1] 设施抓取: 部分失败不得用残缺结果覆盖完整文件 ----------------
class _Response:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def _install_facilities_api(monkeypatch, failing):
    """天地图搜索桩: 除 failing 中的关键词外各返回 1 条 bbox 内 POI。"""
    def fake_urlopen(request, timeout):
        post = json.loads(urllib.parse.unquote(
            request.full_url.split("postStr=")[1].split("&type=")[0]))
        if post["keyWord"] in failing:
            raise OSError("connection reset")
        return _Response({"pois": [{"name": post["keyWord"] + "POI", "address": "",
                                    "lonlat": "113.320000,23.110000"}]})
    monkeypatch.setattr(fetch_facilities, "_tdt_key", lambda: "0" * 32)   # 不读取真实的本地凭据文件
    monkeypatch.setattr(fetch_facilities.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(fetch_facilities.time, "sleep", lambda seconds: None)


def test_facilities_partial_failure_keeps_existing_file(tmp_path, monkeypatch):
    target = tmp_path / "critical_facilities.json"
    target.write_text('{"features": ["旧的完整数据"]}', encoding="utf-8")
    monkeypatch.setattr(fetch_facilities, "OUT", str(target))
    _install_facilities_api(monkeypatch, failing={"学校", "变电站"})
    assert fetch_facilities.main() != 0                           # 旧实现: 覆盖为只剩 5 类的文件, 退出码 0
    assert target.read_text(encoding="utf-8") == '{"features": ["旧的完整数据"]}'


def test_facilities_total_failure_is_an_error_not_no_result(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_facilities, "OUT", str(tmp_path / "critical_facilities.json"))
    _install_facilities_api(monkeypatch, failing=set(fetch_facilities.KEYWORDS))
    assert fetch_facilities.main() != 0
    assert not (tmp_path / "critical_facilities.json").exists()


def test_facilities_full_success_writes_file(tmp_path, monkeypatch):
    target = tmp_path / "critical_facilities.json"
    monkeypatch.setattr(fetch_facilities, "OUT", str(target))
    _install_facilities_api(monkeypatch, failing=set())
    assert fetch_facilities.main() == 0
    features = json.loads(target.read_text(encoding="utf-8"))["features"]
    assert sorted({f["kind"] for f in features}) == sorted(fetch_facilities.KEYWORDS)


# ---------------- [P2] 卫星窗口读取: 无交集检查必须可达 ----------------
def _fake_rasterio_open(monkeypatch, **source):
    src = Mock()
    src.crs, src.transform, src.nodata = rasterio.crs.CRS.from_epsg(4326), from_origin(0, 4, 1, 1), None
    src.width, src.height = 4, 4
    for key, value in source.items():
        setattr(src, key, value)
    opened = Mock()
    opened.__enter__, opened.__exit__ = Mock(return_value=src), Mock(return_value=False)
    monkeypatch.setattr(sat_data.rasterio, "open", Mock(return_value=opened))
    return src


def test_read_window_rejects_bbox_outside_raster(monkeypatch):
    """from_bounds 给出的宽高与是否相交无关、取整后至少为 1: 旧检查不可达,
    bbox 完全落在栅格外时会读出全 NaN 并被当作有效数据缓存。"""
    src = _fake_rasterio_open(monkeypatch)
    with pytest.raises(ValueError, match="无交集"):
        sat_data.read_window("https://example.invalid/cog", [10, 10, 12, 12], 4326, 2, 2)
    src.read.assert_not_called()


# ---------------- [P2] 水位反演: 边界上的缺测/无效高程不得进入统计 ----------------
def test_invert_ignores_invalid_dem_on_mask_boundary():
    dem = np.full((6, 6), 10.0, "float32")
    mask = np.zeros((6, 6), bool)
    mask[1:5, 1:5] = True
    dem[1, 1] = np.nan                                             # 覆盖范围外的 NaN(边界像元)
    dem[1, 3] = -9999.0                                            # nodata(边界像元)
    dem[3, 3] = -9999.0                                            # nodata(掩膜内部)
    level, depth = water_level_inversion.invert(mask, dem)
    assert level == 10.0                                           # 旧实现: W = NaN
    assert np.isnan(depth[1, 1]) and np.isnan(depth[1, 3]) and np.isnan(depth[3, 3]), "高程未知 → 水深未知"
    assert float(depth[np.isfinite(depth)].max()) == 0.0 and np.all(depth[~mask] == 0.0)


def test_invert_rejects_boundary_without_valid_elevation():
    dem = np.full((6, 6), np.nan, "float32")
    mask = np.zeros((6, 6), bool)
    mask[1:5, 1:5] = True
    with pytest.raises(ValueError):
        water_level_inversion.invert(mask, dem)


# ---------------- [P1] 训练脚本: 退化参数与日志除数 ----------------
@pytest.mark.parametrize("overrides", [{"epochs": 0}, {"epochs": -1}, {"batch": 0}, {"subset": 0}])
def test_train_unet_rejects_degenerate_arguments(overrides):
    """--epochs 0: 循环不执行, best_state 为 None 却照样覆盖权重文件。"""
    args = SimpleNamespace(**{**{"epochs": 4, "batch": 12, "subset": 100}, **overrides})
    with pytest.raises(SystemExit):
        train_unet.validate_args(args)


def test_train_unet_accepts_normal_arguments():
    train_unet.validate_args(SimpleNamespace(epochs=4, batch=12, subset=100))


@pytest.mark.parametrize("n,batch,steps", [(2000, 12, 167), (10, 12, 1), (24, 12, 2)])
def test_train_unet_counts_every_batch_in_epoch(n, batch, steps):
    assert train_unet.steps_per_epoch(n, batch) == steps            # 旧日志除数 n // batch: 少算一批, 样本少时为 0


@pytest.mark.parametrize("n,batch,total,shown", [(2000, 12, 167.0, "1.0000"), (10, 12, 3.0, "3.0000"),
                                                 (13, 12, 4.0, "2.0000")])
def test_train_unet_epoch_summary_averages_over_actual_batches(n, batch, total, shown):
    line = train_unet.epoch_summary(1, 4, total, n, batch, 0.5, 0.9, 12.0)
    assert line == "epoch 1/4  train_loss=%s  val_loss=0.5000  val_IoU=0.9000  (12s)" % shown


# ---------------- [P2] proj_fix 必须先于 rasterio 导入 ----------------
def test_proj_fix_is_imported_before_rasterio_in_every_first_party_module():
    """proj_fix 通过环境变量修复 PROJ 数据路径, 只在先于 rasterio 导入时有效;
    顺序反了的脚本在 PROJ_LIB 冲突的机器上 CRS.from_epsg 会直接报错。"""
    offenders = []
    files = [ROOT / "app.py"] + sorted((ROOT / "backend").rglob("*.py"))
    for folder in (ROOT / "pipeline", ROOT / "tools"):
        files += sorted(folder.glob("*.py"))
    for path in files:
        rasterio_at = proj_at = None
        for index, node in enumerate(ast.parse(path.read_text(encoding="utf-8")).body):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module] + [alias.name for alias in node.names]
            else:
                names = []
            if rasterio_at is None and any(name.split(".")[0] == "rasterio" for name in names):
                rasterio_at = index
            if proj_at is None and any(n.split(".")[-1] == "proj_fix" for n in names):
                proj_at = index
        if rasterio_at is not None and not (proj_at is not None and proj_at < rasterio_at):
            offenders.append(path.relative_to(ROOT).as_posix())
    assert offenders == [], offenders


# ---------------- [P2] COG 转换: 临时文件与退出码 ----------------
def _write_tiff(path, size=256):
    with rasterio.open(path, "w", driver="GTiff", height=size, width=size, count=1, dtype="float32",
                       transform=from_origin(113.30, 23.13, 0.0001, 0.0001), crs="EPSG:4326") as dst:
        dst.write(np.zeros((size, size), "float32"), 1)
    return path


def test_cogify_removes_temp_file_when_conversion_fails(tmp_path, monkeypatch):
    src = _write_tiff(tmp_path / "flood_depth_2y.tif")
    target = tmp_path / "flood_depth_2y_cog.tif"
    monkeypatch.setattr(make_cogs.rasterio.shutil, "copy", Mock(side_effect=RuntimeError("driver failure")))
    with pytest.raises(RuntimeError):
        make_cogs.cogify(str(src), str(target))
    assert list(tmp_path.glob("*.tmp*")) == [] and not target.exists()


def test_cogify_builds_tiled_raster_with_overviews(tmp_path):
    src = _write_tiff(tmp_path / "flood_depth_2y.tif")
    target = tmp_path / "cog" / "flood_depth_2y_cog.tif"
    target.parent.mkdir()
    info = make_cogs.cogify(str(src), str(target))
    with rasterio.open(target) as dataset:
        assert dataset.count == 1 and dataset.width == 256 and list(dataset.overviews(1))
    assert info["driver"] == rasterio.open(target).driver and info["overviews"] and info["tiled"]
    assert list(target.parent.glob("*.tmp*")) == []


def test_make_cogs_reports_the_true_output_layout(tmp_path, monkeypatch, capsys):
    """能否得到真正的 COG 布局取决于 rasterio/GDAL 版本(实测 rasterio 1.5.1 写出的是普通 GTiff):
    工具必须读回产物如实报告, 不能把"分块+金字塔的 GTiff"说成 COG。"""
    src_dir = tmp_path / "flood_out"
    src_dir.mkdir()
    _write_tiff(src_dir / "flood_depth_2y.tif")
    monkeypatch.setattr(make_cogs, "SRC_DIR", str(src_dir))
    monkeypatch.setattr(make_cogs, "DST_DIR", str(tmp_path / "cog"))
    assert make_cogs.main() == 0
    product = make_cogs.describe_raster(str(tmp_path / "cog" / "flood_depth_2y_cog.tif"))
    real_cog = product["driver"] == "COG" or bool(product["layout"])
    out = capsys.readouterr().out
    assert ("布局=COG" in out) == real_cog
    assert ("非 COG" in out) != real_cog


def test_make_cogs_reports_when_nothing_was_converted(tmp_path, monkeypatch):
    (tmp_path / "flood_out").mkdir()
    monkeypatch.setattr(make_cogs, "SRC_DIR", str(tmp_path / "flood_out"))
    monkeypatch.setattr(make_cogs, "DST_DIR", str(tmp_path / "cog"))
    assert make_cogs.main() != 0


# ---------------- [P2] 下载工具: 失败不得留下会被永久跳过的残缺文件 ----------------
def test_download_does_not_leave_partial_file_and_can_retry(tmp_path, monkeypatch):
    web = tmp_path / "web"
    monkeypatch.setattr(download_web_libs, "WEB", str(web))
    dest = web / "echarts.min.js"
    monkeypatch.setattr(download_web_libs.requests, "get", Mock(return_value=SimpleNamespace(
        content=b"alert(1)", raise_for_status=lambda: None)))
    real_open = builtins.open

    def open_then_fail_on_write(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if "w" not in mode:
            return handle

        class Broken:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                handle.close()
                return False

            def write(self, data):
                raise OSError("disk full")
        return Broken()

    monkeypatch.setattr(builtins, "open", open_then_fail_on_write)
    with pytest.raises(OSError):
        download_web_libs.download("https://example.invalid/x.js", str(dest))
    monkeypatch.setattr(builtins, "open", real_open)
    assert not dest.exists(), "残缺文件会被下一次运行的 skip 分支永久跳过"
    download_web_libs.download("https://example.invalid/x.js", str(dest))
    assert dest.read_bytes() == b"alert(1)" and list(dest.parent.glob("*.part")) == []


# ---------------- [P2] GeoScene 导出: 失败必须有非零退出码 ----------------
def _geojson():
    return json.dumps({"type": "FeatureCollection", "features": [{
        "type": "Feature", "geometry": {"type": "Polygon",
                                        "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
        "properties": {}}]})


def test_export_geoscene_reports_failed_shapefile_conversion(tmp_path, monkeypatch):
    (tmp_path / "flood_out").mkdir()
    for period in export_geoscene.RETURN_PERIODS:
        (tmp_path / "flood_out" / ("flood_extent_%dy.geojson" % period)).write_text(_geojson(), encoding="utf-8")
    monkeypatch.setattr(export_geoscene, "SRC", str(tmp_path / "flood_out"))
    monkeypatch.setattr(export_geoscene, "OUT", str(tmp_path / "geoscene_out"))
    monkeypatch.setattr(export_geoscene.subprocess, "run", Mock(return_value=SimpleNamespace(
        returncode=1, stderr="boom", stdout="")))
    assert export_geoscene.main() != 0                                # 旧实现: 打印"要素失败"后退出码 0


def test_export_geoscene_succeeds_when_ogr2ogr_writes_shapefile(tmp_path, monkeypatch):
    (tmp_path / "flood_out").mkdir()
    for period in export_geoscene.RETURN_PERIODS:
        (tmp_path / "flood_out" / ("flood_extent_%dy.geojson" % period)).write_text(_geojson(), encoding="utf-8")

    def fake_run(argv, **kwargs):
        assert argv[-2].endswith("extent.shp") and kwargs["encoding"] == "utf-8"
        Path(argv[-2]).write_bytes(b"shp")
        return SimpleNamespace(returncode=0, stderr="", stdout="")
    monkeypatch.setattr(export_geoscene, "SRC", str(tmp_path / "flood_out"))
    monkeypatch.setattr(export_geoscene, "OUT", str(tmp_path / "geoscene_out"))
    monkeypatch.setattr(export_geoscene.subprocess, "run", fake_run)
    assert export_geoscene.main() == 0
    merged = json.loads((tmp_path / "geoscene_out" / "extent_merged.geojson").read_text(encoding="utf-8"))
    assert sorted({f["properties"]["return_yr"] for f in merged["features"]}) == export_geoscene.RETURN_PERIODS
