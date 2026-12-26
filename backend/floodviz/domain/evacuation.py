# -*- coding: utf-8 -*-
"""避难场所筛选与 A* 避水寻路(成本感知), 孤岛识别。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
2026-12-25 审计 P1-3: _nearest_cell 越界返回 None, island_of 对其返回值判空(原先解包 None 即 500)。
"""
import heapq
import math
import numpy as np
from backend.floodviz.domain import terrain as flood_terrain
from backend.floodviz.domain.impact import hotspot_stats
from backend.floodviz.domain.terrain import PUBLIC_KEYS, _sample_grid
from backend.floodviz.core.config import DEPTH_THRESH, cell_area_m2  # 全仓唯一权威常量
from backend.floodviz.core.support import Memo as _Memo


_evac_m = _Memo(limit=64)


# ==== 避难场所 + 疏散路径(A* 避水寻路) ====
_SHELTER_KEYS = PUBLIC_KEYS


def _pick_shelters(blds, k=6):
    """避难场所: 未受淹建筑中优先公共设施(图书馆/体育/学校…), 不足补高层(竖向避难)。
    在候选中按"最远点采样"取 k 个, 保证空间分散。
    blds 必须是带 depth 字段的建筑副本(唯一调用点 _evacuation_core 已传; 缺 depth 字段视为未受淹)。"""
    dry_pub, dry_high = [], []
    for b in blds:
        if b.get("depth") is not None and b["depth"] > DEPTH_THRESH:
            continue
        if any(key in b["name"] for key in _SHELTER_KEYS):
            dry_pub.append(b)
        elif b["height_m"] >= 30:
            dry_high.append(b)
    cand = sorted(dry_pub, key=lambda b: -b["height_m"]) + \
        sorted(dry_high, key=lambda b: -b["height_m"])
    if not cand:
        return []
    picked = [cand[0]]
    while len(picked) < k and len(picked) < len(cand):
        best, best_d = None, -1.0
        for b in cand:
            if b in picked:
                continue
            dmin = min((b["lon"] - p["lon"]) ** 2 + (b["lat"] - p["lat"]) ** 2 for p in picked)
            if dmin > best_d:
                best_d, best = dmin, b
        picked.append(best)
    return [{"name": b["name"] or ("避难建筑%d" % (i + 1)),
             "lon": b["lon"], "lat": b["lat"],
             "type": "公共设施避难" if any(key in b["name"] for key in _SHELTER_KEYS) else "高层竖向避难",
             "height_m": b["height_m"]}
            for i, b in enumerate(picked)]


def _astar(blocked, start, goal, cost=None):
    """8 邻域 A*(成本感知: cost(r,c) 返回通过该格的相对代价)。
    blocked 为布尔栅格(True=不可通行)。返回栅格路径或 None。"""
    rows, cols = blocked.shape
    if blocked[start]:
        return None
    _cost = cost or (lambda r, c: 1.0)

    def h(a, b):
        dr, dc = abs(a[0] - b[0]), abs(a[1] - b[1])
        return max(dr, dc) + 0.414 * min(dr, dc)

    g = {start: 0.0}
    came = {}
    pq = [(h(start, goal), 0.0, start)]
    while pq:
        _, gs, cur = heapq.heappop(pq)
        if cur == goal:
            path = [cur]
            while cur in came:
                cur = came[cur]
                path.append(cur)
            return path[::-1]
        if gs > g.get(cur, 1e18):
            continue
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                nr, nc = cur[0] + dr, cur[1] + dc
                if not (0 <= nr < rows and 0 <= nc < cols) or blocked[nr, nc]:
                    continue
                ng = gs + (1.414 if (dr and dc) else 1.0) * _cost(nr, nc)
                if ng < g.get((nr, nc), 1e18):
                    g[(nr, nc)] = ng
                    came[(nr, nc)] = cur
                    heapq.heappush(pq, (ng + h((nr, nc), goal), ng, (nr, nc)))
    return None


