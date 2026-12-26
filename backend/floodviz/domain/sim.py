# -*- coding: utf-8 -*-
"""在线模拟/单点过程线/集合预报的计算核心(供端点与问答工具共用)。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
2026-12-25 审计 P2-9: _bathtub 去掉从未使用的 z 参数(地形始终来自 _get_flood_model)。
"""
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前; 单独 import 本模块时也要生效)
import json
import os
import random
import numpy as np
from backend.floodviz.domain import terrain as flood_terrain
from rasterio.features import shapes as _rio_shapes
from backend.floodviz.domain.impact import hotspot_stats, impact_stats
from backend.floodviz.domain.terrain import _sample_grid, _zone_ratios
from backend.floodviz.core.config import DEPTH_THRESH, RETURNS_FALLBACK, RUNOFF_COEF, cell_area_m2  # 全仓唯一权威常量
from backend.floodviz.core.support import Memo as _Memo

from backend.floodviz.paths import ROOT  # 仓库根(与 app.py 同级)


_C_LO, C_HI = 0.05, 0.95   # 径流系数取值范围: 模拟端点的 Query 校验、集合采样钳位与 LLM 工具参数校验共用


def _bathtub(q):
    """多洼地独立水面浴缸法(对标§四1; 实现唯一权威 flood_core.DepressionModel)。
    返回 (展示水位=最深洼地水面, 全域水深栅格 float32)。地形取自 _get_flood_model(), 与 _get_dtm() 同源。"""
    model, transform = flood_terrain._get_flood_model()
    depth, info = model.flood(q, cell_area_m2(transform))
    return info["water_level_m"], depth


def _online_sim_core(rain_mm, c, top=5, drain_mm=0.0):
    """在线模拟核心逻辑(供端点与问答复用; 参数须为普通数值)。
    多洼地独立水面(对标§四1): 每个淹没多边形携带自身水面 W(properties.W),
    前端按斑块独立挤出水面; water_level_m 为最深洼地水面(展示口径)。
    drain_mm: 排水折减(mm/24h, 对标§四2/§四14)——泵站强排/管网改造的工程方案预演。"""
    model, transform = flood_terrain._get_flood_model()
    z = model.z.astype("float32")
    q = rain_mm / 1000.0 * c
    depth, finfo = model.flood(q, cell_area_m2(transform), drain_depth_m=drain_mm / 1000.0)
    W = finfo["water_level_m"]
    land = z > 0
    flooded = (depth > DEPTH_THRESH) & land
    dep_lab2d = model._dep_lab.reshape(z.shape)
    feats = []
    for l in finfo["levels"]:
        m = flooded & (dep_lab2d == l["dep"])
        if not m.any():
            continue
        for g, v in _rio_shapes(m.astype("uint8"), mask=m, transform=transform):
            if v == 1:
                feats.append({"type": "Feature", "geometry": g,
                              "properties": {"W": round(float(l["W_m"]), 2)}})
    area = cell_area_m2(transform)
    return {
        "rain_mm": rain_mm, "c": round(c, 2), "drain_mm": round(drain_mm, 1),
        "water_level_m": round(float(W), 2),
        "runoff_depth_m": round(q, 4),
        "mean_depth_m": round(float(depth[flooded].mean()), 2) if flooded.any() else 0.0,
        "max_depth_m": round(float(depth[flooded].max()), 2) if flooded.any() else 0.0,
        "flooded_area_km2": round(float(flooded.sum() * area) / 1e6, 3),
        "flooded_cells": int(flooded.sum()),
        "n_pools": len(finfo["levels"]),
        "zones": _zone_ratios(z, depth, 3),
        "impact": impact_stats(depth, transform),
        "hotspots": hotspot_stats(flooded, depth, transform, top),
        "extent": {"type": "FeatureCollection", "features": feats},
        "note": "多洼地独立水面反演(默认 c=0.5 与重现期场景同口径; drain_mm 为排水工程折减)",
    }


