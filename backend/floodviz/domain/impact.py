# -*- coding: utf-8 -*-
"""淹没影响: 建筑损失曲线、受影响人口与经济损失、易涝点斑块统计。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
"""
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前; 单独 import 本模块时也要生效)
import numpy as np
from backend.floodviz.domain import terrain as flood_terrain
from rasterio.features import rasterize as _rio_rasterize, shapes as _rio_shapes
from backend.floodviz.domain.terrain import POP_DENSITY, _ring_area_m2, _sample_grid
from backend.floodviz.core.config import DEPTH_THRESH, cell_area_m2  # 全仓唯一权威常量


# 重置单价(元/m²建筑面积, 示例参数): 住宅/商办/商业综合体/公共
UNIT_COST = {"住宅": 8500, "商办": 10000, "商业综合体": 12000, "公共": 7000}

# 水深-损失率曲线族(对标§四15): loss_curve=demo 为项目原设示例参数(所有类型同曲线);
# loss_curve=hazus 数值取自 USACE IWR/HAZUS "单层住宅无地下室"均值 depth-damage 曲线
# (RES1: 1ft≈9%/2ft≈16%/3ft≈23%/4ft≈31%/5ft≈38%, 经 Al Assi et al. 2023 等文献刊载,
# 见 FEMA Hazus Flood Model Technical Manual 曲线目录; 6–8ft(45/51/56%)为同一曲线
# 文献常引续段, 引用需按 FEMA 手册复核; 超出表列深水段按末段饱和处理=保守)。
# 诚实限制: 公开数值仅 RES1 住宅曲线, 商办/商业/公共未分曲线校准(同曲线近似),
# 高层建筑的损失率会被低估。
_HAZUS_CURVE_PTS = [(d * 0.3048, v) for d, v in
                    [(0.0, 0.0), (1, 0.09), (2, 0.16), (3, 0.23), (4, 0.31), (5, 0.38),
                     (6, 0.45), (7, 0.51), (8, 0.56)]]


def _interp_curve(pts, x):
    """分段线性插值(超出右端取饱和值)。"""
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def _loss_rate(depth_m, btype="住宅", curve="demo"):
    """水深-损失率(curve=demo 项目示例单曲线 / hazus USACE-RES1 官方数值曲线, 各类型同曲线近似)。"""
    if depth_m <= DEPTH_THRESH:
        return 0.0
    if curve == "hazus":
        return round(min(0.85, _interp_curve(_HAZUS_CURVE_PTS, depth_m)), 3)
    return round(min(0.85, 0.10 + 0.28 * depth_m + 0.04 * depth_m * depth_m), 3)


def _building_loss(b, depth_m, curve="demo"):
    """单栋建筑直接经济损失(万元) = 重置价值 × 损失率。重置价值 = 底面积×层数×单价。"""
    floors = max(1, round(b["height_m"] / 3.2)) if b["height_m"] > 0 else 6
    value = b["area_m2"] * floors * UNIT_COST.get(b["btype"], 8500)
    return value * _loss_rate(depth_m, b["btype"], curve) / 1e4


