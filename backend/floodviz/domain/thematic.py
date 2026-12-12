# -*- coding: utf-8 -*-
"""洪涝风险专题图渲染(纯 PIL: 标题/图例/比例尺/指北针/落款)。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
"""
import io
import math
import os
import numpy as np
from backend.floodviz.core import clock as app_clock
from backend.floodviz.domain import terrain as flood_terrain
from PIL import Image, ImageDraw
from backend.floodviz.domain.terrain import _sample_grid
from backend.floodviz.core.config import CELL_LAT, DEPTH_THRESH, M_PER_DEG_LON_EQUATOR, cell_area_m2  # 全仓唯一权威常量

from backend.floodviz.paths import ROOT  # 仓库根(与 app.py 同级)


_THEME_BINS = [(DEPTH_THRESH, 0.5, "#9be3ff", "0.05–0.5"), (0.5, 1.0, "#4fc3f7", "0.5–1.0"),
               (1.0, 2.0, "#2196f3", "1.0–2.0"), (2.0, 3.0, "#0d47a1", "2.0–3.0"),
               (3.0, 99.0, "#4a148c", ">3.0")]


def _load_cjk_font(size):
    """中文字体: FLOOD_CJK_FONT 环境变量优先, 依次探测 Windows/Linux/macOS 常见路径。
    全部缺失时退回 PIL 默认字体(Docker python-slim 无中文字体会显示豆腐块,
    Dockerfile 已加 fonts-wqy-microhei; 也可挂载字体并设 FLOOD_CJK_FONT)。"""
    from PIL import ImageFont
    cands = []
    if os.environ.get("FLOOD_CJK_FONT"):
        cands.append(os.environ["FLOOD_CJK_FONT"])
    cands += [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf",
              r"C:\Windows\Fonts\simsun.ttc",
              "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
              "/System/Library/Fonts/PingFang.ttc",
              "/System/Library/Fonts/STHeiti Light.ttc"]
    for fp in cands:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


_HAZ_BINS = [(DEPTH_THRESH, 0.5, "#fff59d", "Ⅰ级·低危 (<0.5m)"),
             (0.5, 1.0, "#ffb74d", "Ⅱ级·中危 (0.5-1m)"),
             (1.0, 2.0, "#fb8c00", "Ⅲ级·高危 (1-2m)"),
             (2.0, 1e9, "#c62828", "Ⅳ级·极重 (>2m)")]


def _theme_product_layers(d, z, transform, product):
    """产品着色: 把各产品的淹没掩膜写入 flood_rgb, 返回图例数据。
    (extent 淹没分级 / hazard 危险分级 / facilities 设施情境底色)"""
    rows, cols = d.shape
    flood_rgb = np.zeros((rows, cols, 3), dtype="uint8")
    flood_any = np.zeros((rows, cols), dtype=bool)
    legend_items = []          # [(color, label)]
    haz_counts = []
    fac_flooded = []           # 受淹公共设施(质口水深>阈值)

    def _rgb(m, col):
        r8, g8, b8 = int(col[1:3], 16), int(col[3:5], 16), int(col[5:7], 16)
        flood_rgb[m] = (r8, g8, b8)

    if product == "hazard":
        for lo, hi, col, lbl in _HAZ_BINS:
            m = (d > lo) & (d <= hi) & (z > 0)
            _rgb(m, col)
            flood_any |= m
            legend_items.append((col, lbl))
            haz_counts.append(int(m.sum()))
    elif product == "facilities":
        m = (d > DEPTH_THRESH) & (z > 0)     # 情境底色: 陆域淹没淡蓝
        flood_rgb[m] = (185, 222, 248)
        flood_any |= m
        for b in flood_terrain._get_buildings():
            if b["btype"] != "公共":
                continue
            dv = _sample_grid(d, transform, b["lon"], b["lat"])
            if dv is not None and dv > DEPTH_THRESH:
                fac_flooded.append({"name": b["name"] or "公共设施",
                                    "lon": b["lon"], "lat": b["lat"],
                                    "height_m": b["height_m"], "depth_m": round(dv, 2)})
        fac_flooded.sort(key=lambda x: -x["depth_m"])
        legend_items = [("#e53935", "受淹公共设施 (%d 栋)" % len(fac_flooded)),
                        ("#43a047", "未受淹公共设施"),
                        ("#b9def8", "陆域淹没范围(情境)")]
    else:  # extent(默认): 淹没水深分级(与落款"仅陆域"口径一致, 排除常年河道)
        for lo, hi, col, lbl in _THEME_BINS:
            m = (d > lo) & (d <= hi) & (z > 0)
            _rgb(m, col)
            flood_any |= m
            legend_items.append((col, lbl))
    return flood_rgb, flood_any, legend_items, haz_counts, fac_flooded


