# -*- coding: utf-8 -*-
"""离线数据管线四个脚本的纯逻辑测试(2026-12-25 审计 Phase 3 · Task 3A)。

审计编号与覆盖范围: 该轮审计的全量离线覆盖率基线(--cov=pipeline)里下面四个脚本都是 0% ——
prep_design_storm 0%(44 条语句)、prep_return_period 0%(69)、bathtub_flood 0%(95)、export_web 0%(72)。
此前只有"必跑脚本能否跑通"的冒烟测试碰到过 prep_design_storm
(tests/test_audit_regressions.py::test_prep_design_storm_runs, 本文件不重复它), 纯逻辑没有任何守护。

只验证真实行为: 全部用合成数据(numpy 数组 + tmp_path 下的临时 GeoTIFF/GeoJSON/JSON), 不联网,
不读取仓库里的数据文件(precip_tif/、dem/、flood_out/、gz_tower_buildings.geojson 一概不用)。
  - prep_design_storm : P-III 设计暴雨锚点(100 年 ≈ 300mm、与全仓后备表一致)、单调性、参数缩放、正态分位数;
  - prep_return_period: Gumbel 矩法纯函数(教科书公式、单调性、常数序列/缺测像元边界)、GeoTIFF 定位读写、整脚本端到端;
  - bathtub_flood     : remove_buildings(建筑格网插值回地面)与整脚本端到端(三类产物格式);
  - export_web        : exterior_ring(Polygon/MultiPolygon/其他类型)、整脚本端到端(四类前端产物)、
                        DTM 读不到时的降级, 以及"打开过的句柄必须关闭"守卫(上下文管理器重构的目的)。
导入顺序沿用仓库约定: 先导入 PROJ 冲突修复, 再 import rasterio。"""
import builtins
import contextlib
import datetime
import json
import math
import os
import sys
import warnings

import numpy as np
import pytest
import tifffile
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401,E402  PROJ 冲突修复(须在 import rasterio 之前)
import rasterio  # noqa: E402
from rasterio import Affine  # noqa: E402

from backend.floodviz.core.config import (  # noqa: E402
    DEPTH_CAP, DEPTH_THRESH, RETURNS, RETURNS_FALLBACK, RUNOFF_COEF, STUDY_BOUNDS, STUDY_WS, cell_area_m2)
from backend.floodviz.core import clock as app_clock  # noqa: E402
from pipeline import bathtub_flood, export_web, prep_design_storm, prep_return_period  # noqa: E402
from pipeline import realevent_beijiang, train_unet  # noqa: E402
from tools import fetch_facilities, unet_metrics, uncertainty_bands  # noqa: E402


# ---------------- 合成数据工具 ----------------
def _square(tf, r0, c0, r1, c1):
    """格网中行 r0..r1-1、列 c0..c1-1 这块像元的外框环(从左上角起、闭合), 经纬度坐标。"""
    left, top = tf @ (c0, r0)
    right, bottom = tf @ (c1, r1)
    return [[left, top], [right, top], [right, bottom], [left, bottom], [left, top]]


def _rounded(ring):
    """与 export_web 输出建筑轮廓时同样的 6 位小数取整。"""
    return [[round(x, 6), round(y, 6)] for x, y in ring]


def _write_tif(path, arr, tf, nodata=-9999.0):
    """写单波段 float32 GeoTIFF(WGS84, nodata=-9999, 与 bathtub_flood 的产物同口径)。"""
    with rasterio.open(path, "w", driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
                       dtype="float32", crs="EPSG:4326", transform=tf, nodata=nodata) as dst:
        dst.write(np.asarray(arr, "float32"), 1)


def _write_geojson(path, features):
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False),
                    encoding="utf-8")


