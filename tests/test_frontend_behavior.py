# -*- coding: utf-8 -*-
"""前端公共逻辑的行为级回归测试: 用 node 在沙箱里真实执行 frontend/assets/common.js
(未安装 node 时整组跳过)。

与 test_frontend_contract.py 的静态检查互补, 这里盯的是"语法对但行为错"的问题:
  - 底图兜底必须用 addImageryProvider(provider, index) 插入图层。把 provider 直接传给 add() 时, 当前版本的
    Cesium 不做类型检查, 下一帧 queueReprojectionCommands 抛 TypeError, 渲染循环停止(整屏错误面板);
  - 三维水体基础层必须用常量高度。高度属性一旦非恒定, Cesium 就把该实体当动态几何每帧在主线程销毁重建,
    508 个淹没斑块时主页实测只有约 4fps。"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMMON_JS = ROOT / "frontend" / "assets" / "common.js"
PAGES = sorted(ROOT.glob("frontend/pages/*.html"))

_HARNESS = r"""
'use strict';
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const src = fs.readFileSync(__COMMON__, 'utf8');
// 在隔离上下文里加载 common.js: 默认 fetch 失败(模拟断网), 各用例按需覆盖
function loadFLOOD(stubs) {
  const ctx = Object.assign({ console: console, setTimeout: setTimeout, clearTimeout: clearTimeout,
    AbortController: AbortController, fetch: function () { return Promise.reject(new Error('offline')); } }, stubs || {});
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: 'common.js' });
  return ctx.FLOOD;
}
const tick = (ms) => new Promise((r) => setTimeout(r, ms || 30));
// 沙箱(vm 上下文)里创建的数组与本 realm 的数组原型不同, deepStrictEqual 会判不等: 断言前转成普通值
const plain = (x) => JSON.parse(JSON.stringify(x));
(async () => {
__BODY__
})().then(() => console.log('OK'), (e) => { console.error((e && e.stack) || String(e)); process.exit(1); });
"""


def _run_node(body):
    """在 node 里执行一段以 common.js 为被测对象的用例; 用例抛断言即失败。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node, 无法执行前端行为测试")
    script = _HARNESS.replace("__COMMON__", json.dumps(str(COMMON_JS))).replace("__BODY__", body)
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc.stdout


_VIEWER = """
const made = [], calls = [];
const FLOOD = loadFLOOD({ Cesium: { IonImageryProvider: function (o) { made.push(o.assetId); } }, fetch: fetchStub });
const viewer = { imageryLayers: {
  add: function () { calls.push(['add'].concat([].slice.call(arguments, 1))); },
  addImageryProvider: function () { calls.push(['addImageryProvider'].concat([].slice.call(arguments, 1))); } } };
"""


def test_basemap_fallback_inserts_provider_through_add_imagery_provider():
    """天地图探测失败 → 兜底图层必须经 addImageryProvider 插到最底层(传给 add() 会让 Cesium 停止渲染)。"""
    _run_node("const fetchStub = function () { return Promise.reject(new Error('timeout')); };" + _VIEWER + """
FLOOD.basemapFallback(viewer, 'demo-key');
await tick();
assert.deepStrictEqual(made, [2], 'should create the Cesium World Imagery provider exactly once');
assert.deepStrictEqual(calls, [['addImageryProvider', 0]], 'provider must be inserted with addImageryProvider(provider, 0)');
""")


def test_basemap_fallback_also_handles_http_errors():
    _run_node("const fetchStub = function () { return Promise.resolve({ ok: false, status: 429 }); };" + _VIEWER + """
FLOOD.basemapFallback(viewer, 'demo-key');
await tick();
assert.deepStrictEqual(calls, [['addImageryProvider', 0]], 'a 429/403 probe response must trigger the same fallback');
""")


def test_basemap_fallback_does_nothing_when_probe_succeeds():
    _run_node("const fetchStub = function () { return Promise.resolve({ ok: true }); };" + _VIEWER + """
FLOOD.basemapFallback(viewer, 'demo-key');
await tick();
assert.deepStrictEqual(made, [], 'no fallback provider while 天地图 answers');
assert.deepStrictEqual(calls, [], 'imagery layers must stay untouched while 天地图 answers');
""")