def _nearest_cell(mask, r, c, max_ring=60):
    """从 (r,c) 螺旋外扩找最近的 True 格(如最近的干燥格)。起始格越界返回 None。"""
    rows, cols = mask.shape
    if not (0 <= r < rows and 0 <= c < cols):
        # 负索引会在 numpy 里回绕到对边(假命中), 正越界直接 IndexError; 两者都不是"找到了格子"
        return None
    if mask[r, c]:
        return r, c
    for ring in range(1, max_ring):
        for dr in range(-ring, ring + 1):
            for dc in (-ring, ring):
                nr, nc = r + dr, c + dc
                if 0 <= nr < rows and 0 <= nc < cols and mask[nr, nc]:
                    return nr, nc
        for dc in range(-ring + 1, ring):
            for dr in (-ring, ring):
                nr, nc = r + dr, c + dc
                if 0 <= nr < rows and 0 <= nc < cols and mask[nr, nc]:
                    return nr, nc
    return None


def _island_labels(blocked):
    """8 邻域连通域标记: 返回 (lab 栅格, sizes)。深水与河道将可通行区切成孤岛。"""
    from collections import deque
    rows, cols = blocked.shape
    lab = np.full((rows, cols), -1, dtype=np.int32)
    sizes = []
    for r0 in range(rows):
        for c0 in range(cols):
            if blocked[r0, c0] or lab[r0, c0] >= 0:
                continue
            lid = len(sizes)
            n = 0
            dq = deque([(r0, c0)])
            lab[r0, c0] = lid
            while dq:
                r, c = dq.popleft()
                n += 1
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        nr, nc = r + dr, c + dc
                        if 0 <= nr < rows and 0 <= nc < cols and lab[nr, nc] < 0 and not blocked[nr, nc]:
                            lab[nr, nc] = lid
                            dq.append((nr, nc))
            sizes.append(n)
    return lab, sizes


def _evacuation_core(return_period, max_routes=4):
    """避难场所与疏散路径核心逻辑(供端点与问答复用)。
    分层策略: 同岛避难场所(步行) → 同岛干燥高层(竖向避险) → 孤岛标记待救援。"""
    def _compute():
        d = flood_terrain._load_depth_tif(return_period)
        if d is None:
            return None
        return _evacuation_build(return_period, max_routes, d)
    return _evac_m.get_or_compute((return_period, max_routes), _compute)


