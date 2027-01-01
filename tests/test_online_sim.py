# -*- coding: utf-8 -*-
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from fastapi.testclient import TestClient
from backend.floodviz import app as app

def test_online_sim_consistency_scenarios():
    """在线模拟在 P-III 设计雨量处应与预置重现期场景口径一致(W/面积/分区)。"""
    c = TestClient(app.app)
    scens = {s["return_period_y"]: s for s in c.get("/api/scenarios").json()}
    for T, s in scens.items():
        d = c.get("/api/online_sim", params={"rain_mm": s["rain_mm"]}).json()
        assert abs(d["water_level_m"] - s["water_level_m"]) < 0.06, (T, d["water_level_m"], s["water_level_m"])
        assert abs(d["flooded_area_km2"] - s["flooded_area_km2"]) < 0.05, (T, d["flooded_area_km2"], s["flooded_area_km2"])
        z = c.get("/api/zone_flood", params={"return_period": T, "grid": 3}).json()["zones"]
        # 全部 9 区严格一致(0.1 容差; 旧版只比前 6 区且容差 1.0, 掩盖过口径差)
        for k in range(9):
            assert abs(d["zones"][k] - z[k]) < 0.1, (T, k, d["zones"][k], z[k])
    print("online_sim 与 5 档重现期口径一致 OK(9 区严格)")

def test_online_sim_monotonic():
    c = TestClient(app.app)
    prev = (0.0, 0.0, 0)
    # 水位单调性只覆盖设计雨量区间(≤100年300.6mm): 多洼地口径下 water_level_m 为
    # "主蓄水洼地(蓄水量最大)水面", 超设计暴雨时冠军洼地可能切换导致水位小幅回落;
    # 淹没面积/格数在任何雨量下都必须单调不减。
    for r in (50, 100, 150, 200, 300.6):
        d = c.get("/api/online_sim", params={"rain_mm": r}).json()
        assert d["water_level_m"] >= prev[0] - 1e-6, (r, d["water_level_m"], prev[0])
        assert d["flooded_area_km2"] >= prev[1] - 1e-6, (r, d["flooded_area_km2"], prev[1])
        assert d["flooded_cells"] >= prev[2], (r, d["flooded_cells"], prev[2])
        prev = (d["water_level_m"], d["flooded_area_km2"], d["flooded_cells"])
    d = c.get("/api/online_sim", params={"rain_mm": 500}).json()
    assert d["flooded_area_km2"] >= prev[1] - 1e-6 and d["flooded_cells"] >= prev[2], d
    print("online_sim 随雨量单调不减 OK (设计区间内水位 %.2f -> %.2f)" % (0, prev[0]))

def test_online_sim_extent_in_bbox():
    c = TestClient(app.app)
    d = c.get("/api/online_sim", params={"rain_mm": 250}).json()
    assert d["extent"]["type"] == "FeatureCollection" and len(d["extent"]["features"]) >= 1
    for f in d["extent"]["features"]:
        for pt in f["geometry"]["coordinates"][0]:
            assert 113.30 - 0.01 <= pt[0] <= 113.34 + 0.01, pt
            assert 23.09 - 0.01 <= pt[1] <= 23.13 + 0.01, pt
    print("online_sim extent 在研究区 bbox 内 OK (%d 斑块)" % len(d["extent"]["features"]))

def test_online_sim_small_rain():
    c = TestClient(app.app)
    d = c.get("/api/online_sim", params={"rain_mm": 10}).json()
    assert d["flooded_cells"] < 907, d      # 2年(118.5mm)为 907 格, 10mm 应更少
    assert d["water_level_m"] < 3.11, d
    print("online_sim 小雨量淹没范围小于 2 年档 OK")

def test_online_sim_invalid():
    c = TestClient(app.app)
    assert c.get("/api/online_sim").status_code == 422
    assert c.get("/api/online_sim", params={"rain_mm": -5}).status_code == 422
    assert c.get("/api/online_sim", params={"rain_mm": 3000}).status_code == 422
    print("online_sim 参数校验(缺/负/超2000) 422 OK")

def test_online_simulation_is_a_standalone_page():
    """2026-01: 在线模拟从主页的模式切换里拆成独立页 online.html —— 主页只做珠江新城重现期模拟, 真实事件用已有的 realevent.html。"""
    online = open("frontend/pages/online.html", encoding="utf-8").read()
    for kw in ['id="onlineSection"', 'id="onlineResult"', 'rainInput', 'onlineRun', '/api/online_sim', 'runOnline',
               'cSlider', 'drainSlider', 'stormBtn2', 'fcBtn', '/api/forecast_flood']:
        assert kw in online, "online.html 缺: %s" % kw
    assert 'data-mode="online"' not in online and "setMode(" not in online, "独立页不再有模式切换"
    assert 'href="index.html"' in online and 'href="realevent.html"' in online, "在线页须能回到主页与真实事件页"
    idx = open("frontend/pages/index.html", encoding="utf-8").read()
    for kw in ['data-mode="online"', "onlineSection", "onlineResult", "rainInput", "runOnline", 'data-mode="real"',
               "realSection", "realResult", "switchEvent", "realevent_data.js"]:
        assert kw not in idx, "index.html 仍残留已拆出的模式: %s" % kw
    assert 'href="online.html"' in idx and 'href="realevent.html"' in idx, "主页须保留两个独立页的入口"
    print("在线模拟独立页 online.html / 主页无残留 OK")

if __name__ == "__main__":
    test_online_sim_consistency_scenarios()
    test_online_sim_monotonic()
    test_online_sim_extent_in_bbox()
    test_online_sim_small_rain()
    test_online_sim_invalid()
    test_online_simulation_is_a_standalone_page()
    print("test_online_sim OK")