def _theme_hillshade(z, mw, mh):
    """低分辨率平滑地形晕渲(明暗突出淹没层)。"""
    zmax = max(1.0, float(np.nanmax(z)))
    z_small = np.array(Image.fromarray(
        np.clip((z / zmax * 255), 0, 255).astype("uint8"), "L"
    ).resize((72, 72), Image.BILINEAR)).astype("float32") / 255.0 * zmax
    gz = np.gradient(z_small)
    shade_small = np.clip(0.80 + 9.0 * (gz[0] + gz[1]), 0.62, 1.0)
    return Image.fromarray((shade_small * 255).astype("uint8"), "L").resize((mw, mh), Image.BILINEAR).convert("RGB")


def _theme_blend(img, shade_img, flood_rgb, mw, mh, map_l, map_t):
    """淹没着色与地形晕渲合成: 有淹没以淹没色为主(留 15% 地形明暗), 其余为晕渲底色。
    numpy 向量化(2026-10 审计 BE-09/对标§四18; 原逐像素 Python 双循环 85.5 万格/次)。"""
    fl = np.asarray(Image.fromarray(flood_rgb, "RGB").resize((mw, mh), Image.NEAREST),
                    dtype=np.float32)
    sr = np.asarray(shade_img, dtype=np.float32)[..., 0] / 255.0   # 原实现取晕渲 R 通道明暗
    wet = fl.any(axis=2)
    dry = sr[..., None] * 0.30 + np.array([226.0, 233.0, 240.0], dtype=np.float32) * 0.70
    wetv = fl * (0.85 + 0.15 * sr[..., None])
    out = np.where(wet[..., None], wetv, dry).astype("uint8")
    img.paste(Image.fromarray(out, "RGB"), (map_l, map_t))


def _theme_grid_and_frame(draw, map_l, map_t, map_r, map_b, mw, mh):
    """外框 + 3×3 分区虚线网格。"""
    draw.rectangle([map_l, map_t, map_r, map_b], outline="#37474f", width=2)
    for i in (1, 2):
        gx = map_l + int(mw * i / 3)
        for yy in range(map_t, map_b, 7):
            draw.line([(gx, yy), (gx, min(yy + 4, map_b))], fill="#607d8b", width=1)
        gy = map_t + int(mh * i / 3)
        for xx in range(map_l, map_r, 7):
            draw.line([(xx, gy), (min(xx + 4, map_r), gy)], fill="#607d8b", width=1)


