# -*- coding: utf-8 -*-
"""
eval_unet.py — UNet 水体提取评估: 在验证集上算 IoU, 并生成可视化对比图。
"""
import os, glob
import numpy as np
import tifffile
import torch
from PIL import Image
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # pipeline/ 子目录: 仓库根入 path(共享模块 pipeline_config/proj_fix/...)
from backend.floodviz.ml.model import UNet

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # pipeline/ 子目录 -> 仓库根
DATA = os.path.join(ROOT, "GF-FloodNet", "GF-FloodNet-v1")
CKPT = os.path.join(ROOT, "unet_out", "unet_water.pt")
OUT = os.path.join(ROOT, "unet_out")


def main(n=20):
    if n <= 0:
        raise ValueError("验证样本数 n 必须大于 0")
    anns = sorted(glob.glob(os.path.join(DATA, "annotations", "*.tif")))
    val = [a for a in anns if os.path.basename(a).startswith(("China", "South Africa", "Australia"))][-n:]
    if not val:
        raise ValueError("验证集为空，请检查 DATA 路径和样本地区；未计算 IoU")

    ck = torch.load(CKPT, map_location="cpu", weights_only=True)
    mean, std, size = ck["mean"], ck["std"], ck["size"]
    model = UNet(5, 1, base=ck["base"]); model.load_state_dict(ck["state_dict"]); model.eval()

    total_inter = 0; total_union = 0; n_water = 0
    for i, a in enumerate(val):
        name = os.path.basename(a)
        img = os.path.join(DATA, "images", name)
        I = tifffile.imread(img).astype(np.float32)
        A = tifffile.imread(a)
        gt = (A < 255).astype(np.uint8)

        if I.shape[:2] != (size, size):
            I = np.stack([np.array(Image.fromarray(I[..., b]).resize(
                (size, size), Image.Resampling.BILINEAR)) for b in range(5)], axis=2)
        if gt.shape != (size, size):
            # 标签二值: NEAREST, 避免插值晕边改变水面占比
            gt = np.array(Image.fromarray(gt).resize((size, size), Image.Resampling.NEAREST))
        X = I.transpose(2, 0, 1)
        for b in range(5):
            X[b] = (X[b] - mean[b]) / std[b]
        with torch.no_grad():
            prob = torch.sigmoid(model(torch.from_numpy(X[None])))[0, 0].numpy()
        pred = (prob > 0.5).astype(np.uint8)
        total_inter += (pred & gt).sum(); total_union += (pred | gt).sum()
        if gt.sum() > 0:
            n_water += 1

        if i == 0:   # 存第一张可视化对比
            rgb = I[:, :, [2, 1, 0]].astype(np.float32)   # R,G,B
            for c in range(3):
                rgb[:, :, c] = (rgb[:, :, c] - rgb[:, :, c].min()) / (rgb[:, :, c].max() - rgb[:, :, c].min() + 1e-6) * 255
            overlay = np.array(rgb, dtype=np.uint8).copy()
            overlay[pred > 0] = [0, 140, 255]            # 预测水体蓝色
            Image.fromarray(overlay).save(os.path.join(OUT, "demo_pred.png"))
            overlay2 = np.array(rgb, dtype=np.uint8).copy()
            overlay2[gt > 0] = [0, 255, 140]             # 真值水体绿色
            Image.fromarray(overlay2).save(os.path.join(OUT, "demo_gt.png"))
            Image.fromarray(np.array(rgb, dtype=np.uint8)).save(os.path.join(OUT, "demo_img.png"))
            print("保存可视化: demo_img.png / demo_pred.png / demo_gt.png  (样本: %s)" % name)

    print("验证 %d 样本(其中 %d 含水)  总像素 IoU = %.4f" % (
        len(val), n_water, total_inter / max(total_union, 1)))


if __name__ == "__main__":
    main()
