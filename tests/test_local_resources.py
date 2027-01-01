# -*- coding: utf-8 -*-
"""本地资源检查: 页面不得引用 CDN; 页面声明的本地脚本/数据必须真实存在。
2026-10 工程化整理(数据于 2026-12 迁入 frontend/assets/data/)后, 本测试兼作"页面-资源断链"守护。"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 与 frontend/pages/ 下的 12 个页面一一对应(2026-12-25 审计 P2-5: 此前漏了 subscription.html; 2027-01 在线模拟拆成独立页 online.html)
PAGES = ["frontend/pages/index.html", "frontend/pages/online.html", "frontend/pages/dashboard.html", "frontend/pages/realevent.html", "frontend/pages/unet.html",
         "frontend/pages/welcome.html", "frontend/pages/login.html", "frontend/pages/mobile.html", "frontend/pages/analysis.html", "frontend/pages/compare.html",
         "frontend/pages/thematic.html", "frontend/pages/subscription.html"]
# 本地私有凭据(gitignore, 不随仓库/镜像/交付包分发): 干净检出上必然缺失, 不算断链;
# 但引用它的页面必须能在没有凭据时继续初始化(window.FLOOD_KEYS 守卫), 这一点在此守护。
OPTIONAL_LOCAL = {"frontend/assets/config.local.js"}

def test_local_resources():
    # 清单与磁盘必须一一对应: 新增页面而忘了登记时, 这里直接失败, 而不是像 subscription.html 那样长期漏检
    on_disk = {"frontend/pages/" + f for f in os.listdir(os.path.join(ROOT, "frontend", "pages")) if f.endswith(".html")}
    assert on_disk == set(PAGES), "frontend/pages 下的页面与 PAGES 清单不一致: %s" % sorted(on_disk ^ set(PAGES))
    for p in PAGES:
        html = open(os.path.join(ROOT, p), encoding="utf-8").read()
        assert "cdn.jsdelivr.net" not in html, "%s 仍引用 jsdelivr" % p
        assert "unpkg.com" not in html, "%s 仍引用 unpkg" % p
        # 页面引用的本地相对资源(src=/fetch 字符串)必须存在于磁盘(动态拼接的除外:
        # 以单引号分段拼接的资源名, 静态正则取不到完整名)
        refs = set()
        for m in re.finditer(r'''(?:src=|fetch\(\s*)["']([^"']+\.js)["']''', html):
            refs.add(m.group(1))
        for ref in sorted(refs):
            if ref.startswith(("http", "//", "data:", "/api/")):
                continue
            target = ref.lstrip("/")
            if target in OPTIONAL_LOCAL:
                assert "window.FLOOD_KEYS &&" in html, \
                    "%s 引用可选的 %s 却未对缺失情况做降级保护" % (p, ref)
                continue
            assert os.path.exists(os.path.join(ROOT, target)), \
                "%s 引用的本地资源缺失: %s" % (p, ref)
    assert os.path.exists(os.path.join(ROOT, "frontend", "assets", "cesium", "Cesium.js"))
    assert os.path.exists(os.path.join(ROOT, "frontend", "assets", "cesium", "Workers", "cesiumWorkerBootstrapper.js"))
    assert os.path.exists(os.path.join(ROOT, "frontend", "assets", "echarts.min.js"))
    print("本地资源检查 OK(12 页无 CDN, 页面本地脚本引用全部存在)")

if __name__ == "__main__":
    test_local_resources()
    print("test_local_resources OK")


def test_every_page_is_served_by_the_app():
    """页面路由是显式白名单(app._PAGE_NAMES): 新增页面若忘记登记, 文件在磁盘上却 404 ——
    只读文件的静态检查根本发现不了(2026-01 在线模拟独立页就漏过一次, 浏览器冒烟才抓到)。"""
    import sys
    sys.path.insert(0, ROOT)
    from fastapi.testclient import TestClient
    from backend.floodviz import app as app_module
    stems = {os.path.basename(p)[:-5] for p in PAGES}
    missing = sorted(stems - set(app_module._PAGE_NAMES))
    assert not missing, "页面未登记进 app._PAGE_NAMES, 访问会 404: %s" % missing
    c = TestClient(app_module.app)
    for p in PAGES:
        assert c.get("/" + os.path.basename(p)).status_code == 200, p
