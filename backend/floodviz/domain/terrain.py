# -*- coding: utf-8 -*-
"""研究区数据加载层: DTM/水深/人口/建筑 + 采样与分区工具(带进程级缓存)。

数据源接缝: _get_dtm / _get_flood_model / _load_depth_tif / _get_buildings / _get_pop 会被测试整体替换,
其它模块(含 app.py)调用它们时一律写 flood_terrain.xxx() —— 按模块属性在调用时取值,
monkeypatch.setattr(flood_terrain, "xxx", ...) 才对所有调用方同时生效。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
"""
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前)
import json
import logging
import math
import os
import numpy as np
import rasterio
import tifffile
from backend.floodviz.domain.kernel import DepressionModel  # 多洼地独立水面浴缸法(唯一实现, 对标§四1)
from backend.floodviz.core.config import DEPTH_THRESH, M_PER_DEG_LAT, M_PER_DEG_LON_EQUATOR  # 全仓唯一权威常量
from backend.floodviz.core.support import Memo as _Memo

from backend.floodviz.paths import ROOT  # 仓库根(与 app.py 同级)
_log = logging.getLogger("flood")


POP_DENSITY = 23253.0   # 人/km² — 2020年七普天河区常住人口约224万/面积96.33km²(人口格网缺失时的均摊估算口径)


# 进程级缓存(single-flight): 键固定, 首次调用时加载; 测试替换数据源时同时换掉对应的缓存实例
_dtm_m = _Memo()
_bld_m = _Memo()
_pop_m = _Memo()


def _get_dtm():
    """缓存读去建筑 DTM(study_dtm.tif), 与重现期场景同一份地形。返回 (z, transform)。"""
    def _load():
        p = os.path.join(ROOT, "dem", "study_dtm.tif")
        if not os.path.exists(p):
            raise RuntimeError("study_dtm.tif 缺失, 请先运行 pipeline/bathtub_flood.py")
        with rasterio.open(p) as src:
            z = src.read(1).astype("float32")
            transform = src.transform
        z[np.isnan(z)] = 0.0
        return z, transform
    return _dtm_m.get_or_compute("dtm", _load)


_flood_m = _Memo()


def _get_flood_model():
    """缓存多洼地模型(填洼/洼地/汇水预计算一次, 任意雨量反演查表级)。返回 (model, transform)。"""
    def _load():
        z, transform = _get_dtm()
        return DepressionModel(z), transform
    return _flood_m.get_or_compute("model", _load)


def _load_depth_tif(return_period):
    p = os.path.join(ROOT, "flood_out", "flood_depth_%dy.tif" % return_period)
    if not os.path.exists(p):
        return None
    d = tifffile.imread(p).astype("float32")
    d[~np.isfinite(d)] = 0.0
    d[d < 0] = 0.0
    return d


def _zone_ratios(z, depth, grid=3):
    """grid×grid 分区陆地淹没占比(仅陆地, 排除河道), 与 /api/zone_flood 同算法。
    口径与 _zone_depth_stats/预警一致: depth > DEPTH_THRESH(旧版 >0 会把 0-5cm 薄水计入,
    与预警条差 0.1–0.6pp 足以跨级)。"""
    land = z > 0
    flood = (depth > DEPTH_THRESH) & land
    rows, cols = depth.shape
    rstep, cstep = max(1, rows // grid), max(1, cols // grid)
    zones = []
    for i in range(grid):
        rlo, rhi = i * rstep, min((i + 1) * rstep, rows)
        for j in range(grid):
            clo, chi = j * cstep, min((j + 1) * cstep, cols)
            blk_f = flood[rlo:rhi, clo:chi]
            blk_l = land[rlo:rhi, clo:chi]
            nl = int(blk_l.sum())
            zones.append(round(100.0 * (int(blk_f.sum()) / nl) if nl else 0.0, 1))
    return zones


def _ring_area_m2(ring, lat):
    """多边形底面积(m²): 经纬度 shoelace + 纬度尺度校正。"""
    a = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2 * M_PER_DEG_LON_EQUATOR * math.cos(math.radians(lat)) * M_PER_DEG_LAT


def _get_buildings():
    """缓存建筑：从原始 GeoJSON 独立计算，避免测试/部署的共享可变状态。"""
    def _load():
        out = []
        p = os.path.join(ROOT, "gz_tower_buildings.geojson")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                gj = json.load(f)
            for feat in gj.get("features", []):
                g = feat.get("geometry")
                if not g or not g.get("coordinates"):
                    continue
                polys = [g["coordinates"]] if g.get("type") == "Polygon" else g["coordinates"] if g.get("type") == "MultiPolygon" else []
                pieces = []
                for polygon in polys:
                    if not polygon or len(polygon[0]) < 3:
                        continue
                    outer = polygon[0]
                    centre = (sum(pt[0] for pt in outer) / len(outer), sum(pt[1] for pt in outer) / len(outer))
                    area = _ring_area_m2(outer, centre[1])
                    for hole in polygon[1:]:
                        if len(hole) >= 3:
                            area -= _ring_area_m2(hole, centre[1])
                    pieces.append((centre, area))
                if not pieces:
                    continue
                total = sum(piece[1] for piece in pieces)
                lon = sum(piece[0][0] * piece[1] for piece in pieces) / total if total > 0 else pieces[0][0][0]
                lat = sum(piece[0][1] * piece[1] for piece in pieces) / total if total > 0 else pieces[0][0][1]
                pr = feat.get("properties", {}) or {}
                name = pr.get("name") or ""
                h = float(pr.get("height") or 0)
                out.append({"name": name, "lon": float(lon),
                            "lat": float(lat), "height_m": h,
                            "area_m2": round(total, 1),
                            "btype": _building_type(name, h)})
        return out
    return _bld_m.get_or_compute("bld", _load)


PUBLIC_KEYS = ("图书", "博物", "美术馆", "剧院", "体育", "学校", "医院", "政务", "文化", "会展")


def _building_type(name, height):
    """建筑类型判别(损失单价与避难场所筛选用): 名称关键词优先, 其次按高度分档。"""
    if any(k in name for k in PUBLIC_KEYS):
        return "公共"
    if height >= 100:
        return "商业综合体"
    if height >= 60:
        return "商办"
    return "住宅"


def _get_pop():
    """缓存人口格网(pipeline/fetch_pop.py 预生成, 已重采样到 DTM 网格); 缺失返回 None。"""
    def _load():
        p = os.path.join(ROOT, "dem", "study_pop.tif")
        if os.path.exists(p):
            try:
                with rasterio.open(p) as src:
                    return src.read(1).astype("float32")
            except Exception as e:
                _log.warning("study_pop.tif 读取失败, 人口退化为密度估算: %s", e)
        return None
    return _pop_m.get_or_compute("pop", _load)


def _sample_grid(arr, transform, lon, lat):
    """在网格 arr 上取 (lon,lat) 处的值; 越界返回 None。
    用 floor 而非 int()(int 向零截断, 负坐标 -0.5 会回绕成 0 造成假命中)。"""
    try:
        inv = ~transform
        col, row = inv @ (lon, lat)
    except Exception:
        return None
    r, c = int(math.floor(row)), int(math.floor(col))
    if 0 <= r < arr.shape[0] and 0 <= c < arr.shape[1]:
        return float(arr[r, c])
    return None
