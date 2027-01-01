# -*- coding: utf-8 -*-
"""欢迎页开机序列(frontend/assets/welcome.js)的行为级回归测试: 用 node 在沙箱里真实执行脚本
(未安装 node 时整组跳过)。

welcome.js 借鉴 dsh-startup-screen 的"技术档案"机框语汇: 黑幕品牌 → 地球入轨自转 → 准星锁定广州 →
点「前往模拟」后两段式飞到广州 → 揭幕跳转地图页。与 DOM / Cesium 耦合的胶水不在这里测;
沙箱里没有 document, 脚本只暴露 window.FLOODIntro 上的纯函数, 这些函数决定了版式与镜头的数值:
  - 逐字渐显用 opacity 不用截断(居中排版不会左右抖), 空格不占错峰计数;
  - 环形准星两段弧的缺口必须留在正下方 6 点钟, 不压底部字幕;
  - 两段飞行的终点必须与地图页 HOME_POSE 同方向(heading -22° / pitch -42°), 且注视同一地面点(广州塔);
  - 音效在用户手势之前一个音都不能出(浏览器自动播放策略), 没有 WebAudio 时静默;
  - 时间线支持跳过与整体释放, 速度缩放有上下限。"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WELCOME_JS = ROOT / "frontend" / "assets" / "welcome.js"

_HARNESS = r"""
'use strict';
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const src = fs.readFileSync(__WELCOME__, 'utf8');
// 没有 document 的沙箱: welcome.js 只暴露纯函数(window.FLOODIntro), 不碰 DOM 与 Cesium
function loadIntro(stubs) {
  const ctx = Object.assign({ console: console, setTimeout: setTimeout, clearTimeout: clearTimeout }, stubs || {});
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(src, ctx, { filename: 'welcome.js' });
  return ctx.FLOODIntro;
}
const tick = (ms) => new Promise((r) => setTimeout(r, ms || 30));
// 沙箱里创建的数组与本 realm 的数组原型不同, deepStrictEqual 会判不等: 断言前转成普通值
const plain = (x) => JSON.parse(JSON.stringify(x));
(async () => {
__BODY__
})().then(() => console.log('OK'), (e) => { console.error((e && e.stack) || String(e)); process.exit(1); });
"""

_FADE = r"""
function fade(text, stagger) {
  return plain(loadIntro({}).typePlan(text, stagger).map(function (p) { return [p.ch, p.delay]; }));
}
"""

_ARC = r"""
const arc = loadIntro({}).arcPath(200, 200, 150, 215, 505);
"""

_POSE = r"""
const ground = { lon: 113.3192, lat: 23.109 };   // 广州塔: 与 index.html HOME_POSE 注视的地面点一致
"""

_FLIGHT = r"""
const intro = loadIntro({});
const plan = function (o) { return intro.flightPlan(Object.assign({ ground: { lon: 113.3192, lat: 23.109 }, height: 35000,
  rotateHeight: 14e6, speed: 1, reduced: false }, o || {})); };
"""

_FAKE_AUDIO = r"""
function FakeAC() { this.currentTime = 0; this.destination = {}; this.osc = []; }
FakeAC.prototype.createOscillator = function () {
  const o = { type: 'sine', started: false, f0: 0, f1: 0,
    frequency: { setValueAtTime: function (f) { o.f0 = f; }, exponentialRampToValueAtTime: function (f) { o.f1 = f; } },
    start: function () { o.started = true; }, stop: function () {}, connect: function () {} };
  this.osc.push(o); return o;
};
FakeAC.prototype.createGain = function () {
  return { gain: { setValueAtTime: function () {}, exponentialRampToValueAtTime: function () {} }, connect: function () {} };
};
"""


def _run_node(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node, 无法执行前端行为测试")
    script = _HARNESS.replace("__WELCOME__", json.dumps(str(WELCOME_JS))).replace("__BODY__", body)
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------- 逐字渐显 ----------------
def test_type_in_fades_each_character_with_a_staggered_delay():
    """参考片的 typeIn: 每个字一个 span, 用 transition-delay 错峰渐显; 居中排版不会因为字数变化而左右抖动。"""
    _run_node(_FADE + """
assert.deepStrictEqual(fade('AB CD', 10), [['A', 0], ['B', 10], ['\\u00a0', null], ['C', 20], ['D', 30]],
  'every glyph gets a delay of index × stagger; spaces stay in place without consuming a step');
