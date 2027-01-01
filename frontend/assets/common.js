// common.js — C2132 前端公共工具(最小安全集合, 2026-10 审计后收拢)
// 各页深色主题 CSS 与 Cesium Viewer 初始化暂保留页面内(视觉耦合重), 此处只收拢零争议逻辑。
(function (global) {
  "use strict";

  // 研究区(与后端 pipeline_config.py 同源)
  var CFG = {
    bounds: { west: 113.30, south: 23.09, east: 113.34, north: 23.13 },
    depthCap: 6,
    apiBase: ""   // 同源部署留空
  };

  // fetch JSON + r.ok 检查(旧版裸 fetch().then(json) 遇 4xx/5xx 会静默解析错误体)
  // + 15s AbortController 超时: 断网/服务挂起时快速失败, 不无限等待
  // opts(也可直接作第二个参数): 交给 fetch 的其它选项(如请求头、method、body)。
  // 注意: 超时用的 signal 会覆盖 opts 里传入的 signal。
  // 4xx/5xx: 服务端 JSON 错误体里的 error 是给用户看的说明("无 100 年水深栅格"等), 原样带进 Error 并标记
  // serverMessage, 页面在 catch 里直接展示; 解析不出说明时退回 "HTTP <状态码> <url>"。
  // 两类错误都带 httpStatus, 调用方据此区分"服务端返回了错误"与网络失败。
  function getJSON(url, timeoutMs, opts) {
    if (timeoutMs && typeof timeoutMs === "object") { opts = timeoutMs; timeoutMs = undefined; }
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, timeoutMs || 15000) : null;
    var init = Object.assign({}, opts || {});
    if (ctrl) init.signal = ctrl.signal;
    return fetch(url, (ctrl || opts) ? init : undefined).then(function (r) {
      clearTimeout(timer);
      if (r.ok) return r.json();
      return r.json().catch(function () { return null; }).then(function (body) {
        var msg = body && typeof body.error === "string" && body.error;
        var err = new Error(msg || "HTTP " + r.status + " " + url);
        err.httpStatus = r.status;
        if (msg) err.serverMessage = true;
        throw err;
      });
    }).catch(function (e) {
      clearTimeout(timer);
      if (e && e.name === "AbortError") throw new Error("请求超时: " + url);
      throw e;
    });
  }

  // "只认最后一次请求": 同一操作的多次并发请求里, 先发后到的响应不得覆盖后发先到的结果(连点、切换参数时会发生)。
  // 用法: var guard = FLOOD.latestRequest(); var token = guard.begin(); ... .then(function (d) { if (!guard.isLatest(token)) return; ... })
  // 作废在途请求(切换模式、清空结果)时调用 guard.invalidate()。
  function latestRequest() {
    var current = 0;
    return {
      begin: function () { current += 1; return current; },
      isLatest: function (token) { return token === current; },
      invalidate: function () { current += 1; }
    };
  }

  // 分级预警(与大屏/三维场景同一阈值: 城区淹没面积 0.6/1.0/1.3/1.6 km²)
  var WARN_STYLE = {
    "无":   { c: "#78909c", adv: "正常状态, 保持关注" },
    "蓝色": { c: "#42a5f5", adv: "关注积水, 低洼路段谨慎通行" },
    "黄色": { c: "#e6b800", adv: "避开地下车库与下穿隧道, 出行绕开易涝点" },
    "橙色": { c: "#ff8a65", adv: "减少外出, 低洼人员做好转移准备" },
    "红色": { c: "#ef5350", adv: "立即转移低洼人员, 开放应急避难场所" }
  };
  function warnLevelByArea(a) {
    return a >= 1.60 ? "红色" : a >= 1.30 ? "橙色" : a >= 1.00 ? "黄色" : a >= 0.60 ? "蓝色" : "无";
  }

  // 底图懒兜底: 页面只挂天地图(viewer 用 imageryProvider:false), 探测瓦片 4s 内拿不到
  // (403/断网)才动态把 Ion 世界影像插到最底层——避免两套全球底图从第一帧并行加载
  // (实测首屏省 60+ 外网请求; 国内 api.cesium.com 不稳时不再拖慢首屏)
  function basemapFallback(viewer, tdtKey) {
    var probe = "https://t0.tianditu.gov.cn/img_w/wmts?service=wmts&request=GetTile&version=1.0.0"
      + "&LAYER=img&tileMatrixSet=w&TileMatrix=8&TileRow=107&TileCol=212"
      + "&style=default&format=tiles&tk=" + (tdtKey || "");
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, 4000);
    fetch(probe, { signal: ctrl.signal }).then(function (r) {
      clearTimeout(timer);
      if (!r.ok) throw new Error("HTTP " + r.status);
    }).catch(function (e) {
      clearTimeout(timer);
      try {
        var ion = new Cesium.IonImageryProvider({ assetId: 2 });   // Cesium World Imagery
        // 必须走 addImageryProvider(provider, index): add(layer, index) 收的是 ImageryLayer, 当前版本的
        // add() 不做类型检查, 把 provider 塞进图层集合后下一帧 queueReprojectionCommands 抛 TypeError,
        // Cesium 随即停止渲染并弹出错误面板 —— 兜底反而让三维场景整个挂掉。
        viewer.imageryLayers.addImageryProvider(ion, 0);            // 插到最底层, 天地图仍在上面
        console.warn("天地图不可用(" + (e && e.message || e) + "), 已启用 Ion 影像兜底");
      } catch (e2) {
        console.warn("天地图不可用且 Ion 兜底失败:", e2);
      }
    });
  }

  // 斑块水位: properties.W(逐洼地)优先, 兼容无属性要素(GeoScene/旧数据)
  function waterLevel(feature, scenarioW) {
    var w = feature && feature.properties && feature.properties.W;
    return (isFinite(w) && w > 0) ? w : scenarioW;
  }

  // 三维水体基础层: 每个淹没多边形按自身水位挤出一个水面, 返回新建的实体。
  // 高度必须是常量: 高度属性一旦非恒定(CallbackProperty), Cesium 就把该实体当"动态几何",
  // 每帧在主线程销毁重建 —— 主页 508 个淹没斑块时实测只有约 4fps。淡入/微闪只改材质颜色, 不改几何。
  function addBaseWater(o) {
    var list = [], viewer = o.viewer, Cesium = o.Cesium, W = o.W;
    (o.features || []).forEach(function (f) {
      var ring = f && f.geometry && f.geometry.coordinates && f.geometry.coordinates[0];
      if (!ring) return;
      var w = waterLevel(f, W);
      if (!(w > 0)) return;
      var pos = [];
      ring.forEach(function (p) { pos.push(p[0], p[1]); });
      list.push(viewer.entities.add({
        polygon: { hierarchy: Cesium.Cartesian3.fromDegreesArray(pos), height: 0, extrudedHeight: w, material: o.material() }
      }));
    });
    return list;
  }

  // HTML 转义(mobile.html 原实现上移共用): 接口返回/用户可控字段进 innerHTML 前必须过它
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // <div class="btn"> 没有 disabled 语义: el.disabled = true 只是挂了个普通属性, 挡不住重复点击。
  // 异步按钮改用进行中标记。beginBusy 返回 false 表示上一次请求还没结束, 调用方应直接返回。
  function beginBusy(el) {
    if (!el) return true;
    if (el.getAttribute("data-busy") === "1") return false;
    el.setAttribute("data-busy", "1");
    return true;
  }
  function endBusy(el) {
    if (el) el.removeAttribute("data-busy");
  }

  // 推理上传的本地预检(与 app.py 的 MAX_PREDICT_BYTES = 64MB 一致; 服务端仍会独立校验):
  // 返回不给上传的原因文案, 可以上传返回 null。省得整份文件传完才被服务端拒绝。
  function geoTiffProblem(file) {
    if (!file) return "请先选择 5 波段 GeoTIFF 文件";
    if (!/\.tiff?$/i.test(file.name)) return "仅支持 .tif / .tiff 格式的 5 波段 GeoTIFF";
    if (file.size > 64 * 1024 * 1024) return "文件超过 64MB 上限, 请裁剪或降采样后再上传";
    return null;
  }

  // 轻提示(取代原生 alert): 不阻塞操作, role=status 让读屏播报; 文本走 textContent, 不解析 HTML。
  // kind: "info"(默认) / "ok" / "error"; 错误停留更久。doc/ttlMs 供测试注入。
  function toast(message, kind, doc, ttlMs) {
    var d = doc || document;
    var region = d.querySelector(".toast-region");
    if (!region) {
      region = d.createElement("div");
      region.className = "toast-region";
      region.setAttribute("role", "status");
      region.setAttribute("aria-live", "polite");
      d.body.appendChild(region);
    }
    var el = d.createElement("div");
    el.className = "toast";
    el.setAttribute("data-kind", kind || "info");
    el.textContent = String(message == null ? "" : message);
    region.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) el.parentNode.removeChild(el);
      if (!region.children.length && region.parentNode) region.parentNode.removeChild(region);
    }, ttlMs || (kind === "error" ? 6000 : 3500));
    return el;
  }

  // 内联 SVG 图标(24×24, 描边跟随文字颜色)。emoji 在不同系统上字形、颜色、基线都不一致,
  // 站内图标统一从这里取; 图标是装饰性的(aria-hidden), 含义由旁边的文字表达。
  var ICONS = {
    wave: '<path d="M2 10c2.5 0 2.5-3 5-3s2.5 3 5 3 2.5-3 5-3 2.5 3 5 3"/><path d="M2 17c2.5 0 2.5-3 5-3s2.5 3 5 3 2.5-3 5-3 2.5 3 5 3"/>',
    chart: '<path d="M4 20v-9M12 20V5M20 20v-6M3 20h18"/>',
    network: '<circle cx="5" cy="12" r="2"/><circle cx="19" cy="6" r="2"/><circle cx="19" cy="18" r="2"/><path d="M7 11l10-4M7 13l10 4"/>',
    map: '<path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2-6-2z"/><path d="M9 4v14M15 6v14"/>',
    scale: '<path d="M12 3v18M7 21h10M12 6H6M12 6h6"/><path d="M6 6l-3 7h6L6 6zM18 6l-3 7h6l-3-7z"/>',
    phone: '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    lock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    lifebuoy: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><path d="M5.6 5.6l3.2 3.2M18.4 5.6l-3.2 3.2M5.6 18.4l3.2-3.2M18.4 18.4l-3.2-3.2"/>',
    image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 15l-5-5-9 9"/>',
    grid: '<path d="M3 3h8v8H3zM13 3h8v8h-8zM3 13h8v8H3zM13 13h8v8h-8z"/>',
    range: '<path d="M4 12h4M16 12h4M12 5v14M8 5h8M8 19h8"/>',
    dice: '<rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8 8h.01M16 8h.01M12 12h.01M8 16h.01M16 16h.01"/>',
    bolt: '<path d="M13 2 4 14h6l-1 8 9-12h-6l1-8z"/>',
    alert: '<path d="M12 3 2 20h20L12 3z"/><path d="M12 10v4M12 17h.01"/>',
    play: '<path d="M7 5v14l11-7-11-7z"/>',
    rain: '<path d="M17 15H7a4 4 0 0 1-.6-7.95A5.5 5.5 0 0 1 17.1 8.5 3.5 3.5 0 0 1 17 15z"/><path d="M8 18l-1 2.5M12.5 18l-1 2.5M17 18l-1 2.5"/>',
    chat: '<path d="M4 5h16v11H9l-5 4V5z"/>',
    bot: '<rect x="5" y="9" width="14" height="9" rx="2"/><path d="M12 4v5M12 4h.01M9 13h.01M15 13h.01M9.5 16h5"/>',
    bell: '<path d="M6 9a6 6 0 0 1 12 0v4l2 3H4l2-3V9z"/><path d="M10 19a2 2 0 0 0 4 0"/>',
    list: '<path d="M9 6h12M9 12h12M9 18h12M4 6h.01M4 12h.01M4 18h.01"/>',
    pin: '<path d="M12 21s-6-5.3-6-10a6 6 0 0 1 12 0c0 4.7-6 10-6 10z"/><circle cx="12" cy="11" r="2"/>',
    download: '<path d="M12 4v11M6.5 10.5 12 16l5.5-5.5M5 20h14"/>',
    sliders: '<path d="M4 7h10M18 7h2M4 12h4M12 12h8M4 17h12"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="17" r="2"/>',
    ban: '<circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/>',
    hospital: '<path d="M4 21V5h12v16M16 9h4v12M8 21v-4h4v4"/><path d="M10 8v4M8 10h4M2 21h20"/>',
    user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    check: '<path d="m5 12 5 5L20 7"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    home: '<path d="M3 11 12 3l9 8M5 10v10h14V10"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>'
  };
  function icon(name) {
    var body = ICONS[name];
    return body ? '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + body + "</svg>" : "";
  }
  // 把页面里的 <i data-ico="name"></i> 占位替换成图标
  function mountIcons(root) {
    (root || document).querySelectorAll("[data-ico]").forEach(function (el) {
      el.innerHTML = icon(el.getAttribute("data-ico"));
      el.classList.add("ico");
    });
  }

  // 地图页侧栏(.map-panel)在窄屏是底部抽屉: 点标题栏折叠/展开, 把地图露出来。桌面端该按钮不显示。
  function initSheetToggle(root) {
    var panel = (root || document).querySelector(".map-panel");
    var btn = panel && panel.querySelector(".sheet-toggle");
    if (!btn) return null;
    btn.addEventListener("click", function () {
      var collapsed = panel.classList.toggle("collapsed");
      btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
      var label = btn.querySelector(".sheet-toggle-text");
      if (label) label.textContent = collapsed ? "展开" : "收起";
      // 地图容器(.map-host)按抽屉当前高度让位: resize 让地图引擎按新尺寸重排, sheettoggle 供页面做镜头等后续处理
      document.documentElement.style.setProperty("--sheet-h", collapsed ? "52px" : "56vh");
      window.dispatchEvent(new Event("resize"));
      window.dispatchEvent(new Event("sheettoggle"));
    });
    return btn;
  }

  // 用户在系统里要求"减少动效": 镜头飞行、地球自转这类脚本驱动的动效不归 CSS 管, 页面脚本用这一个入口读系统偏好
  function prefersReducedMotion() {
    try {
      return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (e) { return false; }
  }

  // 折叠器: <button type="button" data-fold aria-controls="面板id" aria-expanded="false"> 控制一个面板的 hidden。
  // 侧栏底部的"其它模块 / 说明"、在线模拟的长注释都用它; 初始状态以按钮的 aria-expanded 为准。
  // 带 data-label-open / data-label-closed 的(如右面板页头的「收起/展开」), 文字随状态切换。
  function initFolds(root) {
    var made = [];
    (root || document).querySelectorAll("[data-fold]").forEach(function (btn) {
      var target = document.getElementById(btn.getAttribute("aria-controls"));
      if (!target) return;
      var labelled = btn.hasAttribute("data-label-open");
      var sync = function () {
        var open = btn.getAttribute("aria-expanded") === "true";
        target.hidden = !open;
        if (labelled) btn.textContent = btn.getAttribute(open ? "data-label-open" : "data-label-closed");
      };
      btn.addEventListener("click", function () {
        btn.setAttribute("aria-expanded", btn.getAttribute("aria-expanded") === "true" ? "false" : "true");
        sync();
      });
      sync();
      made.push(btn);
    });
    return made;
  }

  global.FLOOD = {
    CFG: CFG,
    getJSON: getJSON,
    latestRequest: latestRequest,
    esc: esc,
    beginBusy: beginBusy,
    endBusy: endBusy,
    geoTiffProblem: geoTiffProblem,
    WARN_STYLE: WARN_STYLE,
    warnLevelByArea: warnLevelByArea,
    basemapFallback: basemapFallback,
    waterLevel: waterLevel,
    addBaseWater: addBaseWater,
    toast: toast,
    icon: icon,
    mountIcons: mountIcons,
    initSheetToggle: initSheetToggle,
    initFolds: initFolds,
    prefersReducedMotion: prefersReducedMotion
  };

  // 页面标记就绪后自动挂图标与底部抽屉开关(本脚本在 body 末尾加载, 此时 DOM 已就绪)
  if (typeof document !== "undefined") {
    var ready = function () { mountIcons(document); initSheetToggle(document); initFolds(document); };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready); else ready();
  }
})(window);
