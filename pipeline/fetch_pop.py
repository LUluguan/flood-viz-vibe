# -*- coding: utf-8 -*-
"""
fetch_pop.py — 下载研究区 WorldPop 人口格网并重采样到 DTM 网格, 供 /api/impact 统计受影响人口。

数据: WorldPop Global 2000-2020 · 2020 · CHN · 100m (CC-BY 4.0, 免费公开)
      https://data.worldpop.org/GIS/Population/Global_2000_2020/2020/CHN/chn_ppp_2020.tif
注意: 该服务器(实测)不支持 HTTP Range 请求, 无法远程窗口读取——本脚本需先完整下载
      全国文件(约4.6GB)再裁剪; 在有快速网络/代理的环境运行。格网缺失时 /api/impact
      自动退化为「天河区七普人口密度均摊估算」口径(app.py POP_DENSITY), 功能不中断。
用法: python fetch_pop.py   →  产出 dem/study_pop.tif(与 study_dtm.tif 同网格, 单位:人/像元)
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # pipeline/ 子目录: 仓库根入 path(共享模块 pipeline_config/proj_fix/...)
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前)
import numpy as np
import rasterio
from rasterio.windows import from_bounds
from rasterio.warp import reproject, Resampling

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # pipeline/ 子目录 -> 仓库根
from backend.floodviz.core.config import M_PER_DEG_LON_EQUATOR, M_PER_DEG_LAT   # 面积换算唯一权威
POP_URL = ("https://data.worldpop.org/GIS/Population/Global_2000_2020/2020/CHN/"
           "chn_ppp_2020.tif")
OUT = os.path.join(ROOT, "dem", "study_pop.tif")
DTM = os.path.join(ROOT, "dem", "study_dtm.tif")
# 略大于研究区(113.30-113.34 / 23.09-23.13), 防边缘缺
BBOX = (113.28, 23.07, 113.36, 23.15)


def pixel_area_by_row(transform, rows):
    """逐行像元实地面积(m²): 经度方向按该行纬度收缩(换算口径同 pipeline_config.cell_area_m2)。"""
    lats = transform.f + (np.arange(rows) + 0.5) * transform.e
    return (abs(transform.a) * M_PER_DEG_LON_EQUATOR * np.cos(np.radians(lats))
            * abs(transform.e) * M_PER_DEG_LAT)


def resample_population(pop, pop_transform, pop_crs, dst_transform, dst_crs, dst_shape):
    """把"人/像元"人口格网重采样到目标网格, 并保持总人口不变。

    双线性插值保持的是像元值而不是总量: 100m 源 → 1 角秒目标时像元数约为源的 9 倍,
    直接重采样会把人口合计放大同一倍数(/api/impact 的受影响人口随之虚高)。
    做法: 先除以源像元面积换成密度(人/m²), 重采样密度, 再乘回目标像元面积(逐行)。"""
    src_density = (pop / pixel_area_by_row(pop_transform, pop.shape[0])[:, None]).astype("float32")
    density = np.zeros(dst_shape, dtype="float32")
    reproject(src_density, density, src_transform=pop_transform, src_crs=pop_crs,
              dst_transform=dst_transform, dst_crs=dst_crs,
              resampling=Resampling.bilinear)
    out = density * pixel_area_by_row(dst_transform, dst_shape[0])[:, None].astype("float32")
    out[~np.isfinite(out)] = 0.0
    return out.astype("float32")


def main():
    with rasterio.open(DTM) as dtm_src:
        dtm = dtm_src.read(1)
        dst_transform = dtm_src.transform
        dst_crs = dtm_src.crs
        dst_shape = dtm.shape
    os.makedirs(os.path.dirname(OUT), exist_ok=True)

    env = dict(GDAL_HTTP_MAX_RETRY="5", GDAL_HTTP_RETRY_DELAY="2",
               GDAL_HTTP_TIMEOUT="60", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif")
    with rasterio.Env(**env):
        print("远程窗口读取 WorldPop CHN 2020 (100m) ...")
        with rasterio.open(POP_URL) as src:
            print("  src:", src.width, "x", src.height, src.res, src.crs)
            w = from_bounds(*BBOX, src.transform)
            pop = src.read(1, window=w)
            pop_tr = src.window_transform(w)
            nod, pop_crs = src.nodata, src.crs     # 数据集关闭后不能再取 src.* 属性
    pop = pop.astype("float32")
    if nod is not None:
        pop[pop == nod] = 0.0
    pop[~np.isfinite(pop)] = 0.0
    print("  窗口", pop.shape, "人口合计=%.0f" % pop.sum())

    # 重采样(双线性, 总量守恒)到 DTM 网格
    dst = resample_population(pop, pop_tr, pop_crs, dst_transform, dst_crs, dst_shape)
    with rasterio.open(OUT, "w", driver="GTiff", height=dst_shape[0],
                       width=dst_shape[1], count=1, dtype="float32",
                       crs=dst_crs, transform=dst_transform, nodata=-1.0) as out:
        out.write(dst, 1)
    print("saved ->", OUT, " 研究区网格人口合计=%.0f" % dst.sum())


if __name__ == "__main__":
    main()