_WATER = """
function FakeCesium() {
  function CallbackProperty(fn, isConstant) { this.isConstant = isConstant; this.getValue = fn; }
  return { CallbackProperty: CallbackProperty, Cartesian3: { fromDegreesArray: (a) => ({ n: a.length / 2 }) } };
}
const Cesium = FakeCesium(), added = [];
const viewer = { entities: { add: function (e) { added.push(e); return e; } } };
const FLOOD = loadFLOOD({ Cesium: Cesium });
const ring = (lon, lat) => ({ coordinates: [[[lon, lat], [lon + 0.01, lat], [lon + 0.01, lat + 0.01], [lon, lat + 0.01]]] });
const features = [
  { properties: { W: 3.2 }, geometry: ring(113.30, 23.10) },   // 逐洼地水位
  { geometry: ring(113.31, 23.10) },                           // 无 properties.W → 场景水位
  { properties: { W: -1 }, geometry: ring(113.32, 23.10) },    // 非法水位 → 场景水位
  { properties: { W: 2 }, geometry: null },                    // 无几何 → 跳过
];
const material = function () { return 'mat'; };
"""


def test_water_level_prefers_valid_feature_property():
    _run_node(_WATER + """
assert.strictEqual(FLOOD.waterLevel(features[0], 4.5), 3.2);
assert.strictEqual(FLOOD.waterLevel(features[1], 4.5), 4.5);
assert.strictEqual(FLOOD.waterLevel(features[2], 4.5), 4.5);
assert.strictEqual(FLOOD.waterLevel(null, 4.5), 4.5);
assert.strictEqual(FLOOD.waterLevel(features[0], 9), 3.2, 'feature W wins over the scenario level');
""")


def test_base_water_uses_constant_heights():
    _run_node(_WATER + """
const ents = FLOOD.addBaseWater({ viewer: viewer, Cesium: Cesium, features: features, W: 4.5, material: material });
assert.strictEqual(added.length, 3, 'one polygon per feature that has a ring and a positive level');
assert.deepStrictEqual(plain(ents.map((e) => e.polygon.extrudedHeight)), [3.2, 4.5, 4.5]);
for (const e of ents) {
  assert.strictEqual(typeof e.polygon.extrudedHeight, 'number',
    'a non-constant height makes Cesium rebuild the polygon on the main thread every frame');
  assert.strictEqual(e.polygon.height, 0);
  assert.strictEqual(e.polygon.material, 'mat');
  assert.strictEqual(e.polygon.hierarchy.n, 4);
}
""")


def test_base_water_skips_features_without_a_positive_level():
    _run_node(_WATER + """
assert.deepStrictEqual(plain(FLOOD.addBaseWater({ viewer: viewer, Cesium: Cesium, features: features, W: 0, material: material })
  .map((e) => e.polygon.extrudedHeight)), [3.2], 'only features carrying their own level can be drawn when the scenario level is 0');
assert.deepStrictEqual(plain(FLOOD.addBaseWater({ viewer: viewer, Cesium: Cesium, features: [], W: 4.5, material: material })), []);
assert.deepStrictEqual(plain(FLOOD.addBaseWater({ viewer: viewer, Cesium: Cesium, W: 4.5, material: material })), []);
""")


DYNAMIC_GEOMETRY = re.compile(r"\b(extrudedHeight|height|hierarchy|positions)\s*:\s*new\s+Cesium\.CallbackProperty")


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_pages_never_drive_geometry_with_a_callback_property(page):
    """几何属性(高度/轮廓/顶点)用回调属性 = Cesium 每帧在主线程重建; 颜色回调不受此限制。"""
    assert not DYNAMIC_GEOMETRY.search(page.read_text(encoding="utf-8")), f"{page.name} 用回调属性驱动几何"


def test_index_builds_base_water_through_the_shared_helper():
    """主页基础水体必须经由 common.js 的 addBaseWater 构建(常量高度的保证只在那里维护)。"""
    text = (ROOT / "frontend/pages/index.html").read_text(encoding="utf-8")
    assert "FLOOD.addBaseWater(" in text


