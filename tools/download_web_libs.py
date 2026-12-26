# -*- coding: utf-8 -*-
"""download_web_libs.py — 下载 Cesium 1.95 + ECharts 5.5 到 frontend/assets/ 本地化, 消除 jsdelivr CDN 依赖。
用法: D:/python.exe tools/download_web_libs.py
"""
import os, requests

BASE_CDN = "https://cdn.jsdelivr.net/npm"
DATA_CDN = "https://data.jsdelivr.com/v1/packages/npm"
CESIUM_VER = "1.95.0"
ECHARTS_VER = "5.5.0"
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend", "assets")


def _relpath(path):
    # 相对 frontend/assets/ 显示: 仓库不在当前盘符(或 cwd 不同盘)时, 不带基准的 relpath 会直接抛 ValueError
    return os.path.relpath(path, os.path.abspath(WEB))


def download(url, dest):
    if os.path.exists(dest):
        print("skip", _relpath(dest))
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    # 先写临时文件再原子替换: 写到一半的残缺文件不能留在 dest —— 下次运行会被上面的 skip 分支永久跳过
    partial = dest + ".part"
    try:
        with open(partial, "wb") as f:
            f.write(r.content)
        os.replace(partial, dest)
    except BaseException:
        try:
            os.remove(partial)
        except OSError as e:
            print("warn: 临时文件清理失败", partial, e)
        raise
    print("ok  ", _relpath(dest), len(r.content), "B")


def main():
    # ECharts 单文件
    download("%s/echarts@%s/dist/echarts.min.js" % (BASE_CDN, ECHARTS_VER),
             os.path.join(WEB, "echarts.min.js"))
    # Cesium 文件树(通过 jsdelivr data API 枚举)
    tree = requests.get("%s/cesium@%s" % (DATA_CDN, CESIUM_VER), timeout=60).json()
    acc = []

    def walk(fs, prefix=""):
        for f in fs:
            p = prefix + "/" + f["name"] if prefix else f["name"]
            if f.get("type") == "directory":
                walk(f.get("files", []), p)
            elif p.startswith("Build/Cesium/") and not p.endswith(".map"):
                acc.append(p)

    walk(tree.get("files", []))
    for p in acc:
        rel = p[len("Build/Cesium/"):]
        url = "%s/cesium@%s/Build/Cesium/%s" % (BASE_CDN, CESIUM_VER, rel)
        download(url, os.path.join(WEB, "cesium", rel.replace("/", os.sep)))
    print("完成: %d 个 Cesium 文件 + ECharts" % len(acc))


if __name__ == "__main__":
    main()