@contextlib.contextmanager
def _quiet_numpy():
    """numpy 对全 NaN 切片(nanmean/nanmax)与空窗口的例行 RuntimeWarning: 只是在说"这里本来就是缺测"。
    只在本块内屏蔽, 退出即恢复, 不影响其他用例的告警。"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        yield


def _gumbel_textbook(series, period):
    """Gumbel 矩法的教科书公式(纯标量 float64, 独立于被测实现):
    β = s·√6/π, μ = m − γ·β, x_T = μ + β·y_T, 约化变量 y_T = −ln(−ln(1 − 1/T))。"""
    mean = sum(series) / len(series)
    std = math.sqrt(sum((v - mean) ** 2 for v in series) / len(series))
    beta = std * math.sqrt(6.0) / math.pi
    mu = mean - prep_return_period.GAMMA * beta
    return mu + beta * (-math.log(-math.log(1.0 - 1.0 / period)))


# ---------------- prep_design_storm: P-III 24h 设计暴雨 ----------------
def test_design_rainfall_matches_anchor_and_fallback_table():
    """默认参数必须复现广州 P-III 24h 设计暴雨: 100 年一遇 ≈ 300mm(脚本头注释的校验锚点), 且五档逐一等于
    config.RETURNS_FALLBACK —— 该后备表是情景表缺项时在线模拟的回退输入, 与权威脚本分叉后
    离线情景与在线模拟会用上两套设计雨量。"""
    rains = prep_design_storm.design_rainfall()
    assert list(rains) == RETURNS                                     # 档位与顺序都来自全仓唯一权威列表
    assert rains == RETURNS_FALLBACK, rains
    assert rains[100] == 300.6 and abs(rains[100] - 300.0) <= 2.0     # 白云区蚌湖桥 300.3mm / 中大站 299mm
    assert all(isinstance(v, float) and round(v, 1) == v for v in rains.values())


def test_design_rainfall_increases_with_return_period():
    """重现期越长设计雨量越大(100 年约为 2 年的 2.5 倍), 五档严格递增、互不相同。"""
    rains = prep_design_storm.design_rainfall()
    values = [rains[T] for T in RETURNS]
    assert values == sorted(values) and len(set(values)) == len(values)
    assert 2.3 < rains[100] / rains[2] < 2.7


def test_design_rainfall_filters_periods_and_empty_means_all():
    """periods 只做筛选: 数值与全量一致, 顺序仍按脚本自己的 RETURN_P; 空(假值)回落到全部档位。"""
    rains = prep_design_storm.design_rainfall()
    assert prep_design_storm.design_rainfall(periods=[100, 5]) == {5: rains[5], 100: rains[100]}
    assert list(prep_design_storm.design_rainfall(periods=(100, 5))) == [5, 100]
    assert prep_design_storm.design_rainfall(periods=[]) == rains
    assert prep_design_storm.design_rainfall(periods=[3]) == {}       # 不在查算表里的重现期没有结果


def test_design_rainfall_scales_with_mean_variability_and_skew():
    """Hp = H24·(1 + Cv·Φp): 均值翻倍则各档(四舍五入前)翻倍; Cv=0 时各档都等于均值;
    偏态系数越大, 长重现期越重、短重现期越轻(正偏分布的中位数低于均值)。"""
    base = prep_design_storm.design_rainfall()
    doubled = prep_design_storm.design_rainfall(h24=2 * prep_design_storm.H24)
    assert all(abs(doubled[T] - 2 * base[T]) <= 0.1 + 1e-9 for T in RETURNS)   # 两次 0.1mm 取整最多差 0.1
    assert set(prep_design_storm.design_rainfall(cv=0.0).values()) == {round(prep_design_storm.H24, 1)}
    heavy = prep_design_storm.design_rainfall(cs=2.8)
    assert heavy[100] > base[100] and heavy[2] < base[2]


@pytest.mark.parametrize("q,expected", [(0.5, 0.0), (0.975, 1.959964), (0.99, 2.326348), (0.999, 3.090232)])
def test_norm_ppf_matches_standard_normal_tables(q, expected):
    """二分法的标准正态分位数要对得上查表值(95% 双侧 1.96、99% 2.326), 且与 norm_cdf 互为反函数、关于 0 对称。"""
    assert prep_design_storm.norm_ppf(q) == pytest.approx(expected, abs=1e-6)
    assert prep_design_storm.norm_cdf(prep_design_storm.norm_ppf(q)) == pytest.approx(q, abs=1e-12)
    assert prep_design_storm.norm_ppf(1.0 - q) == pytest.approx(-prep_design_storm.norm_ppf(q), abs=1e-12)


@pytest.mark.parametrize("exceed,zn_table,expected", [(0.01, 2.326348, 3.281579), (0.1, 1.281552, 1.325498),
                                                      (0.5, 0.0, -0.220860)])
def test_p3_phi_matches_wilson_hilferty_formula(exceed, zn_table, expected):
    """皮尔逊 III 型离均系数(Wilson-Hilferty 近似): Φp = (2/Cs)·[(1 + Cs·Φn/6 − Cs²/36)³ − 1],
    Φn 取"非超概率 1−P"的标准正态分位(对得上查表值); 结果等于公式的 float64 复算。
    超概率 50% 时 Φ 略为负(Cs>0 的 P-III 中位数低于均值), 所以 2 年一遇设计雨量低于均值 H24。"""
    cs = prep_design_storm.CS
    zn = prep_design_storm.norm_ppf(1.0 - exceed)
    assert zn == pytest.approx(zn_table, abs=1e-6)
    inner = 1.0 + cs * zn / 6.0 - cs * cs / 36.0
    assert prep_design_storm.p3_phi(cs, exceed) == pytest.approx((2.0 / cs) * (inner ** 3 - 1.0), rel=1e-12)
    assert prep_design_storm.p3_phi(cs, exceed) == pytest.approx(expected, abs=1e-6)


def test_p3_phi_increases_as_exceedance_probability_drops():
    """超概率越小(重现期越长)离均系数越大: 这正是 design_rainfall 单调性的来源。"""
    phis = [prep_design_storm.p3_phi(prep_design_storm.CS, p) for p in (0.5, 0.2, 0.1, 0.02, 0.01)]
    assert phis == sorted(phis) and phis[-1] > 0 > phis[0]


# ---------------- prep_return_period: Gumbel 矩法重现期 ----------------
def test_gumbel_return_levels_match_mom_formula():
    """逐像元 Gumbel 矩法: 合成(5 年 × 3 × 4)样本的每一档都等于教科书公式 μ + β·y_T
    (float64 独立复算, 容差取 float32 精度); 像元 (0,0) 再用标量公式单独核一次。"""
    X = 100.0 + 20.0 * np.random.default_rng(0).random((5, 3, 4))
    out = prep_return_period.gumbel_return_levels(X)
    assert out.shape == (5, 3, 4) and out.dtype == np.float32 and np.isfinite(out).all()
    for i, T in enumerate(prep_return_period.RETURNS):
        expected = np.vectorize(lambda *s: _gumbel_textbook(s, T), otypes=[float])(*X)
        np.testing.assert_allclose(out[i], expected, rtol=1e-6)
    assert out[4, 0, 0] == pytest.approx(_gumbel_textbook(X[:, 0, 0], 100), rel=1e-6)


def test_gumbel_return_levels_increase_with_period_and_follow_band_order():
    """约化变量 y_T 随重现期单调增大: 每个像元 2<5<10<50<100 年雨量严格递增; 波段顺序跟随 returns 参数而非写死。"""
    X = 100.0 + 20.0 * np.random.default_rng(1).random((5, 6, 6))
    out = prep_return_period.gumbel_return_levels(X)
    assert (np.diff(out, axis=0) > 0).all()
    swapped = prep_return_period.gumbel_return_levels(X, returns=[100, 2])
    np.testing.assert_array_equal(swapped[0], out[4])
    np.testing.assert_array_equal(swapped[1], out[0])


def test_gumbel_fit_clamps_scale_of_constant_series():
    """常数序列(如常年无雨像元)标准差为 0: 尺度参数钳到 1e-6 防退化, 位置参数仍等于均值,
    各重现期雨量 ≈ 均值(偏差 ≤ 1e-5mm), 不会得到 0、NaN 或 inf。"""
    X = np.tile(np.array([[32.0], [0.0]]), (5, 1, 3))               # (5, 2, 3): 第一行恒 32mm, 第二行恒 0
    mu, beta = prep_return_period.gumbel_fit(X)
    np.testing.assert_array_equal(mu, X[0])
    np.testing.assert_array_equal(beta, np.full((2, 3), 1e-6))
    out = prep_return_period.gumbel_return_levels(X)
    np.testing.assert_allclose(out, np.broadcast_to(X[0], out.shape), atol=1e-5, rtol=0)


def test_gumbel_missing_year_marks_pixel_nan_without_raising():
    """仅 5 年样本, 任一年缺测的像元就不参与外推: 输出各档为 NaN, 而不是拿剩下的 4 年硬算;
    整列缺测(海洋)同样给 NaN, 只触发 numpy 的 RuntimeWarning、不抛异常, 其 NaN 也不会被钳成 1e-6。"""
    X = 100.0 + 20.0 * np.random.default_rng(2).random((5, 3, 4))
    X[2, 1, 1] = np.nan                                             # 2023 缺测
    X[:, 0, 3] = np.nan                                             # 常年缺测
    with _quiet_numpy():
        out = prep_return_period.gumbel_return_levels(X)
        mu, beta = prep_return_period.gumbel_fit(X)
    assert np.isnan(out[:, 1, 1]).all() and np.isnan(out[:, 0, 3]).all()
    valid = np.ones((3, 4), bool)
    valid[1, 1] = valid[0, 3] = False
    assert np.isfinite(out[:, valid]).all()
    assert np.isnan(mu[0, 3]) and np.isnan(beta[0, 3])
    assert np.isfinite(mu[1, 1]) and beta[1, 1] > 1e-6               # 参数按剩余年份可算, 只是结果被屏蔽


PRECIP_GEO = (109.0067, 1.0 / 120.0, 0.0, 26.0, 0.0, -1.0 / 120.0)   # geo=(x0,dx,0,y0,0,dy): 真实数据的 x0 并非名义 109.0


def _write_precip_year(path, bands):
    """写一年的合成逐月降雨 GeoTIFF(与真实数据同结构: 12 波段 int16, 单位 0.1mm, nodata=-32768),
    带上 geo_from_first_tif() 依赖的三个定位标签(ModelPixelScale / ModelTiepoint / WGS84 GeoKey)。"""
    x0, dx, _, y0, _, dy = PRECIP_GEO
    extratags = [
        (33550, "d", 3, (dx, abs(dy), 0.0)),
        (33922, "d", 6, (0, 0, 0, x0, y0, 0)),
        (34735, "H", 16, (1, 1, 0, 3, 1024, 0, 1, 2, 1025, 0, 1, 1, 2048, 0, 1, 4326)),
    ]
    with tifffile.TiffWriter(str(path)) as tw:
        tw.write(bands, photometric="minisblack", planarconfig="separate", extratags=extratags)


def _synthetic_precip():
    """5 年 × (12, 4, 5) 的合成逐月降雨(int16, 0.1mm), 以及由它推得的"年最大月雨量"真值(mm)。
    普通像元 (r, c): 第 i 年的最大月雨量 = 20 + 5r + 7c + 10i mm, 放在第 i 波段, 其余月份为 0。
    边界像元: (1,1) 逐年不变(常数序列); (2,2) 常年为 0(无雨); (0,1) 缺 2023 一整年; 最右列常年缺测(海洋)。"""
    rows, cols, nyears = 4, 5, len(prep_return_period.YEARS)
    base = 20.0 + 5.0 * np.arange(rows)[:, None] + 7.0 * np.arange(cols)[None, :]
    truth = np.broadcast_to(base, (nyears, rows, cols)) + 10.0 * np.arange(nyears)[:, None, None]
    truth[:, 1, 1] = base[1, 1]
    truth[:, 2, 2] = 0.0
    truth[2, 0, 1] = np.nan
    truth[:, :, cols - 1] = np.nan
    years = {}
    for i, yr in enumerate(prep_return_period.YEARS):
        bands = np.zeros((12, rows, cols), "int16")
        for r in range(rows):
            for c in range(cols):
                if np.isnan(truth[i, r, c]):
                    bands[:, r, c] = prep_return_period.NODATA
                else:
                    bands[i, r, c] = int(round(truth[i, r, c] * 10))
        years[yr] = bands
    return years, truth


def test_write_geotiff_round_trips_georeference_and_nan(tmp_path, monkeypatch):
    """write_geotiff 把 geo 写成 ModelPixelScale / ModelTiepoint / WGS84 三个标签并原样保留 NaN;
    geo_from_first_tif() 必须从同一文件逐值读回同一个 geo(真实数据 x0=109.0067 而非名义 109.0,
    旧版硬编码曾让整幅结果偏移约 740m×240m)。"""
    bands = np.stack([np.full((3, 4), v, "float32") for v in (1.5, 2.5)])
    bands[1, 0, 0] = np.nan
    path = tmp_path / "precip_tif" / "precip_2021.tif"
    path.parent.mkdir()
    prep_return_period.write_geotiff(str(path), bands, PRECIP_GEO)
    back = tifffile.imread(str(path))
    assert back.shape == (2, 3, 4) and back.dtype == np.float32
    np.testing.assert_array_equal(back, bands)
    with rasterio.open(path) as src:
        assert src.crs.to_epsg() == 4326
        assert src.transform.almost_equals(Affine(PRECIP_GEO[1], 0, PRECIP_GEO[0], 0, PRECIP_GEO[5], PRECIP_GEO[3]))
    monkeypatch.setattr(prep_return_period, "ROOT", str(tmp_path))
    assert prep_return_period.geo_from_first_tif() == PRECIP_GEO


def test_prep_return_period_main_writes_five_band_tif(tmp_path, monkeypatch, capsys):
    """整脚本端到端(合成 5 年逐月栅格): 读入 → 年最大月雨量(0.1mm 换算成 mm) → Gumbel → 写 5 波段 GeoTIFF。
    守护: 波段顺序 2/5/10/50/100、float32、定位信息原样继承自首个输入、任一年缺测的像元为 NaN,
    其余像元逐值等于教科书公式(像元 (0,0) 的样本 20/30/40/50/60mm 另行标量手算)。"""
    monkeypatch.setattr(prep_return_period, "ROOT", str(tmp_path))
    (tmp_path / "precip_tif").mkdir()
    years, truth = _synthetic_precip()
    for yr, bands in years.items():
        _write_precip_year(tmp_path / "precip_tif" / ("precip_%d.tif" % yr), bands)
    with _quiet_numpy():
        prep_return_period.main()
    out_path = tmp_path / "precip_tif" / "return_period.tif"
    assert "wrote %s bands=5 5x4" % out_path in capsys.readouterr().out
    with rasterio.open(out_path) as src:
        assert (src.count, src.height, src.width) == (5, 4, 5) and src.dtypes == ("float32",) * 5
        assert src.crs.to_epsg() == 4326
        assert src.transform.almost_equals(Affine(PRECIP_GEO[1], 0, PRECIP_GEO[0], 0, PRECIP_GEO[5], PRECIP_GEO[3]))
        out = src.read()
    valid = np.isfinite(truth).all(axis=0)
    with _quiet_numpy():
        mean, std = np.nanmean(truth, axis=0), np.nanstd(truth, axis=0)
    beta = std * np.sqrt(6.0) / np.pi
    mu = mean - prep_return_period.GAMMA * beta
    beta = np.where(beta < 1e-6, 1e-6, beta)                    # 与脚本同序: μ 用未钳位的 β, 之后才把 β 钳离 0
    assert not valid[:, 4].any() and not valid[0, 1] and valid[1, 1] and valid[2, 2]
    for i, T in enumerate(prep_return_period.RETURNS):
        expected = np.where(valid, mu - beta * np.log(-np.log(1.0 - 1.0 / T)), np.nan)
        np.testing.assert_allclose(out[i], expected, rtol=1e-6, equal_nan=True)
    assert out[4, 0, 0] == pytest.approx(_gumbel_textbook([20.0, 30.0, 40.0, 50.0, 60.0], 100), rel=1e-6)
    np.testing.assert_allclose(out[:, 1, 1], 32.0, atol=1e-5, rtol=0)         # 常数序列: 尺度钳位后 ≈ 均值
    assert (np.abs(out[:, 2, 2]) < 1e-5).all()                                # 无雨像元: ≈ 0, 不是 NaN/inf
    assert np.isnan(out[:, 0, 1]).all() and np.isnan(out[:, :, 4]).all()


# ---------------- bathtub_flood: 浴缸法与建筑剔除 ----------------
DEM_GRID = Affine(0.0003, 0, 113.30, 0, -0.0003, 23.13)                # 30m 级格网(约 0.0003°)


def _building(name, ring, height=30):
    return {"type": "Feature", "properties": {"name": name, "height": height},
            "geometry": {"type": "Polygon", "coordinates": [ring]}}


def test_remove_buildings_fills_building_cells_back_to_flat_ground(monkeypatch, tmp_path, capsys):
    """DSM 里的建筑(平地 10m 上 40m 的 2×3 高块): 建筑格网被 3×3 邻域均值填回 10m(一轮即收敛),
    其余格网逐值不变, 调用方的数组不被就地修改, 返回 float32。"""
    z = np.full((8, 10), 10.0, "float32")
    z[3:5, 3:6] = 40.0
    original = z.copy()
    _write_geojson(tmp_path / "buildings.geojson", [_building("甲", _square(DEM_GRID, 3, 3, 5, 6))])
    monkeypatch.setattr(bathtub_flood, "BLD_PATH", str(tmp_path / "buildings.geojson"))
    out = bathtub_flood.remove_buildings(z, DEM_GRID)
    assert out.dtype == np.float32 and out.shape == z.shape
    np.testing.assert_array_equal(out, np.full(z.shape, 10.0, "float32"))
    np.testing.assert_array_equal(z, original)
    out_text = capsys.readouterr().out
    assert "building cells removed: 6" in out_text and "inpaint iters=1" in out_text


def test_remove_buildings_fills_wide_block_from_surrounding_slope(monkeypatch, tmp_path, capsys):
    """4×4 的大块建筑内部没有直接邻接的地面, 要靠多轮扩散填充: 填充值必须落在周边地面高程范围内
    (既不残留 40m, 也不外推出邻域极值之外), 并保持地面向东抬升的趋势(不填成倒坡)。"""
    z = np.tile(10.0 + 1.0 * np.arange(12), (12, 1)).astype("float32")
    z[4:8, 4:8] = 40.0
    roof = np.zeros(z.shape, bool)
    roof[4:8, 4:8] = True
    _write_geojson(tmp_path / "buildings.geojson", [_building("乙", _square(DEM_GRID, 4, 4, 8, 8))])
    monkeypatch.setattr(bathtub_flood, "BLD_PATH", str(tmp_path / "buildings.geojson"))
    with _quiet_numpy():
        out = bathtub_flood.remove_buildings(z, DEM_GRID)
    ground = z[~roof]
    assert (out[roof] > ground.min()).all() and (out[roof] < ground.max()).all()
    np.testing.assert_array_equal(out[~roof], z[~roof])
    assert (np.diff(out[4:8, 3:9], axis=1) >= 0).all()
    assert "inpaint iters=2" in capsys.readouterr().out


def test_remove_buildings_without_rasterized_cells_returns_input_itself(monkeypatch, tmp_path, capsys):
    """没有可栅格化的建筑(几何为 null, 或足迹落在格网之外)时原样返回输入数组本身(同一对象), 不做插值;
    足迹在格网外时打印提示而不是静默通过。"""
    z = np.full((6, 6), 10.0, "float32")
    monkeypatch.setattr(bathtub_flood, "BLD_PATH", str(tmp_path / "buildings.geojson"))
    _write_geojson(tmp_path / "buildings.geojson", [{"type": "Feature", "geometry": None, "properties": {}}])
    assert bathtub_flood.remove_buildings(z, DEM_GRID) is z
    _write_geojson(tmp_path / "buildings.geojson", [_building("远处", _square(DEM_GRID, 60, 60, 62, 62))])
    assert bathtub_flood.remove_buildings(z, DEM_GRID) is z
    assert "no building cells rasterized" in capsys.readouterr().out


def test_remove_buildings_handles_multipolygon_and_keeps_courtyard(monkeypatch, tmp_path):
    """MultiPolygon 的每一部分都被剔除; Polygon 的内环(天井/庭院)不是屋顶, 保持原高程不动。
    地面自西向东抬升, 以便区分"原样保留"与"被填成同一个值"。"""
    z = np.tile(10.0 + 1.0 * np.arange(12), (9, 1)).astype("float32")
    z[1:3, 1:3] = z[1:3, 5:7] = 40.0                               # MultiPolygon 的两个部分
    z[4:8, 7:11] = 40.0
    z[5:7, 8:10] = 10.0 + 1.0 * np.arange(8, 10)                    # 带天井的建筑: 外框 40m, 中间 2×2 是地面
    roof = z == 40.0
    courtyard = z[5:7, 8:10].copy()
    features = [
        {"type": "Feature", "properties": {}, "geometry": {"type": "MultiPolygon", "coordinates": [
            [_square(DEM_GRID, 1, 1, 3, 3)], [_square(DEM_GRID, 1, 5, 3, 7)]]}},
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [
            _square(DEM_GRID, 4, 7, 8, 11), _square(DEM_GRID, 5, 8, 7, 10)]}}]   # 外框 + 与像元对齐的内环(天井)
    _write_geojson(tmp_path / "buildings.geojson", features)
    monkeypatch.setattr(bathtub_flood, "BLD_PATH", str(tmp_path / "buildings.geojson"))
    with _quiet_numpy():
        out = bathtub_flood.remove_buildings(z, DEM_GRID)
    assert (out[roof] < 40.0).all() and (out[roof] >= z[~roof].min()).all() and (out[roof] <= z[~roof].max()).all()
    np.testing.assert_array_equal(out[5:7, 8:10], courtyard)
    np.testing.assert_array_equal(out[~roof], z[~roof])


def test_bathtub_main_writes_depth_extent_and_scenarios(tmp_path, monkeypatch, capsys):
    """整脚本端到端(合成 DSM + 建筑足迹, 两档重现期): 守护三类产物的格式与口径 ——
    裸地 DTM(建筑已剔除、NaN 归 0)、水深 GeoTIFF(float32, nodata=-9999, 河道不淹)、
    逐洼地淹没范围 GeoJSON(每个要素只带自身水面 W)、scenarios.json(径流深 = 雨量/1000×径流系数,
    method=multi-depression, flooded_cells 与水深栅格一致), 以及"雨量越大淹得越深"。"""
    rows, cols = 12, 12
    ground = np.tile(10.0 + 0.2 * np.arange(cols), (rows, 1)).astype("float32")
    ground[:, :2] = -5.0                                           # 最西两列: 河道
    ground[5:9, 5:9] = 7.0                                         # 4×4 的洼地(会蓄水)
    dem = ground.copy()
    dem[2:4, 7:9] = 40.0                                           # DSM 里的建筑
    dem[10, 11] = np.nan                                           # 缺测高程
    (tmp_path / "dem").mkdir()
    _write_tif(tmp_path / "dem" / "study_dem.tif", dem, DEM_GRID)
    _write_geojson(tmp_path / "buildings.geojson", [_building("丙", _square(DEM_GRID, 2, 7, 4, 9))])
    monkeypatch.setattr(bathtub_flood, "DEM_PATH", str(tmp_path / "dem" / "study_dem.tif"))
    monkeypatch.setattr(bathtub_flood, "BLD_PATH", str(tmp_path / "buildings.geojson"))
    monkeypatch.setattr(bathtub_flood, "OUTDIR", str(tmp_path / "flood_out"))
    monkeypatch.setattr(bathtub_flood, "ROOT", str(tmp_path))       # DTM 写到 ROOT/dem/study_dtm.tif
    rains = {10: 198.9, 100: 300.6}
    monkeypatch.setattr(bathtub_flood, "RETURNS", rains)
    bathtub_flood.main()
    assert "wrote 2 组" in capsys.readouterr().out

    with rasterio.open(tmp_path / "dem" / "study_dtm.tif") as src:
        assert src.nodata == bathtub_flood.TIF_NODATA
        dtm = src.read(1)
    assert dtm.dtype == np.float32 and np.isfinite(dtm).all()
    expected_dtm = ground.copy()
    expected_dtm[10, 11] = 0.0                                     # 缺测高程归 0(计入河道口径)
    roof = np.zeros(dem.shape, bool)
    roof[2:4, 7:9] = True
    for r, c in zip(*np.nonzero(roof)):                           # 建筑格网 <- 3×3 窗口内非建筑有效邻格的均值
        r0, c0 = max(r - 1, 0), max(c - 1, 0)
        neighbours = dem[r0:r + 2, c0:c + 2][~roof[r0:r + 2, c0:c + 2]].astype("float64")
        expected_dtm[r, c] = neighbours[~np.isnan(neighbours)].mean()
    np.testing.assert_allclose(dtm, expected_dtm, atol=1e-5)
    assert 11.2 <= dtm[roof].min() and dtm[roof].max() <= 11.8    # 落在周边地面(11.2~11.8m)范围内, 不再是 40m

    scenarios = json.loads((tmp_path / "flood_out" / "scenarios.json").read_text(encoding="utf-8"))
    assert [s["return_period_y"] for s in scenarios] == [10, 100]
    area = cell_area_m2(DEM_GRID)
    flooded_cells, maxima = [], []
    for scen in scenarios:
        T = scen["return_period_y"]
        assert scen["rain_mm"] == rains[T]
        assert scen["runoff_depth_m"] == round(rains[T] / 1000.0 * RUNOFF_COEF, 4)
        assert scen["method"] == "multi-depression" and scen["river_cells"] == int((dtm <= 0).sum())
        with rasterio.open(tmp_path / "flood_out" / ("flood_depth_%dy.tif" % T)) as src:
            assert src.dtypes == ("float32",) and src.nodata == bathtub_flood.TIF_NODATA
            depth = src.read(1)
        assert np.isfinite(depth).all() and (depth[dtm <= 0] == 0).all()
        flooded = (depth > DEPTH_THRESH) & (dtm > 0)
        assert int(flooded.sum()) == scen["flooded_cells"] and flooded.any()
        assert scen["max_depth_m"] == round(float(depth[flooded].max()), 2)
        assert scen["flooded_area_km2"] == pytest.approx(flooded.sum() * area / 1e6, abs=6e-4)
        assert 1 <= len(scen["top_pools"]) <= 3
        extent = json.loads((tmp_path / "flood_out" / ("flood_extent_%dy.geojson" % T)).read_text(encoding="utf-8"))
        assert extent["type"] == "FeatureCollection"
        assert extent["crs"] == {"type": "name", "properties": {"name": "EPSG:4326"}}
        assert 1 <= len(extent["features"]) <= scen["n_pools"]
        assert all(set(f["properties"]) == {"W"} and f["geometry"]["type"] in ("Polygon", "MultiPolygon")
                   for f in extent["features"])
        assert all(7.0 <= f["properties"]["W"] <= 10.8 for f in extent["features"])   # 洼地水面: 高于坑底 7m、不高于溢口 10.8m
        flooded_cells.append(scen["flooded_cells"])
        maxima.append(scen["max_depth_m"])
    assert flooded_cells == sorted(flooded_cells) and maxima == sorted(maxima) and maxima[-1] > maxima[0] > 0


# ---------------- export_web: 前端数据导出 ----------------
def test_exterior_ring_takes_outer_ring_of_polygon_and_first_of_multipolygon():
    """Polygon 取 coordinates[0](外环, 不是内环的洞); MultiPolygon 取第一个多边形的外环; 空环原样返回(调用方按假值跳过)。"""
    outer = [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]]
    hole = [[1, 1], [2, 1], [2, 2], [1, 2], [1, 1]]
    polygon = {"type": "Polygon", "coordinates": [outer, hole]}
    assert export_web.exterior_ring(polygon) is outer
    second = [[10, 10], [14, 10], [14, 14], [10, 14], [10, 10]]
    multi = {"type": "MultiPolygon", "coordinates": [[outer, hole], [second]]}
    assert export_web.exterior_ring(multi) is outer
    assert export_web.exterior_ring({"type": "Polygon", "coordinates": [[]]}) == []


@pytest.mark.parametrize("geom", [
    {"type": "Point", "coordinates": [1, 2]},
    {"type": "MultiPoint", "coordinates": [[1, 2]]},
    {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
    {"type": "MultiLineString", "coordinates": [[[0, 0], [1, 1]]]},
    {"type": "GeometryCollection", "geometries": [{"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 0]]]}]},
])
def test_exterior_ring_is_none_for_non_area_geometries(geom):
    """非面要素(点、线、几何集合)没有外环: 返回 None, main() 据此跳过该建筑, 不去读 coordinates[0]。"""
    assert export_web.exterior_ring(geom) is None


WEB_GRID = Affine(0.005, 0, 113.30, 0, -0.005, 23.13)                  # 6 行 × 8 列合成格网, 最西两列是河道


@pytest.fixture
def web_inputs(tmp_path, monkeypatch):
    """export_web 的合成输入(全部在 tmp_path): DTM、两档情景、五档水深与淹没范围, 以及 6 个建筑
    (含 null 几何、点要素、MultiPolygon、带内环、无属性、height=null); 脚本里的路径常量全部改指 tmp_path。
    返回 (tmp_path, 情景列表, 建筑要素列表)。"""
    rows, cols = 6, 8
    dtm = np.full((rows, cols), 10.0, "float32")
    dtm[:, :2] = -3.0
    for folder in ("dem", "flood_out", "frontend/assets/data"):
        (tmp_path / folder).mkdir(parents=True)
    _write_tif(tmp_path / "dem" / "study_dtm.tif", dtm, WEB_GRID)
    scenes = [{"return_period_y": 2, "rain_mm": 118.5, "note": "合成"},
              {"return_period_y": 100, "rain_mm": 300.6}]
    (tmp_path / "flood_out" / "scenarios.json").write_text(json.dumps(scenes, ensure_ascii=False), encoding="utf-8")
    courtyard = [[113.335, 23.122], [113.337, 23.120], [113.335, 23.118], [113.333, 23.120], [113.335, 23.122]]
    features = [
        {"type": "Feature", "properties": {"name": "甲塔", "height": 30},
         "geometry": {"type": "Polygon", "coordinates": [_square(WEB_GRID, 2, 3, 3, 4)]}},
        {"type": "Feature", "properties": {"name": "乙塔", "height": 120.5},
         "geometry": {"type": "MultiPolygon", "coordinates": [[_square(WEB_GRID, 3, 5, 4, 6)],
                                                               [_square(WEB_GRID, 5, 7, 6, 8)]]}},
        {"type": "Feature", "properties": {"name": "无几何"}, "geometry": None},
        {"type": "Feature", "properties": {"name": "点要素"},
         "geometry": {"type": "Point", "coordinates": [113.31, 23.12]}},
        {"type": "Feature", "properties": {},
         "geometry": {"type": "Polygon", "coordinates": [_square(WEB_GRID, 1, 6, 3, 8), courtyard]}},
        {"type": "Feature", "properties": {"name": "丁", "height": None},
         "geometry": {"type": "Polygon", "coordinates": [_square(WEB_GRID, 4, 2, 5, 3)]}},
    ]
    _write_geojson(tmp_path / "buildings.geojson", features)
    for T in RETURNS:
        depth = np.zeros((rows, cols), "float32")
        depth[1:5, 3:7] = T / 100.0
        depth[:, :2] = 2.0                                         # 河道很深, 但导出时必须保持透明
        _write_tif(tmp_path / "flood_out" / ("flood_depth_%dy.tif" % T), depth, WEB_GRID)
        _write_geojson(tmp_path / "flood_out" / ("flood_extent_%dy.geojson" % T),
                       [_building("", _square(WEB_GRID, 1, 3, 2, 4)), _building("", _square(WEB_GRID, 4, 6, 6, 8))])
    monkeypatch.setattr(export_web, "ROOT", str(tmp_path))
    monkeypatch.setattr(export_web, "SCEN", str(tmp_path / "flood_out" / "scenarios.json"))
    monkeypatch.setattr(export_web, "DTM", str(tmp_path / "dem" / "study_dtm.tif"))
    monkeypatch.setattr(export_web, "BLD", str(tmp_path / "buildings.geojson"))
    return tmp_path, scenes, features


def _read_js(path, variable):
    """读取 "// auto-generated by export_web.py\\nvar <变量> = <JSON>;" 形式的产物。"""
    text = path.read_text(encoding="utf-8")
    prefix = "// auto-generated by export_web.py\nvar %s = " % variable
    assert text.startswith(prefix) and text.endswith(";"), text[:80]
    return json.loads(text[len(prefix):-1])


def test_export_web_main_writes_four_kinds_of_frontend_products(tmp_path, capsys, web_inputs):
    """整脚本端到端(合成输入): 守护四类前端产物 —— flood_scenarios.js 的文本格式;
    水深 PNG 只在"水深超阈值且为陆域"的像元上不透明(河道即使水深 2m 也透明, 未超阈值的情景整幅透明),
    颜色取共享色带(1m 水深 = 138/197/229); buildings_3d.js: 无几何/点要素被跳过, MultiPolygon 取第一个多边形的外环,
    地面高程取 DTM 在轮廓质心处的值, 缺属性补默认; flood_extent.js 以重现期字符串为键, 值为各要素的外环列表。"""
    _, scenes, _ = web_inputs
    export_web.main()
    data = tmp_path / "frontend" / "assets" / "data"
    assert sorted(p.name for p in data.iterdir()) == sorted(
        ["buildings_3d.js", "flood_extent.js", "flood_scenarios.js"] + ["flood_depth_%dy.png" % T for T in RETURNS])
    assert (data / "flood_scenarios.js").read_text(encoding="utf-8") == "\n".join([
        "// auto-generated by export_web.py",
        "var FLOOD_SCENARIOS = " + json.dumps(scenes, ensure_ascii=False) + ";",
        "var STUDY_BOUNDS = " + json.dumps(STUDY_BOUNDS) + ";",
        "var DEPTH_CAP = %g;" % DEPTH_CAP])
    with rasterio.open(tmp_path / "dem" / "study_dtm.tif") as src:
        land = src.read(1).astype("float32") > 0
    for T in RETURNS:
        with rasterio.open(tmp_path / "flood_out" / ("flood_depth_%dy.tif" % T)) as src:
            depth = src.read(1).astype("float32")
        with Image.open(data / ("flood_depth_%dy.png" % T)) as im:
            assert im.format == "PNG" and im.mode == "RGBA" and im.size == (8, 6)
            rgba = np.asarray(im)
        alpha = rgba[..., 3]
        assert ((alpha == 200) == ((depth > DEPTH_THRESH) & land)).all()
        assert (alpha[:, :2] == 0).all()                           # 河道: 即使水深 2m 也不着色
    with Image.open(data / "flood_depth_2y.png") as im:
        assert (np.asarray(im)[..., 3] == 0).all()                 # 0.02m 未超阈值: 整幅透明
    with Image.open(data / "flood_depth_100y.png") as im:
        assert int((np.asarray(im)[..., 3] == 200).sum()) == 16 and (np.asarray(im)[1, 3] == [138, 197, 229, 200]).all()
    assert _read_js(data / "buildings_3d.js", "BUILDINGS_3D") == [
        {"name": "甲塔", "h": 30.0, "g": 10.0, "ring": _rounded(_square(WEB_GRID, 2, 3, 3, 4))},
        {"name": "乙塔", "h": 120.5, "g": 10.0, "ring": _rounded(_square(WEB_GRID, 3, 5, 4, 6))},
        {"name": "", "h": 0.0, "g": 10.0, "ring": _rounded(_square(WEB_GRID, 1, 6, 3, 8))},    # 内环不进轮廓
        {"name": "丁", "h": 0.0, "g": 10.0, "ring": _rounded(_square(WEB_GRID, 4, 2, 5, 3))},
    ]
    extent = _read_js(data / "flood_extent.js", "FLOOD_EXTENT")
    assert list(extent) == [str(T) for T in RETURNS]
    assert extent["100"] == [_square(WEB_GRID, 1, 3, 2, 4), _square(WEB_GRID, 4, 6, 6, 8)]
    out = capsys.readouterr().out
    assert "wrote flood_scenarios.js  (2 scenarios)" in out and "wrote buildings_3d.js  (4 buildings)" in out


def test_export_web_without_readable_dtm_drops_land_mask_and_continues(tmp_path, monkeypatch, capsys, web_inputs):
    """陆域掩膜读取用的 ROOT/dem/study_dtm.tif 打不开时(如 bathtub_flood 尚未产出)不中断:
    打印提示后继续导出, PNG 退化为不遮河道(仅按水深着色); 建筑采样用的 DTM 常量若另指有效栅格, 其余产物照常。"""
    spare = tmp_path / "elsewhere" / "study_dtm.tif"
    spare.parent.mkdir()
    spare.write_bytes((tmp_path / "dem" / "study_dtm.tif").read_bytes())
    monkeypatch.setattr(export_web, "DTM", str(spare))
    (tmp_path / "dem" / "study_dtm.tif").unlink()
    export_web.main()
    data = tmp_path / "frontend" / "assets" / "data"
    assert "DTM 不可读" in capsys.readouterr().out
    with Image.open(data / "flood_depth_2y.png") as im:              # 陆域 0.02m 未超阈值, 只剩河道(2m)被着色
        alpha = np.asarray(im)[..., 3]
    assert (alpha[:, :2] == 200).all() and int((alpha == 200).sum()) == 12
    assert len(_read_js(data / "buildings_3d.js", "BUILDINGS_3D")) == 4


def test_export_web_closes_every_handle_it_opens(tmp_path, monkeypatch, web_inputs):
    """句柄守卫(上下文管理器重构的目的): main() 打开过的每个文本句柄与每个栅格数据集, 无论正常返回还是
    中途抛异常(这里让一个 height 不是数值的建筑在循环末尾触发 ValueError), 事后都必须已关闭。
    旧写法 json.load(open(...)) 与异常路径上被跳过的手工 src.close() 都做不到, Windows 上会一直占着文件。"""
    _, _, features = web_inputs
    handles, datasets = [], []
    real_open, real_rasterio_open = builtins.open, rasterio.open

    def tracking_open(*args, **kwargs):
        handle = real_open(*args, **kwargs)
        handles.append(handle)                                     # 持有强引用: 未显式关闭的句柄不会被引用计数"顺手"回收
        return handle

    def tracking_rasterio_open(*args, **kwargs):
        dataset = real_rasterio_open(*args, **kwargs)
        datasets.append(dataset)
        return dataset

    monkeypatch.setattr(builtins, "open", tracking_open)
    monkeypatch.setattr(rasterio, "open", tracking_rasterio_open)
    export_web.main()                                              # 正常路径
    _write_geojson(tmp_path / "buildings.geojson", features + [
        {"type": "Feature", "properties": {"name": "坏数据", "height": "N/A"},
         "geometry": {"type": "Polygon", "coordinates": [_square(WEB_GRID, 5, 3, 6, 4)]}}])
    with pytest.raises(ValueError, match="could not convert"):     # 异常路径: 建筑循环在 DTM 打开之后抛错
        export_web.main()
    assert len(handles) >= 7 and len(datasets) >= 7                # 追踪器确实看到了脚本打开的文件
    unclosed = [getattr(h, "name", repr(h)) for h in handles if not h.closed]
    unclosed += [f for d in datasets if not d.closed for f in d.files]
    assert unclosed == [], unclosed


# ---------------- Phase 3 · Task 3B: 空间划分 / 遥感纯函数 / 不确定性带 / 时间口径 ----------------
@pytest.mark.parametrize("path, scene", [
    ("/x/GF-2/China_034_10_5.tif", "China_034"),
    ("Vietnam_007_8_1.tif", "Vietnam_007"),
    ("C:/data/region with space_12_3_0.tif", "region with space_12"),
    ("single.tif", "single"),
])
def test_scene_of_groups_tiles_by_first_two_underscore_fields(path, scene):
    """场景键 = 文件名前两段: 同一景的多张瓦片必须落进同一个场景, 场景级空间划分才有意义。"""
    assert train_unet.scene_of(path) == scene


def test_split_region_keeps_scenes_apart_and_every_region_in_train():
    """场景级空间划分: 同一场景的瓦片不得同时出现在训练集与验证集(空间泄漏);
    每个大区至少留一景在训练集; 两个集合恰好瓜分全部样本; 同一种子结果可复现。"""
    def tiles(region, scene, n):
        return [("/data/%s_%03d_10_%d.tif" % (region, scene, i), "/data/label.tif") for i in range(n)]

    pairs = (tiles("China", 1, 3) + tiles("China", 2, 2) + tiles("China", 3, 2)
             + tiles("Vietnam", 1, 4))                 # Vietnam 只有一景: 不能整区拿去做验证

    train, val, val_scenes = train_unet.split_region(pairs, val_frac=0.3, seed=0)

    assert sorted(train + val) == sorted(pairs)
    assert len(val) >= int(len(pairs) * 0.3) and val_scenes     # 验证集确实划出来了: 否则下面"不跨集合"的断言会空过
    assert set(val_scenes) == {train_unet.scene_of(p[0]) for p in val}
    assert not {train_unet.scene_of(p[0]) for p in train} & {train_unet.scene_of(p[0]) for p in val}
    assert {train_unet.region_of(p[0]) for p in train} == {"China", "Vietnam"}
    assert all(train_unet.region_of(p[0]) == "China" for p in val)    # Vietnam 只有一景, 永远不会被拿去做验证
    assert train_unet.split_region(pairs, val_frac=0.3, seed=0)[2] == val_scenes


def test_cloud_frac_counts_only_cloud_classes_among_valid_pixels():
    """SCL 云污染占比: 只统计 3/8/9/10 四类云, 分母是有限值像元; 全部缺测记为 1.0。"""
    scl = np.array([[4, 8, 9], [10, np.nan, 2]], dtype="float32")
    assert realevent_beijiang.cloud_frac(scl) == pytest.approx(3 / 5)
    assert realevent_beijiang.cloud_frac(np.full((3, 3), np.nan)) == 1.0
    assert realevent_beijiang.cloud_frac(np.array([4, 5, 6])) == 0.0


def test_depth_rgba_colours_only_finite_flooded_cells_with_alpha_200():
    """事件水深成图: NaN 先清成 0 再着色(不触发 uint8 转换告警), 只有有限且超过淹没阈值的格子带 alpha=200。"""
    depth = np.array([[0.0, 0.5], [np.nan, 2.0]], dtype="float32")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        rgba = realevent_beijiang.depth_rgba(depth)
    assert rgba.shape == (2, 2, 4) and rgba.dtype == np.uint8
    assert rgba[..., 3].tolist() == [[0, 200], [0, 200]]


def test_truecolor_rgb_stretches_by_percentile_and_blanks_invalid_pixels():
    """真彩色合成: 以 98 分位为拉伸上限并裁到 0..255(极亮的少数像元被裁满), 非有限值像元置 0。"""
    band = np.full((10, 10), 1000.0, dtype="float32")
    band[0, 0] = np.nan
    band[0, 1] = 5000.0                          # 只占有效值 1%: 低于 98 分位, 拉伸上限仍是 1000
    band[0, 2] = 500.0                           # 半亮 → 127
    rgb = realevent_beijiang.truecolor_rgb(band, band, band)
    assert rgb.shape == (10, 10, 3) and rgb.dtype == np.uint8
    assert (rgb[0, 0] == 0).all() and (rgb[1, 1] == 255).all()
    assert (rgb[0, 1] == 255).all() and (rgb[0, 2] == 127).all()


def test_uncertainty_bands_writes_low_central_high_envelope(tmp_path, monkeypatch):
    """uncertainty_bands.main(): 对设计暴雨 ±20% 三档各反演一次并写出 uncertainty.json;
    三档的水位、淹没面积、最大水深随雨量单调不减; 缺设计暴雨表时回退到全仓后备表。"""
    z = np.full((24, 24), 5.0, dtype="float32")
    z[6:18, 6:18] = 2.0                           # 一块高于 0 的洼地(z<=0 在本仓库的口径里算河道, 不计入陆地淹没)
    dem, storm, out = tmp_path / "dtm.tif", tmp_path / "design_storm_24h.json", tmp_path / "uncertainty.json"
    with rasterio.open(dem, "w", driver="GTiff", height=24, width=24, count=1, dtype="float32",
                       transform=Affine(0.0005, 0, 113.30, 0, -0.0005, 23.13)) as dst:
        dst.write(z, 1)
    monkeypatch.setattr(uncertainty_bands, "DTM_PATH", str(dem))
    monkeypatch.setattr(uncertainty_bands, "STORM_JSON", str(storm))
    monkeypatch.setattr(uncertainty_bands, "OUT_JSON", str(out))
    storm.write_text(json.dumps({"100": 300.0}), encoding="utf-8")

    uncertainty_bands.main()

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["band_pct"] == 0.2 and list(data["scenarios"]) == ["100"]
    entry = data["scenarios"]["100"]
    assert entry["rain_mm"] == 300.0
    for key in ("W", "area_km2", "max_depth_m"):
        assert list(entry[key]) == ["low", "central", "high"]
        assert entry[key]["low"] <= entry[key]["central"] <= entry[key]["high"], key
    assert entry["W"]["low"] < entry["W"]["central"] < entry["W"]["high"]        # 三档确实不同(±20% 生效)
    assert entry["max_depth_m"]["low"] < entry["max_depth_m"]["high"]
    assert entry["area_km2"]["high"] > 0                     # 洼地确实被淹到, 不是三档全 0

    storm.unlink()                                            # 缺设计暴雨表 → 用全仓后备表
    uncertainty_bands.main()
    assert sorted(json.loads(out.read_text(encoding="utf-8"))["scenarios"]) == sorted(str(t) for t in RETURNS_FALLBACK)


FROZEN = datetime.datetime(2026, 12, 25, 23, 30, tzinfo=app_clock.CN_TZ)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_facilities_timestamp_is_beijing_time(tmp_path, monkeypatch):
    """P2-7: fetched_at 原先用宿主机本地时间(time.strftime), 换一台时区不同的机器产物就变了。
    应走 core.clock 的北京时间(与全站一致), 输出格式保持 %Y-%m-%d %H:%M:%S。"""
    poi = {"pois": [{"name": "学校POI", "address": "", "lonlat": "113.320000,23.110000"}]}
    target = tmp_path / "critical_facilities.json"
    monkeypatch.setattr(fetch_facilities, "_tdt_key", lambda: "0" * 32)
    monkeypatch.setattr(fetch_facilities.urllib.request, "urlopen", lambda request, timeout: _FakeResponse(poi))
    monkeypatch.setattr(fetch_facilities.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(fetch_facilities, "OUT", str(target))
    monkeypatch.setattr(app_clock, "now", lambda: FROZEN)

    assert fetch_facilities.main() == 0
    assert json.loads(target.read_text(encoding="utf-8"))["fetched_at"] == "2026-12-25 23:30:00"


def test_facilities_search_bounds_come_from_the_study_area_constant():
    """检索范围原先手抄了两份(BBOX 元组与天地图查询串 MAPBOUND), 应同源于全仓唯一权威常量 STUDY_WS;
    查询串的取值不得因这次改动而变。"""
    assert fetch_facilities.BBOX == STUDY_WS
    assert fetch_facilities.MAPBOUND == "113.300000,23.090000,113.340000,23.130000"


def test_unet_metrics_timestamp_is_beijing_time(tmp_path, monkeypatch):
    """P2-7: generated_at 同样改用北京时间, 输出格式保持 %Y-%m-%d %H:%M。"""
    Image.fromarray(np.tile(np.uint8([0, 140, 255]), (2, 2, 1))).save(tmp_path / "China_001_pred.png")
    Image.fromarray(np.tile(np.uint8([0, 255, 140]), (2, 2, 1))).save(tmp_path / "China_001_gt.png")
    np.save(tmp_path / "China_001_pred_mask.npy", np.array([[1, 0], [0, 0]], dtype=np.uint8))
    np.save(tmp_path / "China_001_gt_mask.npy", np.array([[1, 1], [0, 0]], dtype=np.uint8))
    out = tmp_path / "metrics.json"
    monkeypatch.setattr(unet_metrics, "SAMPLES", str(tmp_path))
    monkeypatch.setattr(unet_metrics, "OUT_JSON", str(out))
    monkeypatch.setattr(app_clock, "now", lambda: FROZEN)

    unet_metrics.main()

    assert json.loads(out.read_text(encoding="utf-8"))["generated_at"] == "2026-12-25 23:30"