assert.deepStrictEqual(fade('', 10), [], 'nothing to type');
assert.deepStrictEqual(fade('广州', 46), [['广', 0], ['州', 46]], 'CJK glyphs fade one by one too');
""")


# ---------------- 环形准星 ----------------
def test_reticle_arc_leaves_its_gap_at_six_oclock():
    """300° 的弧从 215° 到 505°: 两个端点都必须落在圆心以下(缺口居中在正下方), 底部字幕永远不会被弧压到。"""
    _run_node(_ARC + """
assert.ok(arc.y0 > 200 && arc.y1 > 200, 'both arc ends sit below the centre (gap at six o clock)');
assert.ok(Math.abs(arc.x0 - (200 - 150 * Math.cos(55 * Math.PI / 180))) < 0.01, 'start point at 215 degrees clockwise from 12');
assert.ok(Math.abs(arc.y0 - (200 + 150 * Math.sin(55 * Math.PI / 180))) < 0.01, 'angles are measured clockwise from 12');
assert.strictEqual(arc.large, 1, 'a 290° span needs the large-arc flag');
assert.ok(/^M113\\.96 322\\.87 A150 150 0 1 1 286\\.04 322\\.87$/.test(arc.d), 'path data: M x0 y0 A r r 0 large 1 x1 y1');
assert.strictEqual(loadIntro({}).arcPath(0, 0, 10, 0, 90).large, 0, 'a short arc clears the large-arc flag');
""")


# ---------------- 时间线 ----------------
def test_timeline_scales_waits_and_releases_on_skip():
    _run_node(r"""
const intro = loadIntro({});
const fast = intro.createTimeline({ speed: 2 });
let t0 = Date.now();
await fast.wait(200);
const dt = Date.now() - t0;
assert.ok(dt >= 50 && dt < 190, '200ms at 2× resolves in about 100ms (got ' + dt + 'ms)');
const pending = fast.wait(100000);
fast.skip();
await pending;
assert.strictEqual(fast.skipped, true, 'skip marks the timeline and releases pending waits immediately');
assert.strictEqual(await fast.wait(100000), undefined, 'after skip every wait resolves at once');
const slow = intro.createTimeline({ speed: 1 });
const q = slow.wait(100000);
slow.releaseAll();
await q;
assert.strictEqual(slow.skipped, false, 'releaseAll frees waiters (for teardown) without claiming a skip');
assert.strictEqual(intro.scaledMs(1000, 2), 500);
assert.strictEqual(intro.scaledMs(333, 1), 333);
assert.strictEqual(intro.clampSpeed(10), 3);
assert.strictEqual(intro.clampSpeed(0.1), 0.35);
assert.strictEqual(intro.clampSpeed('2'), 2);
assert.strictEqual(intro.clampSpeed(undefined), 1, 'a missing speed is normal speed');
assert.strictEqual(intro.clampSpeed('abc'), 1);
assert.strictEqual(intro.stepCount(1, 3, 'INIT'), '[ 01 / 03 ] INIT');
assert.strictEqual(intro.stepCount(3, 3, 'LOCK'), '[ 03 / 03 ] LOCK');
""")


# ---------------- 镜头: 俯冲终点与两段飞行 ----------------
def test_dive_pose_looks_at_the_ground_point_from_the_requested_height():
    """相机位置 = 注视点沿视线反方向后退 height/tan(pitch); 地图页 HOME_POSE 用同样几何注视广州塔。"""
    _run_node(_POSE + """
const intro = loadIntro({});
const straight = intro.divePose(ground, 35000, -22, -90);
assert.deepStrictEqual(plain(straight), { lon: ground.lon, lat: ground.lat, height: 35000 }, 'looking straight down = directly above');
const p = intro.divePose(ground, 35000, -22, -42);
assert.ok(Math.abs(p.lon - 113.4614) < 0.01 && Math.abs(p.lat - 22.7852) < 0.01,
  'heading -22° / pitch -42° from 35km puts the camera south-east of the target (got ' + p.lon + ', ' + p.lat + ')');
assert.strictEqual(p.height, 35000);
assert.strictEqual(p.lon > ground.lon, true, 'camera is east of the target');
assert.strictEqual(p.lat < ground.lat, true, 'and south of it');
const eq = intro.divePose({ lon: 0, lat: 0 }, 1000, 0, -45);
assert.ok(Math.abs(eq.lon) < 1e-9 && Math.abs(eq.lat + 1000 / 111320) < 1e-9, 'heading 0: the camera sits due south at 1000/111320 degrees');
""")


def test_flight_plan_rotates_to_the_target_then_dives_in_the_map_pages_direction():
    """两段式: 先在原高度绕到目标正上方(纯旋转), 再俯冲; 终点方向与 index.html 的 HOME_POSE 一致, 换页后读起来像继续下降。"""
    _run_node(_FLIGHT + """
