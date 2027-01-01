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


def test_icon_set_has_an_info_glyph():
    """侧栏与欢迎页的"关于/技术档案"入口原先用字符 ℹ(部分系统渲染成彩色 emoji), 改用站内 SVG。"""
    _run_node(r"""
const FLOOD = loadFLOOD({});
assert.ok(/^<svg [\s\S]*<\/svg>$/.test(FLOOD.icon('info')), 'an info icon belongs in the shared icon set');
""")


def test_prefers_reduced_motion_reads_the_media_query():
    """镜头飞行与地球自转是脚本驱动的, common.css 关掉 CSS 动画管不到它们; 页面脚本用这一个入口读系统偏好。"""
    _run_node(r"""
const on = loadFLOOD({ matchMedia: () => ({ matches: true }) });
assert.strictEqual(on.prefersReducedMotion(), true, 'the user asked for less motion');
const off = loadFLOOD({ matchMedia: () => ({ matches: false }) });
assert.strictEqual(off.prefersReducedMotion(), false);
assert.strictEqual(loadFLOOD({ matchMedia: () => { throw new Error('blocked'); } }).prefersReducedMotion(), false, 'a failing matchMedia must not break the page');
assert.strictEqual(loadFLOOD({}).prefersReducedMotion(), false, 'no matchMedia at all (old browsers, sandboxes) means motion is allowed');
""")


def test_init_folds_toggles_the_controlled_panel():
    """折叠器: <button data-fold aria-controls aria-expanded> 控制一个面板的 hidden; 找不到目标时静默跳过。"""
    _run_node(r"""
const targets = { links: { hidden: true } };
const doc = { readyState: 'loading', addEventListener: () => {}, querySelectorAll: () => [], querySelector: () => null,
              getElementById: (id) => targets[id] || null };
const FLOOD = loadFLOOD({ document: doc });
function Fold(controls, labels) {
  this.attrs = { 'aria-controls': controls, 'aria-expanded': 'false' }; this.handlers = {}; this.textContent = '说明';
  if (labels) { this.attrs['data-label-open'] = labels[0]; this.attrs['data-label-closed'] = labels[1]; this.textContent = labels[1]; }
  this.setAttribute = (k, v) => { this.attrs[k] = String(v); };
  this.getAttribute = (k) => (Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null);
  this.hasAttribute = (k) => Object.prototype.hasOwnProperty.call(this.attrs, k);
  this.addEventListener = (type, fn) => { this.handlers[type] = fn; };
  this.click = () => { if (this.handlers.click) this.handlers.click(); };
}
const a = new Fold('links'), b = new Fold('missing'), c = new Fold('links', ['收起', '展开']);
const made = FLOOD.initFolds({ querySelectorAll: () => [a, b, c] });
assert.ok(made.length === 2 && made[0] === a && made[1] === c, 'only buttons whose target exists are wired');
assert.strictEqual(c.textContent, '展开', 'a labelled fold shows the closed label while closed');
c.click();
assert.strictEqual(c.textContent, '收起', 'and the open label once open');
assert.strictEqual(a.textContent, '说明', 'folds without data-label-* keep whatever text they have');
a.click();
assert.strictEqual(targets.links.hidden, false, 'first click opens the panel');
assert.strictEqual(a.getAttribute('aria-expanded'), 'true');
a.click();
assert.strictEqual(targets.links.hidden, true, 'second click closes it again');
assert.strictEqual(a.getAttribute('aria-expanded'), 'false');
b.click();
assert.strictEqual(b.getAttribute('aria-expanded'), 'false', 'a button without a target does nothing');
""")


def test_every_icon_used_by_pages_exists():
    names = sorted({n for page in PAGES for pair in re.findall(r'data-ico="([a-z-]+)"|FLOOD\.icon\("([a-z-]+)"', page.read_text(encoding="utf-8")) for n in pair if n})
    _run_node("const FLOOD = loadFLOOD({}); const missing = " + json.dumps(names) +
              ".filter((n) => !FLOOD.icon(n));\nassert.deepStrictEqual(missing, [], 'pages reference unknown icon names: ' + missing.join(', '));")


# ---------------- getJSON: 全站统一的"取 JSON + 检查 r.ok"入口(2026-12-25 审计 P2-8) ----------------
_RESPOND = r"""
function withFetch(handler) { return loadFLOOD({ fetch: handler }); }
function jsonResponse(status, body) {
  return { ok: status < 400, status: status, json: function () { return Promise.resolve(body); } };
}
"""


def test_getjson_surfaces_the_server_error_message_on_http_errors():
    """4xx/5xx 时服务端的 JSON 错误体里是给用户看的说明("无 100 年水深栅格"等)。页面原先用裸 fetch().then(json)
    再判断 d.error, 能把这句话显示出来; getJSON 抛的却是 "HTTP 404 <url>" —— 页面迁到 getJSON 后提示会退化成一串状态码。"""
    _run_node(_RESPOND + """
const FLOOD = withFetch(() => Promise.resolve(jsonResponse(404, { error: '无 100 年水深栅格' })));
await assert.rejects(FLOOD.getJSON('/api/evacuation?return_period=100'),
  (e) => e.message === '无 100 年水深栅格' && e.httpStatus === 404 && e.serverMessage === true,
  'the server message is surfaced, the HTTP status is attached, and serverMessage marks errors whose text is safe to show as-is');
""")