_FAKE_DOM = r"""
// 极简 DOM 桩: 只实现 toast / mountIcons 用到的那几个方法; 文本只能经 textContent 写入(没有 innerHTML 可用)
function fakeDoc() {
  function El(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.className = ''; this.textContent = ''; this.parentNode = null;
    const self = this; this.classList = { add: (c) => { self.className = (self.className + ' ' + c).trim(); } };
  }
  El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
  El.prototype.getAttribute = function (k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; };
  El.prototype.appendChild = function (c) { this.children.push(c); c.parentNode = this; return c; };
  El.prototype.removeChild = function (c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; };
  El.prototype.querySelectorAll = function (sel) {
    const key = sel.replace(/^\[|\]$/g, ''), out = [];
    (function walk(n) { for (const c of n.children) { if (c.getAttribute(key) !== null) out.push(c); walk(c); } })(this);
    return out;
  };
  El.prototype.querySelector = function (sel) {
    const cls = sel.replace(/^\./, ''); let found = null;
    (function walk(n) { for (const c of n.children) { if (!found && ((' ' + c.className + ' ').indexOf(' ' + cls + ' ') >= 0)) { found = c; return; } walk(c); } })(this);
    return found;
  };
  const body = new El('body');
  return { body: body, createElement: (t) => new El(t), querySelector: (sel) => body.querySelector(sel) };
}
"""


def test_toast_announces_through_a_live_region_without_parsing_html():
    """FLOOD.toast 取代原生 alert: 不阻塞操作; role=status 让读屏播报; 文本走 textContent。"""
    _run_node(_FAKE_DOM + """
const FLOOD = loadFLOOD({});
const doc = fakeDoc();
const msg = '加载失败: <img src=x onerror=alert(1)>';
const first = FLOOD.toast(msg, 'error', doc, 40);
const region = doc.querySelector('.toast-region');
assert.ok(region, 'a toast region must be created');
assert.strictEqual(region.getAttribute('role'), 'status');
assert.strictEqual(region.getAttribute('aria-live'), 'polite');
assert.strictEqual(first.parentNode, region);
assert.strictEqual(first.getAttribute('data-kind'), 'error');
assert.strictEqual(first.textContent, msg, 'the message must stay plain text');
FLOOD.toast('已切换', undefined, doc, 40);
assert.strictEqual(region.children.length, 2, 'toasts share one region');
assert.strictEqual(region.children[1].getAttribute('data-kind'), 'info');
await tick(150);
assert.strictEqual(region.children.length, 0, 'toasts disappear after their ttl');
assert.strictEqual(doc.body.children.length, 0, 'the region is removed once it is empty');
""")


def test_icon_returns_an_inline_svg_for_known_names_only():
    _run_node(r"""
const FLOOD = loadFLOOD({});
const svg = FLOOD.icon('chart');
assert.ok(/^<svg [\s\S]*<\/svg>$/.test(svg), 'an icon is an inline <svg> fragment');
assert.ok(/aria-hidden="true"/.test(svg), 'decorative icons are hidden from screen readers: the text beside them carries the meaning');
assert.strictEqual(FLOOD.icon('no-such-icon'), '');
assert.strictEqual(FLOOD.icon(), '');
""")


def test_mount_icons_fills_every_placeholder():
    _run_node(_FAKE_DOM + """
const FLOOD = loadFLOOD({});
const doc = fakeDoc();
const a = doc.createElement('i'); a.setAttribute('data-ico', 'rain');
const b = doc.createElement('i'); b.setAttribute('data-ico', 'nope');
FLOOD.mountIcons({ querySelectorAll: () => [a, b] });
assert.ok(/^<svg /.test(a.innerHTML) && a.className.indexOf('ico') >= 0, 'a placeholder receives the svg and the .ico class');
assert.strictEqual(b.innerHTML, '', 'an unknown name renders nothing; the adjacent text still reads fine');
""")


def test_every_icon_used_by_pages_exists():
    names = sorted({n for page in PAGES for pair in re.findall(r'data-ico="([a-z-]+)"|FLOOD\.icon\("([a-z-]+)"', page.read_text(encoding="utf-8")) for n in pair if n})
    _run_node("const FLOOD = loadFLOOD({}); const missing = " + json.dumps(names) +
              ".filter((n) => !FLOOD.icon(n));\nassert.deepStrictEqual(missing, [], 'pages reference unknown icon names: ' + missing.join(', '));")