const two = plan();
assert.deepStrictEqual(plain(two.legs.map(function (l) { return l.kind; })), ['rotate', 'dive']);
assert.deepStrictEqual(plain(two.legs[0].destination), { lon: 113.3192, lat: 23.109, height: 14e6 }, 'rotate leg keeps the current altitude');
assert.deepStrictEqual(plain(two.legs[0].orientation), { heading: 0, pitch: -90, roll: 0 }, 'looking straight down while the globe turns underneath');
assert.strictEqual(two.legs[0].duration, 1200);
assert.deepStrictEqual(plain(two.legs[1].orientation), { heading: -22, pitch: -42, roll: 0 }, 'dive leg matches HOME_POSE');
assert.ok(Math.abs(two.legs[1].destination.lon - 113.4614) < 0.01, 'dive ends at the pose that looks at Canton Tower');
assert.strictEqual(two.legs[1].duration, 2600);
const fast = plan({ speed: 2 });
assert.deepStrictEqual(plain(fast.legs.map(function (l) { return l.duration; })), [600, 1300], 'durations follow the speed setting');
const still = plan({ reduced: true });
assert.strictEqual(still.legs.length, 1, 'reduced motion: a single placement, no flight');
assert.strictEqual(still.legs[0].kind, 'set');
assert.strictEqual(still.legs[0].duration, 0);
assert.deepStrictEqual(plain(still.legs[0].orientation), { heading: -22, pitch: -42, roll: 0 });
""")


def test_apparent_globe_radius_projects_the_limb_into_pixels():
    """准星环要绕着地球轮廓画: 从 14000km 高、60° 视场看, 地球轮廓在 1000px 高的画布上半径约 285px。"""
    _run_node(r"""
const r = loadIntro({}).apparentRadiusPx(14e6, 60, 1000, 6378137);
assert.ok(Math.abs(r - 285) < 3, 'limb radius in px (got ' + r + ')');
assert.ok(loadIntro({}).apparentRadiusPx(14e6, 60, 500, 6378137) < r, 'a shorter viewport shows a smaller globe');
assert.ok(loadIntro({}).apparentRadiusPx(20e6, 60, 1000, 6378137) < r, 'farther away shows a smaller globe');
""")


# ---------------- 底图 ----------------
def test_imagery_plan_pairs_the_offline_globe_with_an_optional_tianditu_overlay():
    """离线 NaturalEarthII 打底(首帧即有、零联网); 配置了天地图 key 才叠加影像, 俯冲时变清晰, 失败无感。"""
    _run_node(r"""
const intro = loadIntro({});
const off = intro.imageryPlan(false), on = intro.imageryPlan(true);
assert.strictEqual(off.offline, 'Assets/Textures/NaturalEarthII');
assert.strictEqual(off.overlay, null, 'no key → nothing to overlay');
assert.strictEqual(on.offline, 'Assets/Textures/NaturalEarthII');
assert.strictEqual(on.overlay, 'img');
assert.strictEqual(intro.imageryPlan(undefined).overlay, null, 'a missing key is treated as no key');
assert.strictEqual(intro.imageryPlan('').overlay, null, 'so is an empty key');
""")


# ---------------- 音效 ----------------
def test_sfx_stays_silent_until_a_user_gesture_unlocks_audio():
    """浏览器要求先有一次点击才准出声: 之前连 AudioContext 都不创建; 没有 WebAudio 或被禁用时全部静默。"""
    _run_node(_FAKE_AUDIO + r"""
