# -*- coding: utf-8 -*-
"""
fetch_facilities.py — 抓取研究区关键设施 POI(天地图地名搜索 V2.0), 产出
flood_out/critical_facilities.json, 供 /api/cascade(设施受淹→服务缺口, 对标§四16)消费。

数据源与网络说明(2026-10-25 实测):
- 天地图地名搜索(本机可达, key=frontend/assets/config.local.js 与前端同源): 医院/学校/消防站/
  派出所/泵站等类别有效; 变电站公开 POI 库覆盖不佳(返回全国其他类型)。
- Overpass/OSM 主 API(power=substation 电网节点)在本机网络不可达(DNS/超时)。
  若未来网络可达, 可扩展 SUBSTATION_SOURCES 下载并落入同一 JSON(kind="变电站"),
  cascade 端点即自动纳入电网节点(无该文件时跳过并如实标注)。

运行: python tools/fetch_facilities.py   (需外网; 任一类别/页抓取失败即视为结果不完整,
      不覆盖既有 JSON 并以非零退出码结束)
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)                       # 共享模块 backend.floodviz.core 在仓库根下(同 tools/make_cogs.py)
from backend.floodviz.core import clock as app_clock   # 时间戳用全站统一的北京时间
from backend.floodviz.core.config import STUDY_WS     # 研究区唯一权威常量(west, south, east, north)

OUT = os.path.join(ROOT, "flood_out", "critical_facilities.json")
KEY_FILE = os.path.join(ROOT, "frontend", "assets", "config.local.js")

KEYWORDS = ["医院", "学校", "消防站", "派出所", "泵站", "变电站", "幼儿园"]
BBOX = STUDY_WS                               # 检索范围: 直接引用全仓常量, 不再手抄一份
MAPBOUND = ",".join("%.6f" % v for v in STUDY_WS)   # 天地图查询串(west,south,east,north): 与 BBOX 同源
SPECIFY_HINT = "广州市(地图视野限定, 本地按 bbox 严格过滤)"
PAGES = 2                                       # 每类抓 2 页 × 60 条


def _tdt_key():
    with io.open(KEY_FILE, encoding="utf-8") as f:
        cfg = f.read()
    m = re.search(r'tdt\s*:\s*"([0-9a-f]{32})"', cfg)
    if not m:
        raise SystemExit("frontend/assets/config.local.js 缺 tdt key(先按模板配置)")
    return m.group(1)


def search_keyword(tk, kw):
    """返回 (bbox 内 POI 列表, 失败的页码列表)。某页失败即停止该关键词的后续页;
    是否因此放弃写入由调用方决定 —— 这里不能把残缺结果当成完整结果返回。"""
    got, failed = [], []
    for page in range(PAGES):
        post = {"keyWord": kw, "queryType": "1", "mapBound": MAPBOUND,
                "level": 15, "start": page * 60, "count": 60}
        url = ("https://api.tianditu.gov.cn/v2/search?postStr=" +
               urllib.parse.quote(json.dumps(post, ensure_ascii=False)) +
               "&type=query&tk=" + tk)
        req = urllib.request.Request(url, headers={
            "Referer": "http://localhost:8001/",
            "User-Agent": "Mozilla/5.0 C2132-flood-viz-vibe/1.7"})
        try:
            d = json.loads(urllib.request.urlopen(req, timeout=20).read())
            pois = d.get("pois") or []
        except Exception as e:
            print("FAIL %s p%d -> %s %s" % (kw, page, type(e).__name__, str(e)[:60]))
            failed.append(page)
            break
        if not pois:
            break
        for p in pois:
            ll = (p.get("lonlat") or "").split(",")
            if len(ll) != 2:
                continue
            try:
                lon, lat = float(ll[0]), float(ll[1])
            except ValueError:
                continue
            if not (BBOX[0] <= lon <= BBOX[2] and BBOX[1] <= lat <= BBOX[3]):
                continue
            got.append({"kind": kw, "name": p.get("name", ""),
                        "addr": p.get("address", ""),
                        "lon": round(lon, 6), "lat": round(lat, 6)})
        time.sleep(0.25)
    return got, failed


def main():
    """返回退出码: 0 = 抓取完整(已写入, 或确实无结果); 1 = 有请求失败, 未写文件。"""
    tk = _tdt_key()
    out, failures = [], []
    for kw in KEYWORDS:
        rows, failed = search_keyword(tk, kw)
        print("%s -> in-bbox %d" % (kw, len(rows)))
        out.extend(rows)
        failures.extend("%s p%d" % (kw, page) for page in failed)
    if failures:
        # 残缺结果不得覆盖既有的完整文件: 否则 /api/cascade 会静默缺失整类设施
        print("抓取不完整(%s), 未写入; 既有 JSON 保持不变" % ", ".join(failures))
        return 1
    # 去重(同名同类 60m 内)
    dedup = []
    for x in out:
        if not any(x["name"] == y["name"] and abs(x["lon"] - y["lon"]) < 6e-4
                   and abs(x["lat"] - y["lat"]) < 6e-4 for y in dedup):
            dedup.append(x)
    out = dedup
    if not out:
        print("无结果: 保留既有 JSON 不覆盖" if os.path.exists(OUT) else "无结果且无既有文件")
        return 0
    payload = {"fetched_at": app_clock.now_text(),
               "source": "天地图地名搜索V2.0(queryType=1+mapBound, 研究区bbox过滤)",
               "keywords": KEYWORDS, "bbox": list(BBOX), "features": out}
    tmp = OUT + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, indent=1))
    os.replace(tmp, OUT)        # 先写临时文件再替换, 中断不会留下半个 JSON
    from collections import Counter
    print("saved", OUT, len(out), dict(Counter(x["kind"] for x in out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
