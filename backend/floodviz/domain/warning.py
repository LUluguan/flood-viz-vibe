# -*- coding: utf-8 -*-
"""分级预警: 分区淹没占比 -> 蓝/黄/橙/红, 城市级阈值。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
"""
from backend.floodviz.domain import terrain as flood_terrain
from backend.floodviz.core.clock import now as _now_cn
from backend.floodviz.core.config import DEPTH_THRESH, cell_area_m2  # 全仓唯一权威常量


# ==== 预警等级(分区蓝/黄/橙/红 + 城市级预警发布) ====
_WARN_RANK = {"无": 0, "蓝色": 1, "黄色": 2, "橙色": 3, "红色": 4}
_WARN_STYLE = {
    "蓝色": {"color": "#42a5f5", "advice": "关注积水, 低洼路段谨慎通行"},
    "黄色": {"color": "#ffd54f", "advice": "避免进入地下车库/下穿隧道, 出行避开易涝点"},
    "橙色": {"color": "#ff8a65", "advice": "减少外出, 地下空间停用, 低洼人员做好转移准备"},
    "红色": {"color": "#ef5350", "advice": "立即转移低洼与地下空间人员, 实施交通管制, 开放应急避难场所"},
}


def _zone_depth_stats(z, depth, grid=3):
    """分区(陆地)淹没占比 + 最大水深 + 平均水深。"""
    land = z > 0
    rows, cols = depth.shape
    rstep, cstep = max(1, rows // grid), max(1, cols // grid)
    out = []
    for i in range(grid):
        rlo, rhi = i * rstep, min((i + 1) * rstep, rows)
        for j in range(grid):
            clo, chi = j * cstep, min((j + 1) * cstep, cols)
            blk_d = depth[rlo:rhi, clo:chi]
            blk_l = land[rlo:rhi, clo:chi]
            dv = blk_d[blk_l & (blk_d > DEPTH_THRESH)]
            nl = int(blk_l.sum())
            ratio = 100.0 * dv.size / nl if nl else 0.0
            out.append({"ratio": round(ratio, 1),
                        "max": round(float(dv.max()), 2) if dv.size else 0.0,
                        "mean": round(float(dv.mean()), 2) if dv.size else 0.0})
    return out


def _zone_level(st):
    """单区预警等级: 按该区陆地淹没占比分档(片区地势低洼, 水深指标不敏感, 以面积占比为准)。"""
    r = st["ratio"]
    if r >= 20:
        return "红色"
    if r >= 14:
        return "橙色"
    if r >= 8:
        return "黄色"
    if r >= 3:
        return "蓝色"
    return "无"


# 城市级预警阈值(按陆域淹没面积 km²): 该片区低洼, 2年一遇即有明显淹没
_CITY_AREAS = [(1.60, "红色"), (1.30, "橙色"), (1.00, "黄色"), (0.60, "蓝色")]


def _city_level_by_area(area_km2):
    for th, lv in _CITY_AREAS:
        if area_km2 >= th:
            return lv
    return "无"


def _compute_warning(z, depth, label):
    stats = _zone_depth_stats(z, depth, 3)
    zones = []
    for k, st in enumerate(stats):
        lv = _zone_level(st)
        zones.append({"zone": k + 1, "level": lv, "ratio_pct": st["ratio"],
                      "max_depth_m": st["max"], "mean_depth_m": st["mean"]})
    land = z > 0
    flooded = (depth > DEPTH_THRESH) & land
    area_km2 = round(float(flooded.sum()) * cell_area_m2(flood_terrain._get_dtm()[1]) / 1e6, 3)
    city = _city_level_by_area(area_km2)
    style = _WARN_STYLE.get(city, {"color": "#9fb3cc", "advice": "正常状态, 保持关注"})
    return {
        "scenario": label, "city_level": city, "city_rank": _WARN_RANK[city],
        "color": style["color"], "advice": style["advice"],
        "flooded_area_km2": area_km2,
        "zones": zones,
        "message": "珠江新城片区分级预警: %s" % (city if city != "无" else "无预警"),
        "published_at": _now_cn().strftime("%Y-%m-%d %H:%M:%S"),
        "thresholds": "城区: 淹没面积≥0.6/1.0/1.3/1.6km² → 蓝/黄/橙/红; 分区: 淹没占比≥3%/8%/14%/20%",
        "note": "预警等级由淹没模拟结果自动分级, 供演示。真实业务需衔接三防部门发布流程。",
    }
