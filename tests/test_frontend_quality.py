# -*- coding: utf-8 -*-
"""前端页面质量守卫(静态检查, 不启动浏览器): 2026-12 前端优化后固化的约定。

每条守卫都对应一个实测到的问题, 改页面时这里变红就说明问题回流了:
  - 可点击控件必须是 <button>/<a>: div/span 加 onclick 键盘无法聚焦, 读屏也不识别;
  - 表单控件必须有关联标签; 不写内联事件属性(onclick=...);
  - 字号不小于 12px; 承载白字的按钮底色对比度不低于 4.5:1; 低对比度的旧说明文字色不得回流;
  - 允许缩放; favicon 与标题后缀全站统一; 本地资源一律用绝对路径;
  - 不用原生 alert(); 图标用内联 SVG(data-ico / FLOOD.icon), 不用 emoji;
  - 地图页侧栏挂 .map-panel(窄屏自动变成可折叠的底部面板); 样本图懒加载并写明尺寸。"""
import os
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PAGES = sorted(ROOT.glob("frontend/pages/*.html"))
COMMON_JS = ROOT / "frontend" / "assets" / "common.js"
COMMON_CSS = ROOT / "frontend" / "assets" / "common.css"
MAP_PAGES = ("index.html", "realevent.html", "analysis.html")
TITLE_SUFFIX = "洪涝可视化（vibe）"

CLICKABLE_CLASSES = {"btn", "modebtn", "chip", "lgbtn", "evbtn", "go", "tbtn", "b", "hs", "ev"}
CLICKABLE_IDS = {"baseBtn", "rainBar", "chatBtn", "chatSend", "chatClose", "onlineRun", "stormStop", "aboutClose"}
FORM_CONTROLS = {"input", "select", "textarea"}


