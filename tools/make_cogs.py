# -*- coding: utf-8 -*-
"""
make_cogs.py — 水深栅格转 COG(云优化 GeoTIFF, 对标§四8 互操作)。

对 flood_out/flood_depth_{T}y.tif 重写为 COG(内建金字塔 + 128×128 分块),
供 QGIS/ArcGIS/GDAL 经 HTTP 直读(/api/cog/{T} 端点), 亦为未来瓦片化/COG-baseline
的资产底座。运行: python tools/make_cogs.py(依赖已生成的 flood_depth tif)。

产物形态如实核验: 能否得到真正的 COG 布局取决于 rasterio/GDAL 版本 —— 实测
rasterio 1.5.1 的 shutil.copy(driver="COG") 写出的仍是普通 GTiff(没有 LAYOUT=COG 标记)。
本脚本写完后读回产物并打印实际布局, 不把"分块+金字塔的 GTiff"报告成 COG;
需要严格 COG 时请改用 gdal_translate -of COG。
退出码: 0 = 至少转换出一个文件; 1 = 没有任何源栅格可转换。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前)

import rasterio
import rasterio.shutil   # CreateCopy 路径(COG 驱动只支持复制创建, 不支持直接 Create)
from backend.floodviz.core.config import RETURNS   # 重现期唯一权威列表

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT, "flood_out")
DST_DIR = os.path.join(ROOT, "flood_out", "cog")
OVERVIEWS = [2, 4, 8]


def describe_raster(path):
    """读回产物: 驱动/分块/金字塔/COG 布局标记(LAYOUT 为空说明不是 COG 布局)。"""
    with rasterio.open(path) as dataset:
        return {"driver": dataset.driver,
                "tiled": bool(dataset.profile.get("tiled")),
                "overviews": list(dataset.overviews(1)),
                "layout": dataset.tags(1, ns="IMAGE_STRUCTURE").get("LAYOUT")}


def cogify(src_path, dst_path):
    """单文件转 COG: 读源 → 写临时 GTiff → build overviews → 以 COG 驱动重写。
    返回产物形态描述; 临时文件无论成败都会清理(旧版只在成功路径上删除)。"""
    with rasterio.open(src_path) as src:
        profile = src.profile.copy()
        data = src.read()
    tmp = dst_path + ".tmp.tif"
    try:
        profile.update(driver="GTiff", tiled=True, blockxsize=128, blockysize=128,
                       compress="deflate")
        with rasterio.open(tmp, "w", **profile) as dst:
            dst.write(data)
            dst.build_overviews(OVERVIEWS, rasterio.enums.Resampling.nearest)
            dst.update_tags(ns="rio_overview", resampling="nearest")
        with rasterio.open(tmp) as src:
            rasterio.shutil.copy(src, dst_path, driver="COG",
                                 compress="deflate", overviews="auto",
                                 blocksize=128, overview_resampling="nearest")
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return describe_raster(dst_path)


def main():
    """返回退出码: 0 = 至少转换出一个文件; 1 = 没有任何源栅格可转换。"""
    os.makedirs(DST_DIR, exist_ok=True)
    converted = 0
    for T in RETURNS:
        src = os.path.join(SRC_DIR, "flood_depth_%dy.tif" % T)
        dst = os.path.join(DST_DIR, "flood_depth_%dy_cog.tif" % T)
        if not os.path.exists(src):
            print("MISS", src)
            continue
        info = cogify(src, dst)
        converted += 1
        real_cog = info["driver"] == "COG" or bool(info["layout"])
        print("%s -> %s  %.1f KB  金字塔=%s 布局=%s" % (
            "COG" if real_cog else "GTiff", dst, os.path.getsize(dst) / 1024, info["overviews"],
            "COG" if real_cog else "GTiff(分块+内建金字塔, 非 COG)"))
        if not real_cog:
            print("  注意: 当前 rasterio(%s) 未能产出 COG 布局; 产物是可经 HTTP 直读的分块 GTiff, "
                  "需要严格 COG 时请用 gdal_translate -of COG。" % rasterio.__version__)
    print("done: %d 个文件" % converted)
    return 0 if converted else 1


if __name__ == "__main__":
    sys.exit(main())
