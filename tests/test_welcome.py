# -*- coding: utf-8 -*-
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from fastapi.testclient import TestClient
from backend.floodviz import app as app

def test_welcome_redirect_and_page():
    c = TestClient(app.app, follow_redirects=False)
    r = c.get("/")
    assert r.status_code in (302, 307) and "/welcome.html" in r.headers.get("location", ""), r.text[:120]
    p = c.get("/welcome.html")
    assert p.status_code == 200
    html = p.text
    for href in ["index.html", "online.html", "dashboard.html", "realevent.html", "analysis.html"]:
        assert href in html, "欢迎页缺入口 %s" % href
    print("welcome OK")

if __name__ == "__main__":
    test_welcome_redirect_and_page()
    print("test_welcome OK")


def test_offline_globe_tiles_metadata_is_served():
    """欢迎页的离线地球用 Cesium 自带的 NaturalEarthII 瓦片, 金字塔由 tilemapresource.xml 描述;
    静态托管白名单若不放行 .xml, 底图 provider 初始化即失败 —— 断网评审时地球会是一个纯色球。
    仓库里唯一的 .xml 就是这一份, 放行不扩大暴露面。"""
    c = TestClient(app.app)
    r = c.get("/frontend/assets/cesium/Assets/Textures/NaturalEarthII/tilemapresource.xml")
    assert r.status_code == 200 and b"TileMap" in r.content, r.status_code
    assert c.get("/frontend/assets/cesium/Assets/Textures/NaturalEarthII/0/0/0.jpg").status_code == 200
