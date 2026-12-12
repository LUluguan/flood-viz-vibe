# -*- coding: utf-8 -*-
"""
realevent_beijiang.py — 真实洪涝事件通用管线(多事件): 下载卫星影像 → 5波段 → UNet → 水位反演 → 导出。

事件配置在 realevent_events.json(英德 2022-06 / 梅州 2024-06), 产物写入
realevent_out/<event_id>/ 并注册到 realevent_out/events.json(供 /api/realevent 多事件接口)。

用法:
  python realevent_beijiang.py                      # 默认 yingde
  python realevent_beijiang.py --event meizhou
  python realevent_beijiang.py --event yingde --skip-download   # 用已缓存数据重跑推理
  python realevent_beijiang.py --event meizhou --download-only  # 只下载缓存
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # pipeline/ 子目录: 仓库根入 path(共享模块 pipeline_config/proj_fix/...)
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前)
import json
import argparse
import numpy as np
import rasterio
from rasterio.enums import Resampling
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # pipeline/ 子目录 -> 仓库根
from backend.floodviz.ml import satellite as sat_data
from backend.floodviz.ml import apply as unet_apply
from backend.floodviz.ml import change as sar_change
from backend.floodviz.core.render import colorize_depth

OUTBASE = os.path.join(ROOT, "realevent_out")
EVENTS_JSON = os.path.join(ROOT, "realevent_events.json")
EPSG = 32649
RES = 10.0
S2_BANDS = ["B02", "B03", "B04", "B08", "SCL"]
SIZE = 128
THR = 0.5

_LAST_DT = None


_ITEM_CACHE = {}   # (collection, dt) -> 选定的 item: 保证同一时相的 5 个波段取自同一景(同轨同帧)


def get_asset(collection, bbox, dt, asset):
    """检索覆盖 bbox 中心点的 item 并返回签名后的 asset URL。
    关键: 同一 (collection, dt) 的所有波段复用同一 item —— 旧实现逐波段各检索一次,
    可能取到不同轨道/不同天的景, 5 波段错位且元数据只报最后一景。"""
    ck = (collection, dt)
    if ck in _ITEM_CACHE:
        best = _ITEM_CACHE[ck]
    else:
        items = sat_data.stac_search(collection, bbox, dt, limit=6)
        cx = (bbox[0] + bbox[2]) / 2
        cy = (bbox[1] + bbox[3]) / 2
        best = None
        for f in items:
            bb = f.get("bbox")
            if bb and len(bb) == 4 and bb[0] <= cx <= bb[2] and bb[1] <= cy <= bb[3]:
                best = f
                break
        if best is None:
            raise RuntimeError("collection=%s dt=%s 无覆盖 BBOX 中心的 item" % (collection, dt))
        _ITEM_CACHE[ck] = best
    global _LAST_DT
    _LAST_DT = best["properties"].get("datetime", "")[:10]
    return sat_data.sign_url(best["assets"][asset]["href"])


def read_band(collection, bbox, dt, asset, epsg, w, h, resampling=None):
    href = get_asset(collection, bbox, dt, asset)
    return sat_data.read_window(href, bbox, epsg, w, h, resampling=resampling)


def cloud_frac(scl):
    """SCL 云污染占比: 云影(3)+中云(8)+高云(9)+卷云(10)。4/5/6 为晴空(植被/非植被/水)。"""
    valid = np.isfinite(scl)
    if not valid.any():
        return 1.0
    return float((np.isin(scl, (3, 8, 9, 10)) & valid).sum() / valid.sum())


def depth_rgba(depth):
    """共享 RGB 色带，保留事件图的有限值/阈值 alpha=200 契约。"""
    depth = np.asarray(depth, dtype="float32")
    finite = np.isfinite(depth)
    # 先清理 NaN/inf，既避免共享色带 astype 告警，也避免 +inf 被着色。
    return colorize_depth(np.where(finite, depth, 0.0), land=finite)


def truecolor_rgb(b04, b03, b02, pct=98):
    arr = np.stack([b04, b03, b02], axis=2).astype("float32")
    vmax = np.nanpercentile(arr, pct)
    rgb = np.clip(arr / max(vmax, 1e-6), 0, 1)
    rgb[~np.isfinite(rgb)] = 0
    return (rgb * 255).astype(np.uint8)


def register_event(ev_id, name, outdir):
    """把事件注册到 realevent_out/events.json(供 /api/realevent 多事件接口)。"""
    reg_p = os.path.join(OUTBASE, "events.json")
    # 只有"尚无注册表"才按新建处理; 已有文件读不出/解析失败必须报错停下 ——
    # 吞掉异常会把它重写成只剩当前事件, 其余已注册事件全部丢失。
    if os.path.exists(reg_p):
        with open(reg_p, encoding="utf-8") as f:
            reg = json.load(f)
    else:
        reg = {"default": ev_id, "events": []}
    if not isinstance(reg, dict) or not isinstance(reg.get("events"), list):
        raise ValueError("事件注册表结构非法(须为含 events 数组的对象): %s" % reg_p)
    entry = {"id": ev_id, "name": name, "dir": os.path.basename(os.path.normpath(outdir))}
    reg["events"] = [e for e in reg["events"] if e["id"] != ev_id] + [entry]
    if not reg.get("default"):
        reg["default"] = ev_id
    tmp = reg_p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, reg_p)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--event", default="yingde", help="事件 id, 见 realevent_events.json")
    ap.add_argument("--skip-download", action="store_true", help="用已缓存 _cache.npz 重跑推理")
    ap.add_argument("--download-only", action="store_true", help="只下载缓存, 不做推理导出")
    args = ap.parse_args()

    with open(EVENTS_JSON, encoding="utf-8") as f:
        all_events = json.load(f)
    ev_cfg = all_events.get(args.event)
    if not ev_cfg:
        raise SystemExit("未知事件 %s, 可选: %s" % (args.event, ", ".join(all_events.keys())))

    BBOX = ev_cfg["bbox"]
    dem_url = ("https://copernicus-dem-30m.s3.eu-central-1.amazonaws.com/"
               "Copernicus_DSM_COG_10_%(t)s/Copernicus_DSM_COG_10_%(t)s.tif" % {"t": ev_cfg["dem_tile"]})

    outdir = os.path.join(OUTBASE, args.event)
    os.makedirs(outdir, exist_ok=True)
    w, h, dst_tf = sat_data.lonlat_bbox_to_grid(BBOX, EPSG, RES)
    print("事件[%s] %s\n网格 %dx%d @%.0fm EPSG:%d" %
          (args.event, ev_cfg["name"], w, h, RES, EPSG))

    cache = os.path.join(outdir, "_cache.npz")
    if args.skip_download and os.path.exists(cache):
        print("载入缓存 _cache.npz ...")
        with np.load(cache) as z:
            vv_flood, vv_base, dem = z["vv_flood"], z["vv_base"], z["dem"]
            s2 = {"B02": z["s2_B02"], "B03": z["s2_B03"], "B04": z["s2_B04"],
                  "B08": z["s2_B08"], "SCL": z["s2_SCL"]}
            opt_date = str(z["opt_date"][0]) if "opt_date" in z else ev_cfg["s2_dt"][:10]
        cf = cloud_frac(s2["SCL"])
        print("窗口云量 %.1f%%" % (100 * cf))
    else:
        # ---- DEM(最先下载: 静态 URL, 失败早退且不浪费卫星数据下载) ----
        print("下载 GLO-30 DEM(%s)..." % ev_cfg["dem_tile"])
        dem = sat_data.read_window(dem_url, BBOX, EPSG, w, h)

        # ---- S1 RTC VV: 洪水中 + 灾前基线(同轨) ----
        print("下载 S1 RTC VV 洪水中(%s)..." % ev_cfg["flow_dt"][:10])
        vv_flood = read_band("sentinel-1-rtc", BBOX, ev_cfg["flow_dt"], "vv", EPSG, w, h)
        print("下载 S1 RTC VV 灾前(%s)..." % ev_cfg["base_dt"][:10])
        vv_base = read_band("sentinel-1-rtc", BBOX, ev_cfg["base_dt"], "vv", EPSG, w, h)

        # ---- S2 光学(带云量回退); SCL 为分类波段必须 NEAREST, 否则云占比被插值稀释 ----
        print("下载 S2 光学(%s)..." % ev_cfg["s2_dt"][:10])
        s2 = {}
        for b in S2_BANDS:
            rs = Resampling.nearest if b == "SCL" else None
            s2[b] = read_band("sentinel-2-l2a", BBOX, ev_cfg["s2_dt"], b, EPSG, w, h, resampling=rs)
        cf = cloud_frac(s2["SCL"])
        print("窗口云量 %.1f%%" % (100 * cf))
        if cf > 0.30:
            print("  云量过高 -> 回退 %s" % ev_cfg["s2_fallback_dt"][:10])
            s2 = {}
            for b in S2_BANDS:
                rs = Resampling.nearest if b == "SCL" else None
                s2[b] = read_band("sentinel-2-l2a", BBOX, ev_cfg["s2_fallback_dt"], b, EPSG, w, h, resampling=rs)
            cf = cloud_frac(s2["SCL"])
            print("  回退后云量 %.1f%%" % (100 * cf))

        opt_date = _LAST_DT or ev_cfg["s2_dt"][:10]
        np.savez(cache, vv_flood=vv_flood, vv_base=vv_base,
                 s2_B02=s2["B02"], s2_B03=s2["B03"], s2_B04=s2["B04"],
                 s2_B08=s2["B08"], s2_SCL=s2["SCL"], dem=dem,
                 opt_date=np.array([opt_date]))
        print("已缓存下载数据 ->", cache)

    if args.download_only:
        print("download-only 完成。")
        return

    # ---- 5波段堆栈 + UNet(与 /api/predict 同一 predict_mask/auto 归一化路径) ----
    print("构建5波段堆栈 + UNet 推理 (thr=%.1f)..." % THR)
    stack = np.stack([s2["B02"], s2["B03"], s2["B04"], s2["B08"], vv_flood], axis=2)
    mask = unet_apply.predict_mask(stack, SIZE, thr=THR)                 # (128,128)
    print("UNet 掩膜水体占比=%.2f%% (thr=%.1f)" % (100 * (mask > 0).mean(), THR))
    mask_full = np.array(Image.fromarray(mask, "L").resize((w, h), Image.NEAREST)) > 0

    # ---- 水位反演 ----
    W_level, depth = unet_apply.invert_depth(mask_full, dem)
    dep = depth.copy()
    dep[~mask_full] = np.nan
    flooded_km2 = float(mask_full.sum() * RES * RES / 1e6)
    mean_dep = float(np.nanmean(dep))
    max_dep = float(np.nanmax(dep))
    print("反演水位 W=%.2f m  淹没面积=%.2f km²  平均水深=%.2f m  最大水深=%.2f m"
          % (W_level, flooded_km2, mean_dep, max_dep))

    # ---- 验证 1: 单期 SAR 暗像元(水)与 UNet 掩膜一致 ----
    vv_dark = (vv_flood < 0.06) & np.isfinite(vv_flood)         # 水在 VV 为低回波
    vv_dark_base = (vv_base < 0.06) & np.isfinite(vv_base)      # 灾前水面(供灾前/灾中对比)
    inter = (vv_dark & mask_full).sum()
    union = (vv_dark | mask_full).sum()
    sar_iou = inter / max(1, union)
    # ---- 验证 2: 水体特征分离度(掩膜内外 SAR/NIR/DEM 差异) ----
    sig_sar = float(np.nanmedian(vv_flood[mask_full]) - np.nanmedian(vv_flood[~mask_full]))
    sig_nir = float(np.nanmedian(s2["B08"][mask_full]) - np.nanmedian(s2["B08"][~mask_full]))
    sig_dem = float(np.nanmedian(dem[mask_full]) - np.nanmedian(dem[~mask_full]))
    print("UNet vs SAR暗像元 IoU=%.3f  特征分离: SAR=%.3f NIR=%+.0f DEM=%+.1fm" %
          (sar_iou, sig_sar, sig_nir, sig_dem))

    # ---- 验证 3(辅助): 双时相 SAR 变化(洪水中 vs 灾前, 新增水面) ----
    change = sar_change.change_mask(vv_flood, vv_base)

    # ---- 淹没范围包络(供前端水面) ----
    flood_bbox = None
    if mask_full.any():
        ys, xs = np.where(mask_full)
        x0, y0 = rasterio.transform.xy(dst_tf, ys.min(), xs.min(), offset="center")
        x1, y1 = rasterio.transform.xy(dst_tf, ys.max(), xs.max(), offset="center")
        lons, lats = rasterio.warp.transform(rasterio.crs.CRS.from_epsg(EPSG),
                                             rasterio.crs.CRS.from_epsg(4326),
                                             [x0, x1], [y0, y1])
        flood_bbox = [float(min(lons)), float(min(lats)),
                      float(max(lons)), float(max(lats))]

    # ---- 导出 ----
    Image.fromarray(truecolor_rgb(s2["B04"], s2["B03"], s2["B02"])).save(
        os.path.join(outdir, "truecolor.png"))
    Image.fromarray((mask_full * 255).astype("uint8"), "L").save(
        os.path.join(outdir, "flood_mask.png"))
    Image.fromarray(depth_rgba(depth), "RGBA").save(os.path.join(outdir, "depth.png"))
    Image.fromarray((vv_dark * 255).astype("uint8"), "L").save(
        os.path.join(outdir, "sar_water.png"))
    Image.fromarray((vv_dark_base * 255).astype("uint8"), "L").save(
        os.path.join(outdir, "sar_base_water.png"))
    Image.fromarray((change * 255).astype("uint8"), "L").save(
        os.path.join(outdir, "sar_change.png"))
    with rasterio.open(os.path.join(outdir, "depth.tif"), "w", driver="GTiff",
                       height=depth.shape[0], width=depth.shape[1], count=1,
                       dtype="float32", crs="EPSG:%d" % EPSG,
                       transform=dst_tf, nodata=-9999.0) as dst:
        dst.write(np.where(np.isfinite(depth), depth, -9999.0).astype("float32"), 1)

    reliability = "高" if sar_iou > 0.5 else ("中" if sar_iou > 0.15 else "低")
    ev = {
        "event": ev_cfg["name"],
        "flood_image": ev_cfg["flow_label"],
        "baseline_image": ev_cfg["base_label"],
        "optical_image": "Sentinel-2 L2A %s" % opt_date,
        "method": ("UNet(5波段: S2 B2/B3/B4/B8 + S1 RTC VV) 水体提取(prob>%.1f) "
                   "→ 边界水位反演 W=median(DEM[边界])") % THR,
        "validation": ("单期SAR暗像元一致 IoU=%.3f; 水体特征分离(掩膜内-外): "
                       "SAR=%.3f NIR=%+.0f DEM=%+.1fm") % (sar_iou, sig_sar, sig_nir, sig_dem),
        "bbox": BBOX, "epsg": EPSG, "grid_px": RES, "size": SIZE,
        "water_level_m": round(W_level, 2), "flooded_area_km2": round(flooded_km2, 3),
        "mean_depth_m": round(mean_dep, 2), "max_depth_m": round(max_dep, 2),
        "unet_sar_iou": round(sar_iou, 3), "cloud_pct": round(100 * cf, 1),
        "reliability": reliability, "flood_bbox": flood_bbox,
        "assets": {"truecolor": "truecolor.png", "mask": "flood_mask.png",
                   "depth": "depth.png", "sar_water": "sar_water.png",
                   "sar_base_water": "sar_base_water.png", "sar_change": "sar_change.png"},
    }
    with open(os.path.join(outdir, "realevent.json"), "w", encoding="utf-8") as f:
        json.dump(ev, f, ensure_ascii=False, indent=2)
    register_event(args.event, ev_cfg["name"], outdir)
    print("导出完成 ->", outdir, "| 可靠性:", reliability)


if __name__ == "__main__":
    main()
