# -*- coding: utf-8 -*-
"""
prep_return_period.py — 重现期降雨分析 (P0a)

数据: precip_tif/precip_YYYY.tif (12 波段=逐月, 单位 0.1mm, nodata=-32768, 1200x720)
方法: 逐像元取「年最大月降雨量」作年极值样本 (2021~2025 共 5 个),
     用 Gumbel 分布矩法(MOM)拟合, 推求 2/5/10/50/100 年重现期月雨量。

说明: 原始降雨为逐月栅格, 无逐日/逐时强度, 故以「年最大月雨量」近似年极值。
     仅 5 年样本, 50/100 年属于外推, 结果仅作竞赛演示, 不可作工程依据。

输出: precip_tif/return_period.tif (5 波段 = 2/5/10/50/100 年, 单位 mm, float32)
      并在控制台打印研究区(珠江新城)各重现期代表值。
"""
import os
import numpy as np
import tifffile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # pipeline/ 子目录 -> 仓库根

NODATA = -32768
YEARS = [2021, 2022, 2023, 2024, 2025]
RETURNS = [2, 5, 10, 50, 100]

# 裁剪栅格的地理范围(与 prep_precip.py 一致)
LON_MIN, LON_MAX = 109.0, 119.0
LAT_MIN, LAT_MAX = 20.0, 26.0
RES = 1.0 / 120.0

# 研究区(珠江新城/广州塔, 略放大): 全仓唯一权威定义
# 注意本文件的 LON_MIN/LAT_MIN(109°/20°, 全省格网)与研究区无关, 勿混淆
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # pipeline/ 子目录: 仓库根入 path(共享模块 pipeline_config/proj_fix/...)
from backend.floodviz.core.config import STUDY_LL as STUDY

GAMMA = 0.5772156649015329  # Euler-Mascheroni


def write_geotiff(path, bands, geo):
    """bands: (nbands, nrows, ncols) float32. geo=(x0,dx,0,y0,0,dy)。"""
    x0, dx, _, y0, _, dy = geo
    extratags = [
        (33550, 'd', 3, (dx, abs(dy), 0.0)),                    # ModelPixelScale
        (33922, 'd', 6, (0, 0, 0, x0, y0, 0)),                  # ModelTiepoint
        (34735, 'H', 16, (1, 1, 0, 3, 1024, 0, 1, 2, 1025, 0, 1, 1, 2048, 0, 1, 4326)),  # WGS84
    ]
    with tifffile.TiffWriter(path, bigtiff=False) as tw:
        tw.write(bands, photometric='minisblack', planarconfig='separate',
                 extratags=extratags)
    print("wrote %s bands=%d %dx%d" % (path, bands.shape[0], bands.shape[2], bands.shape[1]))


def geo_from_first_tif():
    """从已有的 precip_tif 读取真实 GeoTIFF 定位(ModelPixelScale/Tiepoint),
    不再硬编码假设 x0=LON_MIN(实际 109.0067, 旧硬编码偏移约 740m×240m)。"""
    p = os.path.join(ROOT, "precip_tif", "precip_%d.tif" % YEARS[0])
    with tifffile.TiffFile(p) as tf:
        tags = tf.pages[0].tags
        scale = tags["ModelPixelScaleTag"].value
        tie = tags["ModelTiepointTag"].value
        x0, y0 = tie[3], tie[4]
        res_x, res_y = float(scale[0]), float(scale[1])
    return (x0, res_x, 0.0, y0, 0.0, -res_y)


def gumbel_fit(X):
    """Gumbel 矩法(MOM)逐像元拟合。X: (年数, 行, 列) 的年极值样本, NaN 表示缺测(逐像元跳过)。
    返回 (mu, beta) = (位置参数, 尺度参数), 形状同 X 的后两维。"""
    mean = np.nanmean(X, axis=0)
    std = np.nanstd(X, axis=0)
    beta = std * np.sqrt(6.0) / np.pi                 # 尺度参数
    mu = mean - GAMMA * beta                          # 位置参数
    beta = np.where(beta < 1e-6, 1e-6, beta)          # 防 0
    return mu, beta


def gumbel_return_levels(X, returns=RETURNS):
    """年极值样本 -> 各重现期雨量(纯函数, 无文件读写)。X: (年数, 行, 列), NaN=缺测。
    返回 (len(returns), 行, 列) float32, 波段顺序同 returns;
    任一年缺测的像元不参与外推, 各波段为 NaN(样本本就只有 5 年)。"""
    valid = np.isfinite(X).all(axis=0)                # 每年都有效的像元
    mu, beta = gumbel_fit(X)
    bands = []
    for T in returns:
        p_exceed = 1.0 / T
        xT = mu - beta * np.log(-np.log(1.0 - p_exceed))
        xT = np.where(valid, xT, np.nan)
        bands.append(xT.astype(np.float32))
    return np.stack(bands)


def main():
    # 1) 读取 5 年逐月降雨 -> 年最大月雨量 (mm)
    annual_max = []
    for yr in YEARS:
        p = os.path.join(ROOT, "precip_tif", "precip_%d.tif" % yr)
        arr = tifffile.imread(p)                      # (12, 720, 1200) int16
        arr = arr.astype(np.float32)
        arr[arr == NODATA] = np.nan                   # 海洋/无效 -> NaN
        am = np.nanmax(arr, axis=0) * 0.1             # 月最大, 0.1mm -> mm
        annual_max.append(am)
        print("  %d: annual-max month rain mm  min=%.1f max=%.1f nan=%d"
              % (yr, np.nanmin(am), np.nanmax(am), int(np.isnan(am).sum())))
    X = np.stack(annual_max)                          # (5, 720, 1200) mm

    # 2) + 3) Gumbel 矩法拟合(逐像元) 与各重现期雨量 x_T = mu - beta*ln(-ln(1-1/T))
    out = gumbel_return_levels(X, RETURNS)            # (5, 720, 1200)

    # 4) 写出 GeoTIFF (NaN 作为无效; GDAL 读取后自行处理)
    geo = geo_from_first_tif()
    os.makedirs(os.path.join(ROOT, "precip_tif"), exist_ok=True)
    out_path = os.path.join(ROOT, "precip_tif", "return_period.tif")
    write_geotiff(out_path, out, geo)

    # 5) 研究区代表值(取研究区 2x2 像元的中位数)
    slon_min, slon_max, slat_min, slat_max = STUDY
    c0 = int((slon_min - LON_MIN) / RES)
    c1 = int((slon_max - LON_MIN) / RES) + 1
    r0 = int((LAT_MAX - slat_max) / RES)              # lat 降序
    r1 = int((LAT_MAX - slat_min) / RES) + 1
    print("\n研究区像元范围 rows %d..%d cols %d..%d" % (r0, r1, c0, c1))
    for i, T in enumerate(RETURNS):
        sub = out[i, r0:r1, c0:c1]
        sub = sub[np.isfinite(sub)]
        print("  T=%3dy: 研究区代表雨量 = %.1f mm" % (T, float(np.median(sub))))


if __name__ == "__main__":
    main()