def _theme_decorate(draw, map_l, map_t, map_r, map_b, mw, mh, product, return_period,
                    title, west, north, east, south, transform, fac_flooded):
    """标题块/落款/指北针/比例尺/facilities 设施点位(f_prod 专用)。"""
    f_title = _load_cjk_font(26)
    f_med = _load_cjk_font(15)
    f_sm = _load_cjk_font(12)
    ttl = title or {"extent": "珠江新城 %d 年一遇暴雨洪涝风险专题图" % return_period,
                    "facilities": "珠江新城 %d 年一遇暴雨·受影响关键设施图" % return_period,
                    "hazard": "珠江新城 %d 年一遇暴雨·洪涝危险分级图" % return_period}[product]
    draw.text((map_l, 40), ttl, font=f_title, fill="#102a43")
    draw.text((map_l, 14), "C2132 · 洪涝可视化（vibe）· 三维城市降雨洪涝可视化表达", font=f_med, fill="#486581")
    # 制图时间用情景结果文件的生成时间(而非请求时刻), 缓存字节流才稳定; 显式北京时间, 不随宿主机时区漂移
    gen_at = app_clock.file_mtime_text(
        os.path.join(ROOT, "flood_out", "flood_depth_%dy.tif" % return_period))
    draw.text((map_l, map_b + 16), "制图: 浴缸法体积注水反演(仅陆域, 排除珠江河道) · 数据: 情景模拟结果, 仅供演示 · 结果生成: " + gen_at,
              font=f_sm, fill="#627d98")
    draw.text((map_l, map_b + 38), "坐标系: WGS84 经纬度 · 分区: 3×3 网格 · 深色为珠江河道掩膜区", font=f_sm, fill="#9fb3c8")
    # 指北针
    nx, ny = map_r - 40, map_t + 56
    draw.polygon([(nx, ny - 34), (nx - 9, ny + 8), (nx, ny - 2)], fill="#263238")
    draw.polygon([(nx, ny - 34), (nx + 9, ny + 8), (nx, ny - 2)], fill="#b0bec5")
    draw.text((nx - 6, ny + 12), "N", font=f_med, fill="#263238")
    # 比例尺: 按画布坐标换算(数据区被 resize 到 mw×mh, 旧版用原始栅格像元算短了 7.7 倍);
    # 图幅纵向按纬度比例略有压缩, 故标注"横向"
    sx0, sy = map_l + 24, map_b - 34
    km_per_px = ((east - west) * M_PER_DEG_LON_EQUATOR * math.cos(math.radians(CELL_LAT))
                 / mw / 1000.0)
    sb_px = max(20, int(1.0 / km_per_px))     # 1 km 对应的画布像素
    draw.line([(sx0, sy), (sx0 + sb_px, sy)], fill="#263238", width=5)
    draw.line([(sx0, sy - 6), (sx0, sy + 6)], fill="#263238", width=3)
    draw.line([(sx0 + sb_px, sy - 6), (sx0 + sb_px, sy + 6)], fill="#263238", width=3)
    draw.text((sx0 + sb_px // 2 - 26, sy - 30), "1 km (横向)", font=f_med, fill="#263238")
    # facilities 产品: 公共设施点位(红=受淹, 绿=未受淹)
    if product == "facilities":
        for b in flood_terrain._get_buildings():
            if b["btype"] != "公共":
                continue
            fx = map_l + int((b["lon"] - west) / (east - west) * mw)
            fy = map_t + int((north - b["lat"]) / (north - south) * mh)
            wet = any(f["lon"] == b["lon"] and f["lat"] == b["lat"] for f in fac_flooded)
            col = "#e53935" if wet else "#43a047"
            draw.ellipse([fx - 7, fy - 7, fx + 7, fy + 7], fill=col,
                         outline="#ffffff", width=2)
        for f in fac_flooded[:5]:
            fx = map_l + int((f["lon"] - west) / (east - west) * mw)
            fy = map_t + int((north - f["lat"]) / (north - south) * mh)
            draw.text((fx + 10, fy - 8), f["name"], font=f_sm, fill="#b71c1c")


def _theme_legend(draw, lx, map_t, product, legend_items, haz_counts, fac_flooded,
                  transform, f_med, f_sm):
    """右侧图例栏(含 hazard 分级统计 / facilities Top5)。"""
    if product == "extent":
        draw.text((lx, map_t + 4), "淹没水深 (m)", font=f_med, fill="#102a43")
    elif product == "hazard":
        draw.text((lx, map_t + 4), "危险分级 (陆域水深)", font=f_med, fill="#102a43")
    else:
        draw.text((lx, map_t + 4), "公共设施影响", font=f_med, fill="#102a43")
    yy = map_t + 40
    for col, lbl in legend_items:
        draw.rectangle([lx, yy, lx + 34, yy + 22], fill=col, outline="#78909c")
        draw.text((lx + 44, yy + 3), lbl, font=f_med, fill="#334e68")
        yy += 36
    yy += 14
    if product == "hazard":
        draw.text((lx, yy), "分级像元数 / 面积估算", font=f_sm, fill="#627d98")
        yy += 22
        cell_km2 = cell_area_m2(transform) / 1e6
        for (_col, lbl), cnt in zip(legend_items, haz_counts, strict=False):
            draw.text((lx, yy), "%s: %d 格 ≈ %.3f km²" % (lbl.split("·")[0], cnt,
                      cnt * cell_km2),
                      font=f_sm, fill="#334e68")
            yy += 20
        yy += 6
    if product == "facilities":
        draw.text((lx, yy), "受淹设施 Top5 (质口水深)", font=f_sm, fill="#627d98")
        yy += 22
        for f in fac_flooded[:5]:
            nm = f["name"] if len(f["name"]) <= 12 else f["name"][:11] + "…"
            draw.text((lx, yy), "%s  %.2fm" % (nm, f["depth_m"]), font=f_sm, fill="#334e68")
            yy += 20
        yy += 6
    draw.text((lx, yy), "底图: DTM 地形晕渲", font=f_sm, fill="#627d98")
    yy += 24
    draw.text((lx, yy), "虚线: 3×3 分区", font=f_sm, fill="#627d98")


def _theme_map_png(return_period, title, product, d, z, transform):
    """渲染专题图 PNG 字节流(三种产品共用制图模板)。"""
    rows, cols = d.shape
    west = transform.c
    north = transform.f
    east = west + transform.a * cols
    south = north + transform.e * rows
    W, H = 1430, 1000
    MAP_L, MAP_T, MAP_R, MAP_B = 70, 110, 1180, 880
    mw, mh = MAP_R - MAP_L, MAP_B - MAP_T
    img = Image.new("RGB", (W, H), "#f5f7fa")
    draw = ImageDraw.Draw(img)
    flood_rgb, _flood_any, legend_items, haz_counts, fac_flooded = _theme_product_layers(
        d, z, transform, product)
    shade_img = _theme_hillshade(z, mw, mh)
    _theme_blend(img, shade_img, flood_rgb, mw, mh, MAP_L, MAP_T)
    _theme_grid_and_frame(draw, MAP_L, MAP_T, MAP_R, MAP_B, mw, mh)
    f_med = _load_cjk_font(15)
    f_sm = _load_cjk_font(12)
    _theme_decorate(draw, MAP_L, MAP_T, MAP_R, MAP_B, mw, mh, product, return_period,
                    title, west, north, east, south, transform, fac_flooded)
    _theme_legend(draw, MAP_R + 36, MAP_T, product, legend_items, haz_counts,
                  fac_flooded, transform, f_med, f_sm)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
