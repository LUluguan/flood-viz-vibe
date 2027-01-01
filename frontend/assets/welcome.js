/* ============================================================================
 * welcome.js — 欢迎页开机序列(浏览器端, 零依赖)
 * ----------------------------------------------------------------------------
 * 版式与手法借鉴 dsh-startup-screen(MIT © 沈宏宏)的"技术档案"机框语汇:
 *   第一幕  黑幕品牌(字距收紧 + 扫光)
 *   第二幕  地球入轨: 星空盒 + 大气辉光, 缓慢自转; 主标题逐字渐显, 英文等宽副标题
 *   第三幕  准星锁定广州, 「前往模拟」出现
 *   点击后  两段式飞行: 先在原高度绕到广州正上方(纯旋转), 再俯冲到与地图页 HOME_POSE 同方向的
 *           高处; 色散 → 光晕 + 光条 → 跳转 index.html(地图页在 5km 处接住, 读起来像继续下降)
 *
 * 本文件分两层: 上半部分是不碰 DOM / Cesium 的纯函数(window.FLOODIntro, tests/test_welcome_behavior.py
 * 在 node 沙箱里直接跑); 下半部分 boot() 是浏览器胶水, 只在页面带 #introRoot 时启动。
 * 色彩沿用项目令牌(--accent 浅蓝), 不照搬参考的橙色: 橙色在防汛语境里会被读成"橙色预警"。
 * ========================================================================== */