def _evacuation_build(return_period, max_routes, d):
    z, transform = flood_terrain._get_dtm()
    d_land = np.where(z > 0, d, 0.0)
    # 在副本上挂临时 depth 字段: _bld_cache 是全端点共享缓存, 40 线程并发下不可就地修改
    blds = [dict(b) for b in flood_terrain._get_buildings()]
    for b in blds:
        b["depth"] = _sample_grid(d_land, transform, b["lon"], b["lat"])
    # 质心落在研究区网格之外的建筑取不到水深, 也不属于任何连通域: 既不能作避难场所,
    # 其截断后的行列索引(负数回绕/越界)还会让寻路直接崩溃
    blds = [b for b in blds if b["depth"] is not None]
    shelters = _pick_shelters(blds, 6)
    if not shelters:
        return {"return_period": return_period, "shelters": [], "routes": [], "stranded": [],
                "walk_rule": "网格 A* 成本感知寻路",
                "note": "当前情景下无干燥公共/高层建筑可作避难场所(全域高淹没)。"}
    hs = hotspot_stats((d > DEPTH_THRESH) & (z > 0), d, transform, top=max_routes)
    # 网格化: ≥0.8m 不可通行(成人涉水极限); 0.5–0.8m 高风险×6, 0.15–0.5m 涉水×3
    blocked = (d >= 0.8) | (z <= 0)
    wade = np.where(d >= 0.5, 6.0, np.where(d > 0.15, 3.0, 1.0))
    lab, _sizes = _island_labels(blocked)
    inv = ~transform
    cell_m = cell_area_m2(transform) ** 0.5

    def cell_of(lon, lat):
        c, r = inv @ (lon, lat)
        # floor 与 _sample_grid 同口径(int 向零截断会把 -0.5 变成第 0 格造成假命中)
        return int(math.floor(r)), int(math.floor(c))

    def island_of(lon, lat):
        r, c = cell_of(lon, lat)
        cell = _nearest_cell(~blocked, r, c, 40)
        if cell is None:
            return -1    # 40 格内没有可通行陆地: 不属于任何孤岛, 也不会成为任何路径的目标
        return int(lab[cell[0], cell[1]])

    sh_isl = [(sh, island_of(sh["lon"], sh["lat"])) for sh in shelters]
    # 竖向避险候选: 干燥建筑按岛分组, 每岛取最高的 8 栋(保证每个有建筑的孤岛都有候选)
    vert_by_isl = {}
    for b in sorted([b for b in blds
                     if b["depth"] is not None and b["depth"] <= 0.3],
                    key=lambda x: -x["height_m"]):
        i2 = island_of(b["lon"], b["lat"])
        lst = vert_by_isl.setdefault(i2, [])
        if len(lst) < 8:
            lst.append(b)

    routes, stranded = [], []
    for h in hs:
        sr, sc = cell_of(h["lon"], h["lat"])
        dry0 = _nearest_cell(~blocked, sr, sc, 40)
        if dry0 is None:
            stranded.append({"lon": h["lon"], "lat": h["lat"], "area_km2": h["area_km2"],
                             "reason": "易涝点完全被≥0.8m深水包围(孤岛), 建议舟艇救援或待援"})
            continue
        isl = int(lab[dry0])
        tgts = [(sh, "避难场所") for sh, i2 in sh_isl if i2 == isl] + \
               [(b, "竖向避险(就地高层)") for b in vert_by_isl.get(isl, [])]
        best = None
        for tgt, kind in tgts:
            gr, gc = cell_of(tgt["lon"], tgt["lat"])
            gc_cell = _nearest_cell(~blocked, gr, gc, 40)
            if gc_cell is None:
                continue
            path = _astar(blocked, dry0, gc_cell, cost=lambda r, c: wade[r, c])
            if not path:
                continue
            dist = sum(cell_m * (1.414 if (abs(path[i][0] - path[i + 1][0]) +
                                           abs(path[i][1] - path[i + 1][1])) == 2 else 1.0)
                       for i in range(len(path) - 1))
            score = (0 if kind == "避难场所" else 1, dist)
            if best is None or score < best[0]:
                best = (score, tgt, kind, path, dist)
        if best:
            _, tgt, kind, path, dist = best
            step = max(1, len(path) // 60)
            pts = path[::step]
            if path[-1] != pts[-1]:
                pts.append(path[-1])
            pts_t = []
            for r, c in pts:
                lon, lat = transform @ (c + 0.5, r + 0.5)
                pts_t.append([round(float(lon), 6), round(float(lat), 6)])
            routes.append({
                "from": {"lon": h["lon"], "lat": h["lat"],
                         "area_km2": h["area_km2"], "max_depth_m": h["max_depth_m"]},
                "to": {"name": tgt.get("name") or "高层建筑(竖向避险)", "type": kind,
                       "lon": tgt["lon"], "lat": tgt["lat"]},
                "distance_m": int(dist),
                "points": pts_t,
            })
        else:
            stranded.append({"lon": h["lon"], "lat": h["lat"], "area_km2": h["area_km2"],
                             "reason": "所在陆域孤岛内无干燥高层建筑, 建议舟艇救援"})
    # depth 字段只存在于副本 blds 上, 共享缓存 _get_buildings() 无需(也无法)被污染
    res = {"return_period": return_period,
           "shelters": shelters, "routes": routes, "stranded": stranded,
           "walk_rule": "网格 A* 成本感知寻路: 水深≥0.8m 不可通行(涉水极限), 0.5–0.8m 高风险(×6), 0.15–0.5m 涉水(×3)",
           "strategy": "同岛避难场所(步行优先) → 同岛干燥高层(竖向避险) → 孤岛标记待救援",
           "note": "避难场所由未受淹公共设施/高层建筑自动筛选(示例), 供应急决策演示。"}
    return res