const intro = loadIntro({});
const ac = new FakeAC(); let made = 0;
const sfx = intro.createSfx({ AudioContext: function () { made++; return ac; }, enabled: true });
assert.strictEqual(sfx.confirm(), false, 'silent before unlock');
assert.strictEqual(sfx.rise(2), false);
assert.strictEqual(made, 0, 'no AudioContext is created before the first gesture');
sfx.unlock();
assert.strictEqual(made, 1, 'unlock creates the context inside the gesture');
sfx.unlock();
assert.strictEqual(made, 1, 'unlock is idempotent');
assert.strictEqual(sfx.confirm(), true);
assert.strictEqual(ac.osc.length, 2, 'the confirm sound is two tones');
assert.ok(ac.osc[0].started && ac.osc[1].started, 'both tones are started');
assert.ok(ac.osc[1].f0 > ac.osc[0].f0, 'rising pair');
sfx.rise(2);
assert.strictEqual(ac.osc.length, 3, 'the rise is one gliding tone');
assert.ok(ac.osc[2].f1 > ac.osc[2].f0, 'it glides upward');
const none = intro.createSfx({ AudioContext: undefined, enabled: true });
none.unlock();
assert.strictEqual(none.confirm(), false, 'no WebAudio → no-op, no throw');
assert.strictEqual(none.rise(1), false);
const off = intro.createSfx({ AudioContext: function () { return ac; }, enabled: false });
off.unlock();
assert.strictEqual(off.confirm(), false, 'disabled → silent');
assert.strictEqual(ac.osc.length, 3, 'and nothing was scheduled');
""")


def test_intro_constants_match_the_map_page():
    """欢迎页的落点与跳转目标写死在常量里: 注视广州塔、方向与 index.html HOME_POSE 一致, 前往 index.html。"""
    _run_node(r"""
const intro = loadIntro({});
assert.deepStrictEqual(plain(intro.TARGET), { lon: 113.3192, lat: 23.109, name: '广州' });
assert.deepStrictEqual(plain(intro.HOME), { heading: -22, pitch: -42, roll: 0 });
assert.strictEqual(intro.ENTER_URL, 'index.html');
assert.deepStrictEqual(plain(intro.STEPS), ['INIT', 'ORBIT', 'LOCK']);
""")


def test_height_for_a_target_limb_radius_inverts_the_projection():
    """想让地球轮廓半径等于目标像素, 相机该离地多高: apparentRadiusPx 的反函数。
    fovDim 是视场角作用的那条边(Cesium 的 fov 作用于宽高中较大的一条), 窄屏上据此把地球推远一点。"""
    _run_node(r"""
const intro = loadIntro({});
const h = intro.heightForRadius(285, 60, 1000, 6378137);
assert.ok(Math.abs(h - 14e6) < 0.3e6, 'inverse of the 14000km example (got ' + h + ')');
const back = intro.apparentRadiusPx(intro.heightForRadius(200, 60, 1920, 6378137), 60, 1920, 6378137);
assert.ok(Math.abs(back - 200) < 0.01, 'round trip: radius → height → radius');
assert.strictEqual(intro.heightForRadius(0, 60, 1000), 0, 'degenerate target → 0');
assert.strictEqual(intro.heightForRadius(200, 60, 0), 0, 'degenerate viewport → 0');
""")


# ---------------- 语音播报(进入欢迎页: 英文欢迎 + 中文系统名, 沉稳女声) ----------------
_VOICES = r"""
const voices = [
  { name: 'Microsoft Huihui Desktop - Chinese (Mainland)', lang: 'zh-CN' },
  { name: 'Microsoft Yunxi Desktop - Chinese (Mainland)', lang: 'zh-CN' },            // 男声
  { name: 'Microsoft Xiaoxiao Online (Natural) - Chinese (Mainland)', lang: 'zh-CN' },
  { name: 'Microsoft David Desktop - English (United States)', lang: 'en-US' },       // 男声
  { name: 'Microsoft Zira Desktop - English (United States)', lang: 'en-US' },
  { name: 'Microsoft Aria Online (Natural) - English (United States)', lang: 'en-US' },
  { name: 'Microsoft Sonia Online (Natural) - English (United Kingdom)', lang: 'en-GB' },
];
"""

_FAKE_TTS = r"""
function fakeTTS(mode) {
  const said = [];
  const synth = { cancelled: 0, speak: function (u) { said.push(u); if (mode === 'start') setTimeout(function () { u.onstart && u.onstart(); }, 0); } ,
    cancel: function () { synth.cancelled++; said.forEach(function (u) { if (u.onerror) u.onerror({ error: 'interrupted' }); }); } };
  function U() {}
  return { synth: synth, U: U, said: said };
}
"""


def test_voice_lines_and_defaults():
    """台词只有英文欢迎句(TTS 友好, 把 · 换成逗号) —— 2026-01-01 用户要求去掉中文句、只留英文女声; 沉稳: 语速 0.92、音调 0.9。"""
    _run_node(r"""
const intro = loadIntro({});
assert.deepStrictEqual(plain(intro.LINES), [
  { lang: 'en-US', text: 'Welcome to Urban Rainfall-Flood Visualization, Guangzhou.' }]);