(function (global) {
  'use strict';

  // 三幕: 黑幕自检 → 地球入轨 → 目标锁定
  var STEPS = ['INIT', 'ORBIT', 'LOCK'];
  // 注视点: 广州塔(113.3192, 23.109) —— 与 index.html HOME_POSE 注视的地面点是同一个
  var TARGET = { lon: 113.3192, lat: 23.109, name: '广州' };
  // 与 index.html HOME_POSE 同方向(heading -22° / pitch -42°): 欢迎页俯冲终点与地图页初始视角对齐
  var HOME = { heading: -22, pitch: -42, roll: 0 };
  var ENTER_URL = 'index.html';
  var EARTH_R = 6378137;        // WGS84 长半轴(m)
  var M_PER_DEG = 111320;       // 1° 纬度 ≈ 111.32km

  /* ── 纯函数 ───────────────────────────────────────────────────────────── */

  // 速度缩放: 0.35–3 倍, 非法值回 1(与参考片同一范围)
  function clampSpeed(s) {
    var n = Number(s);
    if (!isFinite(n) || n <= 0) return 1;
    return Math.min(3, Math.max(0.35, n));
  }
  function scaledMs(base, speed) { return Math.round(base / clampSpeed(speed)); }

  function stepCount(i, total, code) {
    var pad = function (n) { return (n < 10 ? '0' : '') + n; };
    return '[ ' + pad(i) + ' / ' + pad(total) + ' ] ' + code;
  }

  /** 逐字渐显: 每个字一段 {ch, delay}. 用 opacity 不用截断 —— 居中排版不会因为字数变化而左右抖动。
      空格原样占位(\u00a0, delay 为 null), 不消耗错峰计数。 */
  function typePlan(text, stagger) {
    var out = [], n = 0;
    for (var i = 0; i < text.length; i++) {
      var ch = text.charAt(i);
      if (ch === ' ') { out.push({ ch: '\u00a0', delay: null }); continue; }
      out.push({ ch: ch, delay: n * stagger });
      n++;
    }
    return out;
  }

  /** SVG 弧: 角度从 12 点钟顺时针量. 参考片的准星取 215°→505°(290°), 两端都落在圆心以下,
      缺口居中在正下方 6 点钟 —— 底部字幕永远不会被弧压到。 */
  function arcPath(cx, cy, r, a0, a1) {
    var rad = function (d) { return (d - 90) * Math.PI / 180; };
    var x0 = cx + r * Math.cos(rad(a0)), y0 = cy + r * Math.sin(rad(a0));
    var x1 = cx + r * Math.cos(rad(a1)), y1 = cy + r * Math.sin(rad(a1));
    var large = (a1 - a0) > 180 ? 1 : 0;
    return { d: 'M' + x0.toFixed(2) + ' ' + y0.toFixed(2) + ' A' + r + ' ' + r + ' 0 ' + large + ' 1 ' + x1.toFixed(2) + ' ' + y1.toFixed(2) + '',
             x0: x0, y0: y0, x1: x1, y1: y1, large: large };
  }

  /** 时间线: wait(ms) 按速度缩放; skip() 立刻放行所有等待(之后每个 wait 都立即 resolve);
      releaseAll() 只释放等待者(收尾用), 不算跳过。 */
  function createTimeline(o) {
    var speed = clampSpeed(o && o.speed), timers = [], waiters = [];
    var api = { skipped: false };
    function releaseAll() {
      timers.forEach(function (t) { clearTimeout(t); });
      timers = [];
      waiters.slice().forEach(function (w) { w(); });
      waiters = [];
    }
    api.wait = function (base) {
      return new Promise(function (resolve) {
        if (api.skipped) return resolve();
        var done = false;
        function fin() {
          if (done) return;
          done = true;
          var i = waiters.indexOf(fin);
          if (i >= 0) waiters.splice(i, 1);
          resolve();
        }
        timers.push(setTimeout(fin, Math.max(0, scaledMs(base, speed))));
        waiters.push(fin);
      });
    };
    api.skip = function () { api.skipped = true; releaseAll(); };
    api.releaseAll = releaseAll;
    return api;
  }

  /** 俯冲相机位置: 从 height 高、以 heading/pitch 看向 ground, 相机在注视点"后方" height/tan(pitch) 处。
      index.html 的 HOME_POSE(5km, -22°/-42°)用同一几何注视广州塔, 这里只是把它抬到更高处。 */
  function divePose(ground, height, headingDeg, pitchDeg) {
    var p = Math.abs(pitchDeg);
    if (p >= 90) return { lon: ground.lon, lat: ground.lat, height: height };
    var dist = height / Math.tan(p * Math.PI / 180);
    var h = headingDeg * Math.PI / 180;
    var north = dist * Math.cos(h), east = dist * Math.sin(h);   // 注视点在相机前方的位移
    var mPerDegLon = M_PER_DEG * Math.cos(ground.lat * Math.PI / 180);
    return { lon: ground.lon - east / mPerDegLon, lat: ground.lat - north / M_PER_DEG, height: height };
  }

  /** 两段飞行: rotate(原高度、正上方、俯视) → dive(HOME_POSE 同方向). 减少动效时只给一条 set。 */
  function flightPlan(o) {
    var home = o.home || HOME;
    var dive = { kind: 'dive', destination: divePose(o.ground, o.height, home.heading, home.pitch),
                 orientation: { heading: home.heading, pitch: home.pitch, roll: home.roll },
                 duration: scaledMs(2600, o.speed) };
    if (o.reduced) return { legs: [{ kind: 'set', destination: dive.destination, orientation: dive.orientation, duration: 0 }] };
    var rotate = { kind: 'rotate', destination: { lon: o.ground.lon, lat: o.ground.lat, height: o.rotateHeight },
                   orientation: { heading: 0, pitch: -90, roll: 0 }, duration: scaledMs(1200, o.speed) };
    return { legs: [rotate, dive] };
  }

  /** 地球轮廓在画布上的像素半径(透视投影): sin α = R/d, 轮廓落在 tan α / tan(fov/2) 处。
      fovDimPx 是视场角作用的那条边(Cesium 的 fov 作用于宽高中较大的一条)。准星环按它绕着地球画。 */
  function apparentRadiusPx(cameraHeight, fovDeg, fovDimPx, earthRadius) {
    var R = earthRadius || EARTH_R, d = R + cameraHeight;
    if (!(d > R) || !(fovDimPx > 0)) return 0;
    var tanA = Math.tan(Math.asin(R / d));
    return tanA / Math.tan(fovDeg * Math.PI / 360) * (fovDimPx / 2);
  }

  /** 上式的反函数: 想让轮廓半径等于 targetPx, 相机该离地多高。窄屏上用它把地球推远一点。 */
  function heightForRadius(targetPx, fovDeg, fovDimPx, earthRadius) {
    var R = earthRadius || EARTH_R;
    if (!(targetPx > 0) || !(fovDimPx > 0)) return 0;
    var tanA = targetPx / (fovDimPx / 2) * Math.tan(fovDeg * Math.PI / 360);
    var sinA = tanA / Math.sqrt(1 + tanA * tanA);
    return R / sinA - R;
  }

  /** 底图计划: 离线 NaturalEarthII 打底(首帧即有、零联网); 有天地图 key 才叠加影像(俯冲时变清晰, 失败无感)。 */
  function imageryPlan(tdtKey) {
    return { offline: 'Assets/Textures/NaturalEarthII', overlay: tdtKey ? 'img' : null };
  }

  /** 音效(WebAudio 现场合成, 无音频文件): 浏览器要求先有用户手势才准出声, 所以 unlock() 之前
      连 AudioContext 都不建; 没有 WebAudio 或 enabled=false 时全部静默、不抛。 */
  function createSfx(o) {
    o = o || {};
    var AC = o.AudioContext, enabled = o.enabled !== false, ctx = null;
    function tone(freq, dur, type, gain, delay, glideTo, glideDur) {
      if (!enabled || !ctx) return false;
      try {
        var c = ctx, t0 = c.currentTime + (delay || 0);
        var osc = c.createOscillator(), g = c.createGain();
        osc.type = type || 'sine';
        osc.frequency.setValueAtTime(freq, t0);
        if (glideTo) osc.frequency.exponentialRampToValueAtTime(glideTo, t0 + (glideDur || dur));
        g.gain.setValueAtTime(0.0001, t0);
        g.gain.exponentialRampToValueAtTime(gain, t0 + Math.min(0.02, dur * 0.3));
        g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
        osc.connect(g); g.connect(c.destination);
        osc.start(t0); osc.stop(t0 + dur + 0.03);
        return true;
      } catch (e) { return false; }
    }
    return {
      // 必须在用户手势(点击/按键)的调用栈里调用, 否则浏览器会拒绝
      unlock: function () {
        if (!enabled || typeof AC !== 'function') return false;
        if (!ctx) ctx = new AC();
        if (ctx.state === 'suspended' && typeof ctx.resume === 'function') ctx.resume();
        return true;
      },
      // 点击「前往模拟」: 一记上行双音
      confirm: function () {
        var a = tone(660, 0.09, 'triangle', 0.07, 0);
        var b = tone(990, 0.17, 'triangle', 0.055, 0.085);
        return !!(a || b);
      },
      // 俯冲期间: 一段低音上滑
      rise: function (seconds) {
        var s = seconds || 1;
        return tone(180, s, 'sine', 0.03, 0, 880, s);
      }
    };
  }

  /* ── 语音播报(Web Speech API, 无音频文件) ─────────────────────────────────
   * 进入欢迎页: 一句英文欢迎, 沉稳女声(语速 0.92 / 音调 0.9)。
   * 浏览器禁止首次交互前出声: speak() 被拦时 onerror 报 not-allowed → 'blocked'(有的浏览器什么都不报,
   * 调用方用 VOICE_TRY_MS 超时兜底), 由页面弹「点按任意处开始」再播。 */
  var LINES = [
    { lang: 'en-US', text: 'Welcome to Urban Rainfall-Flood Visualization, Guangzhou.' }
  ];
  var VOICE_RATE = 0.92;
  var VOICE_PITCH = 0.9;
  var VOICE_TRY_MS = 600;         // 试播后等这么久还没开口就当作被拦
  var VOICE_GATE_MS = 8000;       // 提示点按后最多等这么久, 不点就静默继续
  var VOICE_NATURAL = ['natural', 'neural', 'online', 'premium', 'enhanced', 'siri', 'google'];
  var VOICE_FEMALE = ['aria', 'jenny', 'michelle', 'emma', 'ava', 'libby', 'sonia', 'maisie', 'zira', 'samantha',
    'karen', 'moira', 'tessa', 'victoria', 'serena', 'allison', 'susan', 'fiona', 'hazel', 'female', 'woman',
    'xiaoxiao', 'xiaoyi', 'xiaomo', 'huihui', 'yaoyao', '晓晓', '晓伊', '慧慧', '瑶瑶'];
  var VOICE_MALE = ['david', 'mark', 'guy', 'ryan', 'george', 'daniel', 'alex', 'fred', 'male', 'yunxi', 'yunjian',
    'yunyang', 'kangkang', '云希', '云健', '云扬', '康康'];

  function hits(name, list) {
    for (var i = 0; i < list.length; i++) if (name.indexOf(list[i]) !== -1) return true;
    return false;
  }
  /** 在同一语言的音色里挑: 神经/在线音色优先, 其次女声, 男声降权; 同语言精确匹配再加分。没有该语言的音色 → null。 */
  function pickVoice(voices, lang) {
    var want = String(lang || '').toLowerCase(), prefix = want.split('-')[0];
    var best = null, bestScore = -Infinity;
    (voices || []).forEach(function (v) {
      if (!v) return;
      var l = String(v.lang || '').toLowerCase();
      if (l !== want && l !== prefix && l.indexOf(prefix + '-') !== 0) return;
      var n = String(v.name || '').toLowerCase();
      var score = (hits(n, VOICE_NATURAL) ? 60 : 0) + (hits(n, VOICE_FEMALE) ? 40 : 0) - (hits(n, VOICE_MALE) ? 45 : 0) + (l === want ? 5 : 0);
      if (score > bestScore) { best = v; bestScore = score; }
    });
    return best;
  }

  /** TTS 封装。speak(line) 返回 Promise: 开口 → true; 没有 TTS 能力或别的错误 → false; 被自动播放策略拦下 → 'blocked'。 */
  function createVoice(o) {
    o = o || {};
    var synth = o.speechSynthesis, U = o.SpeechSynthesisUtterance, cache = null;
    function voices() {
      if (!synth || typeof synth.getVoices !== 'function') return [];
      if (!cache || !cache.length) cache = synth.getVoices() || [];   // 列表可能要等 voiceschanged 才有, 每次没取到就重取
      return cache;
    }
    if (synth && typeof synth.addEventListener === 'function') {
      try { synth.addEventListener('voiceschanged', function () { cache = null; }); } catch (e) { /* noop */ }
    }
    return {
      available: function () { return !!(synth && typeof U === 'function'); },
      speak: function (line) {
        if (!synth || typeof U !== 'function') return Promise.resolve(false);
        return new Promise(function (resolve) {
          var u = new U();
          u.lang = line.lang; u.text = line.text; u.rate = o.rate; u.pitch = o.pitch;
          var v = pickVoice(voices(), line.lang);
          if (v) u.voice = v;
          u.onstart = function () { resolve(true); };
          u.onerror = function (e) { resolve(e && e.error === 'not-allowed' ? 'blocked' : false); };
          try { synth.speak(u); } catch (e) { resolve(false); }
        });
      },
      cancel: function () { if (synth && typeof synth.cancel === 'function') { try { synth.cancel(); } catch (e) { /* noop */ } } }
    };
  }

  /* ── 浏览器胶水(仅页面带 #introRoot 时启动) ──────────────────────────── */
  var CESIUM_JS = '/frontend/assets/cesium/Cesium.js';
  var CONFIG_JS = '/frontend/assets/config.local.js';   // 可选凭据(gitignore): 缺了照样跑, 只是少了高清叠加层
  var DIVE_HEIGHT = 35000;          // 俯冲终点高度(m): 与地图页 5km 初始视角同方向, 换页后读起来像继续下降
  var START_CENTER = { lon: 140, lat: 20 };   // 初始让东亚在正面偏侧, 广州在左下
  var SPIN_PERIOD = 240;            // 自转一圈的秒数(缓慢: 读完页面广州也不会转到背面)
  var GLOBE_TIMEOUT = 5000;         // 等地球的最长时间: Cesium 再慢也不拖住开场

  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = src;
      s.onload = function () { resolve(); };
      s.onerror = function () { reject(new Error('load ' + src)); };
      document.head.appendChild(s);
    });
  }

  // 与 index.html 同一份天地图 WMTS 配置; 叠在离线底图之上, 拿不到瓦片时底图照样透出来
  function tdtProvider(Cesium, layer, key) {
    return new Cesium.WebMapTileServiceImageryProvider({
      url: 'https://{s}.tianditu.gov.cn/' + layer + '_w/wmts?service=wmts&request=GetTile&version=1.0.0'
         + '&LAYER=' + layer + '&tileMatrixSet=w&TileMatrix={TileMatrix}&TileRow={TileRow}&TileCol={TileCol}'
         + '&style=default&format=tiles&tk=' + key,
      layer: layer, style: 'default', format: 'tiles', tileMatrixSetID: 'w',
      subdomains: ['t0', 't1', 't2', 't3', 't4', 't5', 't6', 't7'], maximumLevel: 18,
      credit: new Cesium.Credit('天地图')
    });
  }

  function boot() {
    var root = document.getElementById('introRoot');
    if (!root || root.hasAttribute('data-booted')) return;
    root.setAttribute('data-booted', '1');
    root.classList.add('boot');       // 第一行就进入"待入场"态, 首帧不闪静态页

    var $ = function (sel) { return root.querySelector(sel); };
    var ui = {
      black: $('.black'), blackInner: $('.black-inner'), blackEn: $('.black-en'), sweep: $('.sweep'),
      globe: $('.globe-host'), reticle: $('.reticle'), lock: $('#lock'), lockBox: $('.lock-box'),
      frame: $('.frame'), scanline: $('.scanline'), center: $('.center'),
      status: $('#status'), subEn: $('#subEn'), rule: $('.rule'), action: $('#action'), enter: $('#enterBtn'),
      start: $('#startBtn'),
      stepcount: $('#stepcount'), slats: $('#slats'), progressBar: $('.progress i'),
      subZh: $('#subZh'), subEn2: $('#subEn2'), clock: $('#clock'),
      finale: $('#finale'), glitch: $('.glitch'), bloom: $('.bloom'), streak: $('.streak'),
      dossierBtn: $('#dossierBtn'), dossier: $('#dossier'), dossierClose: $('#dossierClose'), credit: $('#credit')
    };
    var FLOOD = global.FLOOD || {};
    var speed = clampSpeed(root.getAttribute('data-speed'));
    var reduced = typeof FLOOD.prefersReducedMotion === 'function' ? FLOOD.prefersReducedMotion() : false;
    var tl = createTimeline({ speed: speed });
    var sfx = createSfx({ AudioContext: global.AudioContext || global.webkitAudioContext });
    var voice = createVoice({ speechSynthesis: global.speechSynthesis, SpeechSynthesisUtterance: global.SpeechSynthesisUtterance,
                              rate: VOICE_RATE, pitch: VOICE_PITCH });
    var cesium = null;          // { viewer, camera, scene, gzPos, rotateHeight, fovDeg }
    var spinning = true, lockOn = false, ready = false, leaving = false, watchdog = null;

    /* ── 小工具 ── */
    function setStep(n, code) {
      ui.stepcount.textContent = stepCount(n, STEPS.length, code);
      var items = ui.slats.children;
      for (var i = 0; i < items.length; i++) {
        items[i].classList.toggle('on', i === n - 1);
        items[i].classList.toggle('past', i < n - 1);
      }
    }
    function setProgress(p) { ui.progressBar.style.width = Math.round(Math.max(0, Math.min(1, p)) * 100) + '%'; }
    function setSubtitle(zh, en) { ui.subZh.textContent = zh || ''; ui.subEn2.textContent = en || ''; }
    // 加 .in; 只有显式传 false 才摘掉(此前 toggle('in', !!undefined) 会把入场态摘掉)
    function setIn(node, on) { if (node) node.classList.toggle('in', on !== false); }
    function paintClock() {
      var d = new Date(), pad = function (n) { return (n < 10 ? '0' : '') + n; };
      ui.clock.textContent = pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    }
    function sweep() { ui.scanline.classList.remove('go'); void ui.scanline.offsetWidth; ui.scanline.classList.add('go'); }

    /** 逐字渐显: 先摘 .in 并强制一次样式计算, 新的逐字 span 才会重新走渐显 */
    function typeIn(host, text, stagger) {
      host.classList.remove('in');
      var frag = document.createDocumentFragment();
      typePlan(text, stagger).forEach(function (p) {
        if (p.delay === null) { frag.appendChild(document.createTextNode(p.ch)); return; }
        var s = document.createElement('span');
        s.className = 'ch';
        s.textContent = p.ch;
        s.style.transitionDelay = p.delay + 'ms';
        frag.appendChild(s);
      });
      host.textContent = '';
      host.appendChild(frag);
      void host.offsetWidth;
      requestAnimationFrame(function () { host.classList.add('in'); });
    }

    /* ── 装饰: 环形准星 + 锁定框 ── */
    function buildReticle() {
      var ns = 'http://www.w3.org/2000/svg';
      var svg = document.createElementNS(ns, 'svg');
      svg.setAttribute('viewBox', '0 0 400 400');
      function group(cls, r, a0, a1, ringCls, dotCls, dotAtEnd) {
        var g = document.createElementNS(ns, 'g');
        g.setAttribute('class', cls);
        var a = arcPath(200, 200, r, a0, a1);
        var p = document.createElementNS(ns, 'path');
        p.setAttribute('d', a.d); p.setAttribute('class', ringCls); p.setAttribute('stroke-linecap', 'round');
        g.appendChild(p);
        var c = document.createElementNS(ns, 'circle');
        c.setAttribute('class', dotCls);
        c.setAttribute('cx', (dotAtEnd ? a.x1 : a.x0).toFixed(2));
        c.setAttribute('cy', (dotAtEnd ? a.y1 : a.y0).toFixed(2));
        c.setAttribute('r', dotAtEnd ? '7' : '4');
        g.appendChild(c);
        return g;
      }
      // 290° 弧: 缺口居中在正下方 6 点钟, 端点圆点落在 5 点钟位置
      svg.appendChild(group('ret-a', 150, 215, 505, 'ring-a', 'dot-a', true));
      svg.appendChild(group('ret-b', 104, 200, 490, 'ring-b', 'dot-b', false));
      ui.reticle.appendChild(svg);
    }
    function buildLock() {
      var ns = 'http://www.w3.org/2000/svg';
      var svg = document.createElementNS(ns, 'svg');
      svg.setAttribute('viewBox', '0 0 48 48');
      var p = document.createElementNS(ns, 'path');
      p.setAttribute('d', 'M1 13V1h12M35 1h12v12M47 35v12H35M13 47H1V35');
      svg.appendChild(p);
      var c = document.createElementNS(ns, 'circle');
      c.setAttribute('cx', '24'); c.setAttribute('cy', '24'); c.setAttribute('r', '3');
      svg.appendChild(c);
      ui.lockBox.appendChild(svg);
    }

    /* ── 地球 ── */
    function startGlobe() {
      var p = loadScript(CESIUM_JS).then(function () {
        // 凭据是可选的: 加载失败不算错, 没有它只是少了高清叠加层(必须有 window.FLOOD_KEYS && 守卫)
        return loadScript(CONFIG_JS).catch(function () { return null; }).then(createViewer);
      }).catch(function (e) {
        console.warn('[welcome] Cesium 不可用, 以静态底继续:', e && e.message);
        return null;
      });
      return Promise.race([p, wait(GLOBE_TIMEOUT).then(function () { return null; })]);
    }
    function createViewer() {
      var Cesium = global.Cesium;
      if (!Cesium) return null;
      if (window.FLOOD_KEYS && window.FLOOD_KEYS.ion) Cesium.Ion.defaultAccessToken = window.FLOOD_KEYS.ion;
      var plan = imageryPlan((window.FLOOD_KEYS && window.FLOOD_KEYS.tdt) || '');
      var sky = function (n) { return Cesium.buildModuleUrl('Assets/Textures/SkyBox/tycho2t3_80_' + n + '.jpg'); };
      try {
        var viewer = new Cesium.Viewer(ui.globe, {
          animation: false, timeline: false, geocoder: false, homeButton: false, infoBox: false,
          sceneModePicker: false, navigationHelpButton: false, fullscreenButton: false,
          baseLayerPicker: false, selectionIndicator: false,
          creditContainer: ui.credit, msaaSamples: 4,
          // 底图 A: 离线 NaturalEarthII 打底(首帧即有、零联网), 星空盒 + 大气辉光同样离线
          imageryProvider: new Cesium.TileMapServiceImageryProvider({ url: Cesium.buildModuleUrl(plan.offline) }),
          skyBox: new Cesium.SkyBox({ sources: { positiveX: sky('px'), negativeX: sky('mx'), positiveY: sky('py'), negativeY: sky('my'), positiveZ: sky('pz'), negativeZ: sky('mz') } }),
          skyAtmosphere: new Cesium.SkyAtmosphere()
        });
      } catch (e) {            // 无 WebGL / 上下文创建失败
        console.warn('[welcome] Cesium 初始化失败, 以静态底继续:', e && e.message);
        return null;
      }
      var scene = viewer.scene, camera = viewer.camera, globe = scene.globe;
      globe.baseColor = Cesium.Color.fromCssColorString('#0b0b0c');
      globe.showGroundAtmosphere = true;
      globe.enableLighting = false;
      // 开场是一段"片子": 不让拖动打断构图与飞行
      scene.screenSpaceCameraController.enableInputs = false;
      if (plan.overlay) viewer.imageryLayers.addImageryProvider(tdtProvider(Cesium, plan.overlay, window.FLOOD_KEYS.tdt));

      // 初始视角: 让地球轮廓半径 ≈ min(24% 高, 40% 宽), 东亚在正面偏侧
      var fovDeg = Cesium.Math.toDegrees(camera.frustum.fov);
      var w = root.clientWidth, h = root.clientHeight, fovDim = Math.max(w, h);
      var rotateHeight = heightForRadius(Math.min(0.24 * h, 0.40 * w), fovDeg, fovDim);
      camera.setView({
        destination: Cesium.Cartesian3.fromDegrees(START_CENTER.lon, START_CENTER.lat, rotateHeight),
        orientation: { heading: 0, pitch: -Cesium.Math.PI_OVER_TWO, roll: 0 }
      });
      // 广州: 脉冲定位点(球面上) + DOM 锁定框(每帧投影跟随, 转到背面就藏)
      var gzPos = Cesium.Cartesian3.fromDegrees(TARGET.lon, TARGET.lat);
      var gzEntity = viewer.entities.add({
        position: gzPos,
        point: {
          color: Cesium.Color.fromCssColorString('#4fc3f7'), outlineColor: Cesium.Color.WHITE, outlineWidth: 2,
          disableDepthTestDistance: Number.POSITIVE_INFINITY,
          pixelSize: new Cesium.CallbackProperty(function () { return 10 + 4 * (0.5 + 0.5 * Math.sin(performance.now() / 350)); }, false)
        }
      });
      var win = new Cesium.Cartesian2(), nCam = new Cesium.Cartesian3(), nGz = new Cesium.Cartesian3();
      var spinRate = 2 * Math.PI / SPIN_PERIOD, last = 0;
      var visibleCos = Math.cos(75 * Math.PI / 180);
      scene.postRender.addEventListener(function () {
        if (spinning && !reduced) {
          var now = performance.now();
          if (last) camera.rotate(Cesium.Cartesian3.UNIT_Z, -spinRate * (now - last) / 1000);   // 负角: 镜头西移 = 地球东转, 与真实自转同向
          last = now;
        }
        if (!lockOn) return;
        var p = Cesium.SceneTransforms.wgs84ToWindowCoordinates(scene, gzPos, win);
        Cesium.Cartesian3.normalize(camera.positionWC, nCam);
        Cesium.Cartesian3.normalize(gzPos, nGz);
        var vis = !!p && Cesium.Cartesian3.dot(nCam, nGz) > visibleCos;
        ui.lock.classList.toggle('in', vis);
        if (vis) ui.lock.style.transform = 'translate(' + Math.round(win.x) + 'px,' + Math.round(win.y) + 'px)';
      });
      return { viewer: viewer, camera: camera, scene: scene, gzPos: gzPos, gzEntity: gzEntity, rotateHeight: rotateHeight, fovDeg: fovDeg };
    }
    /** 准星环按当前相机高度绕着地球轮廓画(r=150 的弧 ↔ 1.04 倍轮廓半径) */
    function sizeReticle() {
      if (!cesium) return;
      var r = apparentRadiusPx(cesium.camera.positionCartographic.height, cesium.fovDeg, Math.max(root.clientWidth, root.clientHeight));
      root.style.setProperty('--ring', Math.round(2 * r / 0.75 * 1.04) + 'px');
    }

    /* ── 飞行与终幕 ── */
    function flyLeg(leg) {
      return new Promise(function (resolve) {
        var Cesium = global.Cesium, cam = cesium.camera;
        var dest = Cesium.Cartesian3.fromDegrees(leg.destination.lon, leg.destination.lat, leg.destination.height);
        var orientation = { heading: Cesium.Math.toRadians(leg.orientation.heading), pitch: Cesium.Math.toRadians(leg.orientation.pitch), roll: 0 };
        if (leg.kind === 'set') { cam.setView({ destination: dest, orientation: orientation }); return resolve(); }
        cam.flyTo({ destination: dest, orientation: orientation, duration: leg.duration / 1000, complete: resolve, cancel: resolve });
      });
    }
    function finale() {
      if (cesium) cesium.gzEntity.show = false;   // 终幕字样落在屏幕正中, 球面定位点会压在字上
      if (reduced) { location.href = ENTER_URL; return wait(0); }
      return wait(300).then(function () { ui.finale.hidden = false; ui.finale.classList.add('in'); return wait(320); })
        .then(function () { ui.glitch.classList.add('on'); return wait(450); })          // 色散故障
        .then(function () { ui.bloom.classList.add('go'); ui.streak.classList.add('go'); return wait(430); })   // 光晕 + 光条, 最亮时跳转
        .then(function () { location.href = ENTER_URL; return wait(900); })
        .then(function () { root.classList.add('handoff'); });   // 跳转迟迟不到: 退到黑场
    }
    function onEnter(ev) {
      // 修饰键 / 中键: 交给浏览器自己开新标签
      if (ev && (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey)) return;
      if (ev) ev.preventDefault();
      if (leaving) return;
      leaving = true;
      voice.cancel();               // 不和飞行音效叠在一起
      sfx.unlock();                 // 必须在手势调用栈里
      sfx.confirm();
      root.classList.add('leaving');
      tl.skip();                    // 开场没播完就点: 直接进入飞行
      return wait(320).then(function () {
        if (!cesium) return null;
        spinning = false;
        var plan = flightPlan({ ground: TARGET, height: DIVE_HEIGHT, rotateHeight: cesium.rotateHeight, speed: speed, reduced: reduced });
        return flyLeg(plan.legs[0]).then(function () {
          if (!plan.legs[1]) return null;
          sfx.rise(plan.legs[1].duration / 1000 * 0.9);
          return flyLeg(plan.legs[1]);
        });
      }).then(function () { lockOn = false; ui.lock.classList.remove('in'); return finale(); })   // 锁定框交给 postRender 管可见性, 这里先关掉它
        .catch(function (e) { console.warn('[welcome] 飞行动画异常, 直接进入:', e); location.href = ENTER_URL; });
    }

    /* ── 语音闸门: 浏览器禁止首次交互前出声 ──
       黑幕结束时先试播英文句: 开口了就直接继续; 被拦(onerror not-allowed, 或 VOICE_TRY_MS 内没开口)则在黑幕上
       显示「点按任意处开始」, 点一下(任意位置 / 任意键)再播并继续; VOICE_GATE_MS 内不点就静默继续, 页面永远不卡。 */
    function announceAfterGate() {
      var verdict = Promise.race([
        voice.speak(LINES[0]),
        wait(VOICE_TRY_MS).then(function () { return 'blocked'; })
      ]);
      return verdict.then(function (r) { return r === 'blocked' ? waitForActivation() : null; });
    }
    function waitForActivation() {
      return new Promise(function (resolve) {
        ui.start.hidden = false;
        ui.start.focus({ preventScroll: true });
        var done = false;
        function fire() {
          if (done) return;
          done = true;
          document.removeEventListener('pointerdown', fire, true);
          document.removeEventListener('keydown', fire, true);
          ui.start.hidden = true;
          // 必须在用户手势里开口(激活态是粘性的, 短暂延迟后仍算); 先 cancel 清掉被拦的那次残留
          voice.cancel();
          setTimeout(function () { voice.speak(LINES[0]); }, 80);
          resolve();
        }
        document.addEventListener('pointerdown', fire, true);
        document.addEventListener('keydown', fire, true);
        setTimeout(function () {           // 不点就静默继续
          if (done) return;
          done = true;
          document.removeEventListener('pointerdown', fire, true);
          document.removeEventListener('keydown', fire, true);
          ui.start.hidden = true;
          resolve();
        }, VOICE_GATE_MS);
      });
    }
    // 减少动效模式: 页面直接亮出, 播报改为首次交互时开口(同样受自动播放策略约束)
    function speakOnFirstInteraction() {
      if (!voice.available()) return;
      var once = function () {
        document.removeEventListener('pointerdown', once, true);
        document.removeEventListener('keydown', once, true);
        voice.speak(LINES[0]);
      };
      document.addEventListener('pointerdown', once, true);
      document.addEventListener('keydown', once, true);
    }

    /* ── 开场时间线 ── */
    function revealAll() {
      ready = true;
      clearTimeout(watchdog);
      ui.black.style.display = 'none';
      if (cesium) { ui.globe.classList.add('in'); sizeReticle(); lockOn = true; }
      setIn(ui.frame);
      root.querySelectorAll('.rv').forEach(function (n) { n.classList.add('in'); });
      ui.center.classList.add('in'); ui.status.classList.add('in'); ui.subEn.classList.add('in');
      setIn(ui.rule); setIn(ui.action);
      setStep(STEPS.length, 'LOCK'); setProgress(1);
      setSubtitle('目标已锁定：广州', 'TARGET LOCKED · GUANGZHOU');
    }
    function run() {
      var globeReady = startGlobe();
      // 地图页加载完才补上: 看门狗已经把页面亮出来时, 地球晚到也要接住
      globeReady.then(function (c) {
        cesium = c;
        if (c && ready) { ui.globe.classList.add('in'); sizeReticle(); lockOn = true; }
      });
      if (reduced) { revealAll(); speakOnFirstInteraction(); return; }
      watchdog = setTimeout(function () { if (!ready) revealAll(); }, 9000);
      Promise.resolve()
        .then(function () { setStep(1, 'INIT'); setProgress(0.12); setSubtitle('系统自检中…', 'SYSTEM SELF-CHECK'); return tl.wait(820); })
        .then(function () { setIn(ui.blackInner); return tl.wait(240); })
        .then(function () { ui.blackEn.classList.add('tighten'); return tl.wait(880); })
        .then(function () { ui.sweep.classList.add('go'); return tl.wait(760); })
        .then(function () { return announceAfterGate(); })     // 英文句在这里开口(或等用户点一下)
        .then(function () { return globeReady; })
        .then(function (c) {
          if (c) { ui.globe.classList.add('in'); sizeReticle(); }
          ui.blackInner.classList.add('out'); ui.black.classList.add('out');
          setStep(2, 'ORBIT'); setProgress(0.5);
          setSubtitle('地球入轨 · 三维场景初始化', 'ORBIT ESTABLISHED · SCENE INITIALIZED');
          setIn(ui.frame); sweep();
          setIn(ui.reticle, 300);
          ['.brand', '.meta', '.slats', '.topright', '.modules', '.stepcount', '.idline', '.foot', '#subtitle', '.progress'].forEach(function (s) { setIn($(s)); });
          return tl.wait(700);
        })
        .then(function () {
          ui.black.style.display = 'none';
          ui.center.classList.add('in');
          typeIn(ui.status, ui.status.textContent, 46);
          typeIn(ui.subEn, ui.subEn.textContent, 13);
          setIn(ui.rule);
          return tl.wait(1200);
        })
        .then(function () {
          setStep(3, 'LOCK'); setProgress(1);
          setSubtitle('目标已锁定：广州', 'TARGET LOCKED · GUANGZHOU');
          if (cesium) { lockOn = true; ui.reticle.classList.add('locked'); }
          else { ui.lock.style.transform = 'translate(50vw, 50vh)'; ui.lock.classList.add('in'); }   // 没有地球: 锁定框落在页面中央
          var caret = document.createElement('i');
          caret.className = 'caret on';
          ui.status.appendChild(caret);
          setIn(ui.action);
          ui.enter.classList.add('pulse');
          return tl.wait(300);
        })
        .then(function () { ready = true; clearTimeout(watchdog); })
        .catch(function (e) { console.warn('[welcome] 开场动画异常, 直接展示页面:', e); revealAll(); });
    }

    /* ── 交互: 进入 / 跳过 / 技术档案 / 键盘 ── */
    function setDossier(open) {
      ui.dossier.hidden = !open;
      ui.dossierBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
      (open ? ui.dossierClose : ui.dossierBtn).focus();
    }
    ui.enter.addEventListener('click', onEnter);
    ui.dossierBtn.addEventListener('click', function () { setDossier(ui.dossier.hidden); });
    ui.dossierClose.addEventListener('click', function () { setDossier(false); });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        if (!ui.dossier.hidden) { setDossier(false); return; }
        if (!leaving) location.href = ENTER_URL;          // Esc = 跳过
        return;
      }
      if (e.key === 'Enter' && ready && !leaving && ui.dossier.hidden && e.target === document.body) ui.enter.click();
    });
    global.addEventListener('resize', function () { if (cesium && !leaving) sizeReticle(); });

    buildReticle();
    buildLock();
    paintClock();
    setInterval(paintClock, 1000);
    run();
  }

  global.FLOODIntro = {
    STEPS: STEPS, TARGET: TARGET, HOME: HOME, ENTER_URL: ENTER_URL,
    clampSpeed: clampSpeed, scaledMs: scaledMs, stepCount: stepCount,
    typePlan: typePlan, arcPath: arcPath, createTimeline: createTimeline,
    divePose: divePose, flightPlan: flightPlan, apparentRadiusPx: apparentRadiusPx, heightForRadius: heightForRadius,
    imageryPlan: imageryPlan, createSfx: createSfx,
    LINES: LINES, VOICE_RATE: VOICE_RATE, VOICE_PITCH: VOICE_PITCH, VOICE_TRY_MS: VOICE_TRY_MS, VOICE_GATE_MS: VOICE_GATE_MS,
    pickVoice: pickVoice, createVoice: createVoice,
    boot: boot
  };

  // 页面带 #introRoot 才启动; 沙箱(没有 document)里只暴露纯函数
  if (typeof document !== 'undefined' && document.getElementById('introRoot')) boot();
})(typeof window !== 'undefined' ? window : this);
