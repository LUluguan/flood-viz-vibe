# -*- coding: utf-8 -*-
"""前端与后端的契约测试(不启动浏览器、不发请求):

  - 页面内联脚本与第一方 JS 必须通过 node --check 语法检查(未安装 node 时整组跳过);
  - 页面/脚本里引用的每个 /api 路径都必须对应已注册的路由(防接口改名或删除后前端静默 404);
  - 页面以绝对路径引用的本地脚本/样式必须存在, 且扩展名在静态托管白名单内(否则被 SafeStaticFiles 拒绝)。

前端脚本没有构建步骤也没有单测, 这里的三道检查是改页面/改接口后最低成本的安全网。"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from backend.floodviz import app as app  # noqa: E402

PAGES = sorted(ROOT.glob("frontend/pages/*.html"))
FIRST_PARTY_JS = sorted(p for p in ROOT.glob("frontend/assets/*.js") if not p.name.endswith(".min.js")) + \
    sorted(ROOT.glob("frontend/assets/data/*.js"))
OPTIONAL_ASSETS = {"frontend/assets/config.local.js"}          # 本地可选配置(已 gitignore): 缺失时页面按默认配置运行
SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.S | re.I)
ASSET = re.compile(r"<(?:script|link)\b[^>]*\b(?:src|href)\s*=\s*[\"']([^\"']+)[\"']", re.I)
API_REF = re.compile(r"['\"`](/api/[A-Za-z0-9_/{}.\-$]*)")
JS_TYPES = ("", "module", "text/javascript", "application/javascript")


def _inline_scripts():
    """(页面, 块序号, 脚本文本, 是否 ES 模块): 只取没有 src、类型是 JS 的内联块。"""
    out = []
    for page in PAGES:
        for index, match in enumerate(SCRIPT.finditer(page.read_text(encoding="utf-8"))):
            attrs, body = match.group(1), match.group(2)
            if re.search(r"\bsrc\s*=", attrs, re.I) or not body.strip():
                continue
            kind = (re.search(r"\btype\s*=\s*[\"']([^\"']+)", attrs, re.I) or [None, ""])[1].strip().lower()
            if kind in JS_TYPES:
                out.append((page, index, body, kind == "module"))
    return out


def _api_routes():
    exact, prefix = set(), set()
    for route in app.app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/"):
            exact.add(path)
            if "{" in path:
                prefix.add(path.split("{")[0])     # /api/report/{rid}/status -> /api/report/
    return exact, prefix


def _api_refs(text):
    for match in API_REF.finditer(text):
        yield match.group(1).split("?")[0].split("#")[0]


def test_pages_and_scripts_exist():
    assert len(PAGES) >= 10 and any(p.name == "index.html" for p in PAGES)
    assert (ROOT / "frontend" / "assets" / "common.js").is_file()


@pytest.mark.parametrize("script_index", range(len(_inline_scripts()) or 0),
                         ids=["%s#%d" % (s[0].stem, s[1]) for s in _inline_scripts()])
def test_inline_script_is_valid_javascript(script_index, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node, 无法做脚本语法检查")
    page, _index, body, is_module = _inline_scripts()[script_index]
    target = tmp_path / ("inline.%s" % ("mjs" if is_module else "js"))
    target.write_text(body, encoding="utf-8")
    result = subprocess.run([node, "--check", str(target)], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
    assert result.returncode == 0, "%s 内联脚本语法错误:\n%s" % (page.name, result.stderr.strip()[-600:])


@pytest.mark.parametrize("js", FIRST_PARTY_JS, ids=[p.relative_to(ROOT).as_posix() for p in FIRST_PARTY_JS])
def test_first_party_js_is_valid_javascript(js, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node, 无法做脚本语法检查")
    target = tmp_path / (js.stem + ".js")           # 拷到临时目录: node 按扩展名按 CommonJS 解析
    target.write_bytes(js.read_bytes())
    result = subprocess.run([node, "--check", str(target)], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
    assert result.returncode == 0, "%s 语法错误:\n%s" % (js.name, result.stderr.strip()[-600:])


def _is_known_route(ref, exact, prefix):
    """三种合法写法: 与路由完全一致; 是若干路由的公共前缀(前端再拼 confirm/unsubscribe 等动作名);
    落在带路径参数的路由前缀之下(/api/report/<id>/status)。"""
    return (ref in exact
            or (ref.endswith("/") and any(path.startswith(ref) for path in exact))
            or any(ref.startswith(p) for p in prefix))


@pytest.mark.parametrize("source", PAGES + FIRST_PARTY_JS[:2], ids=lambda p: p.relative_to(ROOT).as_posix())
def test_every_referenced_api_path_is_a_registered_route(source):
    exact, prefix = _api_routes()
    unknown = sorted({ref for ref in _api_refs(source.read_text(encoding="utf-8"))
                      if not _is_known_route(ref, exact, prefix)})
    assert not unknown, "%s 引用了后端不存在的接口: %s" % (source.name, unknown)


def test_api_route_table_matches_references():
    """契约本身要能对上: 路由表非空, 且前端确实引用了带路径参数的接口(前缀匹配不是空转)。"""
    exact, prefix = _api_routes()
    assert {"/api/scenarios", "/api/warning", "/api/report"} <= exact
    assert "/api/report/" in prefix and "/api/realevent/" in prefix
    assert any("/api/report/" in _api_refs(p.read_text(encoding="utf-8")) for p in PAGES + FIRST_PARTY_JS[:2])
    # 匹配规则自检: 真实前缀与拼出来的完整路径都认, 编造的接口名必须被拒
    assert _is_known_route("/api/subscribe/", exact, prefix) and _is_known_route("/api/report/abc/status", exact, prefix)
    assert not _is_known_route("/api/no_such_endpoint", exact, prefix)


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_local_assets_exist_and_are_served_by_the_static_whitelist(page):
    missing, blocked = [], []
    for ref in ASSET.findall(page.read_text(encoding="utf-8")):
        if not ref.startswith("/") or ref.startswith("//"):
            continue                                 # 外链或相对路径不在此检查范围
        rel = ref.lstrip("/").split("?")[0].split("#")[0]
        if rel in OPTIONAL_ASSETS:
            continue
        if not (ROOT / rel).is_file():
            missing.append(ref)
        elif Path(rel).suffix.lower() not in app._ALLOWED_EXT:
            blocked.append(ref)
    assert not missing, "%s 引用了不存在的本地资源: %s" % (page.name, missing)
    assert not blocked, "%s 引用的资源扩展名不在静态托管白名单内, 会被拒绝: %s" % (page.name, blocked)