def test_getjson_falls_back_to_the_status_line_without_a_usable_message():
    """错误体解析不出 JSON、或没有非空字符串的 error 字段时, 退回 "HTTP <状态码> <url>", 不吞掉失败;
    这类错误不是服务端给的说明(如反代返回的 HTML 错误页), 不带 serverMessage。"""
    _run_node(_RESPOND + """
const bodies = [
  { json: function () { return Promise.reject(new SyntaxError('<')); } },
  { json: function () { return Promise.resolve({}); } },
  { json: function () { return Promise.resolve({ error: { detail: 'x' } }); } },
  { json: function () { return Promise.resolve({ error: '' }); } }
];
for (const body of bodies) {
  const FLOOD = withFetch(() => Promise.resolve(Object.assign({ ok: false, status: 502 }, body)));
  await assert.rejects(FLOOD.getJSON('/api/x'), (e) => e.message === 'HTTP 502 /api/x' && e.httpStatus === 502 && !e.serverMessage);
}
""")


def test_getjson_passes_request_options_and_keeps_the_abort_signal():
    """/api/auth/me 这类请求要带请求头: getJSON 的选项(可作第二个参数)原样交给 fetch, 同时不丢超时用的 signal。"""
    _run_node(_RESPOND + """
const calls = [];
const FLOOD = withFetch((url, init) => { calls.push([url, init]); return Promise.resolve(jsonResponse(200, { role: 'admin' })); });
const data = await FLOOD.getJSON('/api/auth/me', { headers: { 'x-auth-token': 't0' } });
assert.deepStrictEqual(plain(data), { role: 'admin' });
assert.strictEqual(calls[0][1].headers['x-auth-token'], 't0', 'custom headers must reach fetch');
assert.ok(calls[0][1].signal, 'the abort signal must survive alongside options');
await FLOOD.getJSON('/api/auth/me', 1000, { headers: { 'x-auth-token': 't1' } });
assert.strictEqual(calls[1][1].headers['x-auth-token'], 't1', 'timeout and options can be given together');
assert.ok(calls[1][1].signal);
""")


def test_getjson_still_times_out_and_reports_it():
    """回归保护: 超时(默认 15s, 可指定)仍然生效, 以"请求超时"报错, 而不是无限等待。"""
    _run_node("""
const FLOOD = loadFLOOD({ fetch: function (url, init) {
  return new Promise(function (resolve, reject) {
    init.signal.addEventListener('abort', function () { const e = new Error('aborted'); e.name = 'AbortError'; reject(e); });
  });
} });
await assert.rejects(FLOOD.getJSON('/slow', 5), (e) => e.message === '请求超时: /slow');
""")


# ---------------- latestRequest: "只认最后一次请求"(2026-12-25 审计 Phase 4) ----------------
def test_latest_request_only_the_newest_token_is_current():
    """begin() 发令牌, 只有最新令牌 isLatest(); invalidate()(切换模式/清空结果)让在途响应全部过期; 各守卫互不影响。"""
    _run_node("""
const FLOOD = loadFLOOD({});
const g = FLOOD.latestRequest();
const a = g.begin(), b = g.begin();
assert.strictEqual(g.isLatest(a), false, 'an older token is stale once a newer request began');
assert.strictEqual(g.isLatest(b), true);
g.invalidate();
assert.strictEqual(g.isLatest(b), false, 'invalidating drops every in-flight response');
const other = FLOOD.latestRequest();
const c = other.begin();
assert.strictEqual(g.isLatest(c), false, 'tokens from another guard never count as current here');
assert.strictEqual(other.isLatest(c), true, 'and invalidating one guard leaves another untouched');
""")


def test_latest_request_drops_a_stale_response_that_arrives_last():
    """疏散分析连点的竞争: 先发的请求后到, 不得覆盖后发先到的结果 —— 与页面里 stormSeq / onlineSeq 同一思路。"""
    _run_node(_RESPOND + """
const pending = [];
const FLOOD = withFetch((url) => new Promise((resolve) => pending.push(() => resolve(jsonResponse(200, { id: url })))));
const guard = FLOOD.latestRequest();
const applied = [];
function run(id) {
  const token = guard.begin();
  return FLOOD.getJSON(id).then((d) => { if (guard.isLatest(token)) applied.push(d.id); });
}
const first = run('first'), second = run('second');
pending[1](); await second;          // 后发的先到
pending[0](); await first;           // 先发的后到
assert.deepStrictEqual(applied, ['second'], 'only the newest request may apply its result');
""")