def impact_stats(depth, transform, loss_curve="demo"):
    """受影响建筑(质心处水深>0.05m)与受影响人口。

    loss_curve: 损失率曲线族(见 _loss_rate); demo=项目示例参数, hazus=HAZUS 式分类型示意曲线。

    人口口径: 优先用 WorldPop 100m 人口格网(pipeline/fetch_pop.py 产出 dem/study_pop.tif,
    掩膜内人口加和); 格网缺失时按天河区常住人口密度均摊估算——
    2020年七普天河区常住人口约224万/面积96.33km² ≈ 23,253人/km², 明确标注为估算。"""
    z, _ = flood_terrain._get_dtm()
    land = z > 0
    d_land = np.where(land, depth, 0.0)
    flood_m = d_land > DEPTH_THRESH
    blds = flood_terrain._get_buildings()
    affected = []
    loss_total_wan = 0.0
    loss_by_type = {}
    for b in blds:
        d = _sample_grid(d_land, transform, b["lon"], b["lat"])
        if d is not None and d > DEPTH_THRESH:
            loss_wan = _building_loss(b, d, loss_curve)
            loss_total_wan += loss_wan
            loss_by_type[b["btype"]] = loss_by_type.get(b["btype"], 0.0) + loss_wan
            affected.append({"name": b["name"], "depth_m": round(d, 2),
                             "height_m": round(b["height_m"], 1),
                             "btype": b["btype"], "loss_wan": round(loss_wan, 1)})
    affected.sort(key=lambda x: -x["depth_m"])
    flood_km2 = float(flood_m.sum()) * cell_area_m2(transform) / 1e6
    pop = flood_terrain._get_pop()
    if pop is not None and pop.shape == depth.shape:
        v = pop[flood_m & np.isfinite(pop) & (pop > 0)]
        pop_affected, pop_src = int(v.sum()), "worldpop"
    else:
        pop_affected, pop_src = int(round(flood_km2 * POP_DENSITY)), "estimate"
    return {
        "affected_buildings": len(affected),
        "buildings_total": len(blds),
        "top_buildings": affected[:5],
        "flooded_land_km2": round(flood_km2, 3),
        "affected_population": pop_affected,
        "pop_source": pop_src,
        "estimated_loss_wan": round(loss_total_wan, 1),
        "loss_by_type_wan": {k: round(v, 1) for k, v in loss_by_type.items()},
        "loss_curve": loss_curve,
        "loss_note": "直接经济损失估算: 底面积×层数×重置单价×水深损失率曲线"
                     "(%s)" % ("USACE/HAZUS RES1 单层无地下室均值曲线(1ft≈9%…5ft≈38%, 文献刊载; "
                               "各建筑类型未分曲线校准属示意近似, 高层损失率会被低估)" if loss_curve == "hazus"
                               else "项目示例参数"),
    }


# ==== 易涝点 Top-N ====
def _ring_area_km2(ring, lat):
    """多边形面积(km²) = _ring_area_m2 / 1e6(原逐字符重复实现已合一)。"""
    return _ring_area_m2(ring, lat) / 1e6


def hotspot_stats(flood_mask, depth, transform, top=8):
    """淹没斑块(已要求 flood_mask 为陆地淹没)按面积排序的 Top-N:
    面积 / 最大水深 / 平均水深 / 中心点与外包围盒(供前端定位)。
    优化: 先按多边形面积排序, 只对 top-N 栅格化统计(原实现全斑块的栅格化是大头)。"""
    if not flood_mask.any():
        return []
    geoms = [(g, v) for g, v in _rio_shapes(flood_mask.astype("uint8"), mask=flood_mask, transform=transform)
             if v == 1]
    # 先算多边形面积并降序, 只栅格化前 top*3 个(留出dv过滤后的余量)
    def poly_km2(item):
        g = item[0]
        ring = g["coordinates"][0]
        lats = [pt[1] for pt in ring]
        return _ring_area_km2(ring, sum(lats) / len(lats))
    geoms.sort(key=poly_km2, reverse=True)
    items = []
    for g, _v in geoms[:max(top * 3, 12)]:
        ring = g["coordinates"][0]
        lons = [pt[0] for pt in ring]
        lats = [pt[1] for pt in ring]
        lat_c = sum(lats) / len(lats)
        # 栅格统计该斑块水深
        m = _rio_rasterize([(g, 1)], out_shape=depth.shape, transform=transform,
                      fill=0, dtype="uint8") > 0
        dv = depth[m & (depth > DEPTH_THRESH)]
        if dv.size == 0:
            continue
        items.append({
            "area_km2": round(_ring_area_km2(ring, lat_c), 4),
            "max_depth_m": round(float(dv.max()), 2),
            "mean_depth_m": round(float(dv.mean()), 2),
            "lon": round(float((min(lons) + max(lons)) / 2), 5),
            "lat": round(float((min(lats) + max(lats)) / 2), 5),
            "bbox": [round(min(lons), 5), round(min(lats), 5),
                     round(max(lons), 5), round(max(lats), 5)],
        })
    items.sort(key=lambda x: -x["area_km2"])
    return items[:top]