assert.strictEqual(intro.VOICE_RATE, 0.92);
assert.strictEqual(intro.VOICE_PITCH, 0.9);
assert.strictEqual(intro.VOICE_TRY_MS, 600);
assert.strictEqual(intro.VOICE_GATE_MS, 8000);
""")


def test_pick_voice_prefers_a_natural_female_voice_for_the_language():
    """"女性电子音"靠挑音色实现: 同一语言里优先神经/在线音色, 其次女声, 男声降权; 没有该语言的音色才返回 null。"""
    _run_node(_VOICES + r"""
const intro = loadIntro({});
const zh = intro.pickVoice(voices, 'zh-CN');
assert.strictEqual(zh.name, 'Microsoft Xiaoxiao Online (Natural) - Chinese (Mainland)', 'natural beats plain desktop voices');
const en = intro.pickVoice(voices, 'en-US');
assert.strictEqual(en.name, 'Microsoft Aria Online (Natural) - English (United States)', 'natural + female wins for English too');
const plainOnly = voices.filter(function (v) { return v.name.indexOf('Online') < 0; });
assert.strictEqual(intro.pickVoice(plainOnly, 'en-US').name, 'Microsoft Zira Desktop - English (United States)', 'without online voices the female desktop voice beats David');
assert.strictEqual(intro.pickVoice(voices, 'fr-FR'), null, 'no voice for the language → null');
assert.strictEqual(intro.pickVoice([], 'zh-CN'), null);
assert.strictEqual(intro.pickVoice(null, 'zh-CN'), null, 'getVoices() may be missing entirely');
// 只有男声时也给出一个(总比没声好), 但不跨语言
assert.strictEqual(intro.pickVoice([{ name: 'Microsoft Yunxi Desktop', lang: 'zh-CN' }], 'zh-CN').name, 'Microsoft Yunxi Desktop');
assert.strictEqual(intro.pickVoice([{ name: 'Microsoft David Desktop', lang: 'en-US' }], 'zh-CN'), null);
""")


def test_create_voice_speaks_with_the_chosen_voice_and_reports_start():
    """TTS 封装: 按 LINES 的语言设 lang / 语速 / 音调并挂上挑好的音色; 开口 → true; 没有 TTS 能力 → false;
    被浏览器按"首次交互前不出声"拦下时 onerror 报 not-allowed → 'blocked'(调用方据此弹点按提示); cancel 真的取消。"""
    _run_node(_VOICES + _FAKE_TTS + r"""
const intro = loadIntro({});
const f = fakeTTS('start');
f.synth.getVoices = function () { return voices; };
const v = intro.createVoice({ speechSynthesis: f.synth, SpeechSynthesisUtterance: f.U, rate: intro.VOICE_RATE, pitch: intro.VOICE_PITCH });
assert.strictEqual(v.available(), true);
const started = await v.speak(intro.LINES[0]);
assert.strictEqual(started, true, 'resolves true once the utterance actually starts');
const u = f.said[0];
assert.strictEqual(u.lang, 'en-US'); assert.strictEqual(u.text, intro.LINES[0].text);
assert.strictEqual(u.rate, 0.92); assert.strictEqual(u.pitch, 0.9);
assert.strictEqual(u.voice.name, 'Microsoft Aria Online (Natural) - English (United States)');
await v.speak({ lang: 'zh-CN', text: '测试' });          // 按语言挑音色的能力仍在(即便台词目前只有英文)
assert.strictEqual(f.said[1].voice.name, 'Microsoft Xiaoxiao Online (Natural) - Chinese (Mainland)');
v.cancel();
assert.strictEqual(f.synth.cancelled, 1);
const none = intro.createVoice({});
assert.strictEqual(none.available(), false);
assert.strictEqual(await none.speak(intro.LINES[0]), false, 'no Web Speech API → false at once, no throw');
none.cancel();
const blocked = fakeTTS('never');
blocked.synth.getVoices = function () { return voices; };
blocked.synth.speak = function (u) { setTimeout(function () { u.onerror({ error: 'not-allowed' }); }, 0); };
assert.strictEqual(await intro.createVoice({ speechSynthesis: blocked.synth, SpeechSynthesisUtterance: blocked.U }).speak(intro.LINES[0]), 'blocked');
const silent = fakeTTS('never');
silent.synth.getVoices = function () { return voices; };
const never = intro.createVoice({ speechSynthesis: silent.synth, SpeechSynthesisUtterance: silent.U }).speak(intro.LINES[0]);
let settled = false; never.then(function () { settled = true; });
await tick(60);
assert.strictEqual(settled, false, 'a silently blocked utterance never resolves: the caller must race a timeout');
""")