class _Page(HTMLParser):
    """收集开始标签; 顺带记录每个表单控件是否被 <label> 包住。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []          # (tag, {attr: value})
        self._stack = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        wrapped = any(t == "label" for t, _ in self._stack)
        self.tags.append((tag, a, wrapped))
        if tag not in ("img", "input", "br", "meta", "link", "hr", "source"):
            self._stack.append((tag, a))

    def handle_startendtag(self, tag, attrs):
        self.tags.append((tag, dict(attrs), any(t == "label" for t, _ in self._stack)))

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break


def _parse(page):
    p = _Page()
    p.feed(page.read_text(encoding="utf-8"))
    return p


def _source(page):
    return page.read_text(encoding="utf-8")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_clickable_widgets_are_real_buttons(page):
    """div/span 做按钮: 不能聚焦、回车/空格无效、读屏不朗读 —— 全部换成 <button>(保留原 class)。"""
    offenders = []
    for tag, a, _ in _parse(page).tags:
        if tag in ("div", "span", "i", "b", "p", "li", "h1", "h2", "h3"):
            classes = set((a.get("class") or "").split())
            if "onclick" in a or a.get("role") == "button" or classes & CLICKABLE_CLASSES or a.get("id") in CLICKABLE_IDS:
                offenders.append(f"<{tag} class=\"{a.get('class', '')}\" id=\"{a.get('id', '')}\">")
    # 脚本里拼出来的标记同样要查
    for m in re.finditer(r"<(?:div|span)\s+class=\\?[\"'][^\"'\\]*\b(" + "|".join(sorted(CLICKABLE_CLASSES)) + r")\b", _source(page)):
        offenders.append(m.group(0)[:60])
    for m in re.finditer(r"createElement\(\s*['\"](?:div|span)['\"]\s*\)\s*;\s*\w+\.className\s*=\s*['\"][^'\"]*\b(" + "|".join(sorted(CLICKABLE_CLASSES)) + r")\b", _source(page)):
        offenders.append(m.group(0)[:70])
    assert not offenders, f"{page.name} 仍有非语义按钮: {offenders}"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_form_controls_have_an_accessible_name(page):
    parsed = _parse(page)
    label_for = {a.get("for") for t, a, _ in parsed.tags if t == "label" and a.get("for")}
    missing = []
    for tag, a, wrapped in parsed.tags:
        if tag not in FORM_CONTROLS or a.get("type") in ("hidden", "submit", "button"):
            continue
        named = wrapped or a.get("id") in label_for or a.get("aria-label") or a.get("aria-labelledby")
        if not named:
            missing.append(f"<{tag} id=\"{a.get('id', '')}\">")
    assert not missing, f"{page.name} 表单控件没有关联标签(placeholder 不算): {missing}"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_no_inline_event_handler_attributes(page):
    assert not re.search(r"\son[a-z]+\s*=\s*[\"']\s*\S", _source(page)), f"{page.name} 使用了内联事件属性, 请用 addEventListener"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_text_is_at_least_12px(page):
    """实测 realevent 88% 的字符小于 12px(多为 10–11px), 投影和手机上都难读。"""
    src = _source(page)
    small = [(m.group(0), float(m.group(1) or m.group(2))) for m in re.finditer(
        r"font-size\s*:\s*(\d+(?:\.\d+)?)px|font\s*:\s*(?:\d{3}\s+)?(?:bold\s+)?(\d+)px", src)]
    too_small = [text for text, size in small if size < 12]
    assert not too_small, f"{page.name} 存在小于 12px 的字号: {too_small}"


LIGHT_BACKGROUND_FOR_WHITE_TEXT = re.compile(r"background(?:-color)?\s*:[^;{}\"']*#(?:0288d1|039be5)\b", re.I)
LOW_CONTRAST_TEXT = re.compile(r"(?<![\w-])color\s*:\s*#(?:6b8299|5f7893|90a4ae)\b", re.I)


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_old_low_contrast_colors_are_gone(page):
    src = _source(page)
    assert not LIGHT_BACKGROUND_FOR_WHITE_TEXT.search(src), f"{page.name} 仍在用 #0288d1/#039be5 承载白字(对比度 3.9:1), 请用 var(--primary)"
    assert not LOW_CONTRAST_TEXT.search(src), f"{page.name} 仍在用低对比度说明文字色(#6b8299/#5f7893/#90a4ae), 请用 var(--text-3)"
    if page.name == "mobile.html":
        assert not re.search(r"(?<![\w-])color\s*:\s*#78909c\b", src), "mobile.html 浅色主题下的 #78909c 标签色对比度只有 3.35:1"


def test_primary_button_token_meets_aa_contrast():
    """公共样式表里的主按钮底色必须让白字达到 WCAG AA(4.5:1)。"""
    css = COMMON_CSS.read_text(encoding="utf-8")
    m = re.search(r"--primary\s*:\s*#([0-9a-fA-F]{6})", css)
    assert m, "common.css 必须定义 --primary"
    r, g, b = (int(m.group(1)[i:i + 2], 16) / 255 for i in (0, 2, 4))

    def lum(v):
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    contrast = 1.05 / (0.2126 * lum(r) + 0.7152 * lum(g) + 0.0722 * lum(b) + 0.05)
    assert contrast >= 4.5, f"--primary #{m.group(1)} 与白字的对比度只有 {contrast:.2f}:1"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_links_the_shared_stylesheet(page):
    src = _source(page)
    assert re.search(r"<link\b[^>]*\bhref\s*=\s*[\"']/frontend/assets/common\.css[\"']", src), f"{page.name} 未引入公共样式表"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_page_metadata_is_consistent(page):
    """每页: 允许缩放、有 favicon、标题带作品名、本地资源用绝对路径。"""
    src = _source(page)
    meta = re.search(r'<meta\s+name="viewport"\s+content="([^"]*)"', src)
    assert meta, f"{page.name} 缺少 viewport"
    assert not re.search(r"user-scalable\s*=\s*no|maximum-scale\s*=\s*1", meta.group(1)), f"{page.name} 禁止了缩放"
    assert re.search(r"<link\b[^>]*\brel=\"[^\"]*icon[^\"]*\"", src), f"{page.name} 缺少 favicon(每次加载一个 404)"
    title = re.search(r"<title>([^<]*)</title>", src)
    assert title and TITLE_SUFFIX in title.group(1), f"{page.name} 标题应包含「{TITLE_SUFFIX}」"
    assert not re.search(r"(?:src|href)\s*=\s*[\"']frontend/", src), f"{page.name} 本地资源应使用绝对路径 /frontend/..."


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_no_native_dialogs(page):
    assert not re.search(r"(?<![\w.])(?:alert|confirm|prompt)\s*\(", _source(page)), f"{page.name} 使用了原生弹窗, 请用 FLOOD.toast"


EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u26FF\u2B00-\u2BFF\uFE0F\u2705\u270A\u270B\u274C\u274E\u2753-\u2755]")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_icons_are_inline_svg_not_emoji(page):
    """emoji 在不同系统/浏览器上字形、颜色、基线都不一致; 图标统一走 data-ico / FLOOD.icon。"""
    found = sorted({m.group(0) for m in EMOJI.finditer(_source(page))})
    assert not found, f"{page.name} 仍在使用 emoji 图标: {' '.join(found)}"


def test_common_js_has_no_emoji():
    assert not EMOJI.search(COMMON_JS.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", MAP_PAGES)
def test_map_pages_use_the_shared_side_panel(name):
    """.map-panel: 桌面是侧栏, 窄屏自动变成可折叠的底部面板(实测手机上面板遮住 59–100% 的地图)。"""
    src = (ROOT / "frontend/pages" / name).read_text(encoding="utf-8")
    assert "map-panel" in src, f"{name} 的侧栏没有挂 .map-panel"


def test_dashboard_has_a_narrow_layout():
    """大屏页实测在 390px 宽时标题/导航/按钮互相重叠, 内容被撑到 630px。"""
    src = (ROOT / "frontend/pages/dashboard.html").read_text(encoding="utf-8")
    assert len(re.findall(r"@media\s*\(\s*max-width", src)) >= 2, "dashboard.html 需要窄屏布局(至少两档断点)"


@pytest.mark.parametrize("name", ("dashboard.html", "unet.html"))
def test_sample_gallery_images_are_lazy_and_sized(name):
    """两页首屏各加载 19 张样本图(425KB)且不写尺寸(unet 的布局偏移 CLS 0.33)。"""
    src = (ROOT / "frontend/pages" / name).read_text(encoding="utf-8")
    tags = re.findall(r"<img\b[^>]*unet_out/samples/[^>]*>", src)
    assert tags, f"{name} 未找到样本图"
    for tag in tags:
        assert 'loading="lazy"' in tag and "width=" in tag and "height=" in tag and "alt=" in tag, f"{name} 样本图需懒加载并写明尺寸: {tag[:80]}"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_every_img_tag_has_alt(page):
    missing = [t[:70] for t in re.findall(r"<img\b[^>]*>", _source(page)) if "alt=" not in t]
    assert not missing, f"{page.name} 有 <img> 缺少 alt: {missing}"


# fetch(...).then(function(r) { return r.json(); }) 与 .then(r => r.json()): 不检查 r.ok 就解析响应体,
# 4xx/5xx 的错误体会被当成正常数据(2026-12-25 审计 P2-8: index.html 13 处、登录页与移动页各 1 处)。取 JSON 一律走 FLOOD.getJSON。
# 回调形参不限定叫 r(function(resp) { return resp.json(); }) 也要认出来, 否则换个变量名就绕过了守卫。
UNCHECKED_JSON = re.compile(
    r"fetch\([^;]*?\)\s*\.then\(\s*(?:function\s*\(\s*(\w+)\s*\)\s*\{\s*return\s+\1\s*\.\s*json\s*\(\s*\)\s*;?\s*\}"
    r"|\(\s*(\w+)\s*\)\s*=>\s*\2\s*\.\s*json\s*\(\s*\)"
    r"|(\w+)\s*=>\s*\3\s*\.\s*json\s*\(\s*\))")


@pytest.mark.parametrize("snippet", [
    "fetch('/api/x').then(function(r) { return r.json(); }).then(function(d) {});",
    "fetch('/api/x')\n  .then(function(r) { return r.json(); })",
    "fetch('/api/x', { method: 'POST', headers: { 'Content-Type': 'application/json' },\n"
    "  body: JSON.stringify({ q: 1 }) }).then(function(r) { return r.json(); })",
    "fetch('/api/x').then(function(resp) { return resp.json(); })",
    "fetch('/api/x').then((r) => r.json())",
    "fetch('/api/x').then(r => r.json())",
])
def test_unchecked_json_guard_recognises_every_spelling(snippet):
    assert UNCHECKED_JSON.search(snippet), "守卫应当认出这种不检查状态就解析 JSON 的写法"


@pytest.mark.parametrize("snippet", [
    "fetch('/api/x').then(function(r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })",
    "fetch('/api/x').then(function(r) { return r.text(); })",
    "FLOOD.getJSON('/api/x').then(function(d) { return d.json(); })",
])
def test_unchecked_json_guard_ignores_checked_calls(snippet):
    assert not UNCHECKED_JSON.search(snippet), "守卫不得误伤已检查 r.ok 的调用"


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_pages_never_parse_json_without_checking_the_status(page):
    hit = UNCHECKED_JSON.search(_source(page))
    assert not hit, f"{page.name} 不检查 r.ok 就解析 JSON, 请改用 FLOOD.getJSON: {hit.group(0)[:90]!r}"


def test_index_evacuation_drops_stale_responses():
    """疏散分析连点时先发后到的响应会覆盖后发先到的结果: 响应处理、失败处理、受影响设施追加三处都必须先判过期,
    清空结果时必须先作废在途请求。"""
    src = (ROOT / "frontend/pages/index.html").read_text(encoding="utf-8")
    stale = "if (!evacReq.isLatest(token)) return;"
    request = re.search(r"FLOOD\.getJSON\('/api/evacuation\?return_period=' \+ T\)\.then\(function\s*\(ev\)\s*\{", src)
    assert request, "index.html 的疏散请求应经 FLOOD.getJSON 发出"

    def first_statement(after):
        return src[after:after + 160].lstrip()

    assert first_statement(request.end()).startswith(stale), "疏散响应须先判过期(先发后到的响应不得覆盖最新结果)"
    assets = re.search(r"fj\('/api/critical_assets\?return_period=' \+ T\)\.then\(function\s*\(ca\)\s*\{", src)
    assert assets and assets.start() > request.start(), "疏散结果之后会追加受影响的关键设施"
    assert first_statement(assets.end()).startswith(stale), "受影响设施追加前须先判过期"
    failure = src.index(".catch(function(e) {", request.end())
    assert first_statement(failure + len(".catch(function(e) {")).startswith(stale), "疏散失败的提示也须先判过期"
    clear = re.search(r"function clearEvac\(\)\s*\{", src)
    assert clear and first_statement(clear.end()).startswith("evacReq.invalidate();"), "clearEvac() 必须先作废在途的疏散请求"