def _hydrograph_core(lon, lat, rain_mm, c):
    """单点过程线核心(端点与 LLM 工具共用)。
    24h 三角形设计雨型(峰现系数 0.4, 与前端演进动画同口径) → 16 档累积径流
    → 多洼地反演 → 采样点水深序列。体积守恒模型无出流, 序列为单调涨水段。"""
    model, transform = flood_terrain._get_flood_model()
    z = model.z.astype("float32")
    zg = _sample_grid(z, transform, lon, lat)
    if zg is None or zg <= 0:
        return {"error": "该点不在研究区陆域范围内"}
    r, K = 0.4, 16

    def tri_cum(x):                      # 三角雨型累积比例(解析式, 总量归一)
        return x * x / r if x <= r else r + 2 * (x - r) - (x - r) ** 2 / (1 - r)

    area_m2 = cell_area_m2(transform)
    series, onset_t, peak = [], None, 0.0
    for k in range(1, K + 1):
        x = k / K
        cum_mm = rain_mm * tri_cum(x)
        depth, finfo = model.flood(cum_mm / 1000.0 * c, area_m2)
        dv = _sample_grid(depth, transform, lon, lat) or 0.0
        if onset_t is None and dv > DEPTH_THRESH:
            onset_t = round(x * 24, 1)
        peak = max(peak, dv)
        series.append({"t_h": round(x * 24, 1), "rain_cum_mm": round(cum_mm, 1),
                       "depth_m": round(dv, 3),
                       "W_m": finfo["water_level_m"]})
    return {"lon": lon, "lat": lat, "rain_mm": rain_mm, "c": c,
            "ground_m": round(float(zg), 2),
            "onset_t_h": onset_t, "peak_depth_m": round(peak, 3),
            "flooded": peak > DEPTH_THRESH,
            "series": series,
            "note": "三角形设计雨型(峰现系数0.4)+多洼地体积守恒反演; 单调涨水段(无退水过程)"}


# ==== 集合预报(对标§四5): 多参数蒙特卡洛 → 逐格淹没概率场 ====
_ens_m = _Memo(limit=32)


def _design_rain(T):
    p = os.path.join(ROOT, "flood_out", "scenarios.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            ss = json.load(f)
        s = next((x for x in ss if x.get("return_period_y") == T), None)
        if s:
            return float(s["rain_mm"])
    return float(RETURNS_FALLBACK.get(T, 300.6))


def _ensemble_core(T, n=24):
    """确定性种子蒙特卡洛: 设计暴雨 ±20% × 径流系数 ±0.07 → 淹没概率场与 W 分位数。
    flood_core 反演为查表级, 24 个成员毫秒-秒级; 结果缓存(key=T,n)。"""
    def _load():
        model, transform = flood_terrain._get_flood_model()
        land = model.z > 0
        area = cell_area_m2(transform)
        rain = _design_rain(T)
        rng = random.Random(202600 + T)      # 固定种子: 可复现, 缓存友好
        prob = np.zeros(model.z.shape, dtype="float32")
        ws, areas = [], []
        for _i in range(n):
            r_i = rain * rng.uniform(0.8, 1.2)
            c_i = min(C_HI, max(_C_LO, RUNOFF_COEF + rng.uniform(-0.07, 0.07)))
            depth, finfo = model.flood(r_i / 1000.0 * c_i, area)
            prob += ((depth > DEPTH_THRESH) & land).astype("float32")
            ws.append(finfo["water_level_m"])
            areas.append(round(float(((depth > DEPTH_THRESH) & land).sum() * area) / 1e6, 3))
        prob /= n
        ws = sorted(ws)
        return {"prob": prob, "n": n, "rain_mm": rain,
                "W_p10": round(ws[int(0.10 * n)], 2), "W_p50": round(ws[n // 2], 2),
                "W_p90": round(ws[min(n - 1, int(0.90 * n))], 2),
                "area_min_km2": min(areas), "area_max_km2": max(areas)}
    return _ens_m.get_or_compute((T, n), _load)
