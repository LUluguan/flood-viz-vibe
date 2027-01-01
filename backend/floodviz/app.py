# -*- coding: utf-8 -*-
"""
app.py — 广东降雨洪涝可视化（vibe）服务层(FastAPI)

架构: 数据层(PostGIS/本地栅格) -> 计算层(flood_*.py) -> 服务层(本文件, HTTP 端点) -> 表现层(index/dashboard/realevent/unet.html)

模块布局(2026-12 拆分; 本文件只保留路由、鉴权、存储接线与外部服务调用):
  flood_terrain.py    研究区数据加载(DTM/水深/人口/建筑)与网格工具 —— 全站可替换的数据源接缝
  flood_impact.py     淹没影响(建筑损失/人口/经济损失/易涝点)
  flood_warning.py    分区蓝/黄/橙/红分级与城市级阈值
  flood_evacuation.py 避难场所筛选与 A* 避水寻路
  flood_thematic.py   专题图 PNG 渲染
  flood_rain.py       Open-Meteo 小时降雨 -> 实时雨情响应
  flood_sim.py        在线模拟/单点过程线/集合预报的计算核心
  app.<名字> 仍可读到以上模块的全部定义(兼容门面, 只读); 替换某个定义请作用于它所属的模块。

接口:
  GET  /api/health                          健康检查
  GET  /api/scenarios                       重现期场景(读 PostGIS flood_scenarios, 失败回退本地)
  GET  /api/flood_extent?return_period=100  淹没范围 GeoJSON
  GET  /api/flood_depth_png?return_period=100 水深色带 PNG(结果缓存)
  GET  /api/monthly_rain                    研究区逐月降雨(precip_tif 缺失时优雅回退)
  GET  /api/depth_hist?return_period=100    水深分布 + 预警等级(仅陆地, 排除河道)
  GET  /api/zone_flood?return_period=100    3×3 分区淹没占比(仅陆地)
  GET  /api/impact?return_period=100        淹没影响: 受影响建筑 + 人口(WorldPop) + 经济损失估算
  GET  /api/hotspots?return_period=100      易涝点 Top-N(按淹没面积排序)
  GET  /api/online_sim?rain_mm=200&c=0.5    在线模拟: 自定义雨量/径流系数实时反演(多洼地独立水面)
  GET  /api/hydrograph?lon=&lat=&rain_mm=   单点水淹过程线(24h 三角雨型逐时段水深序列)
  GET  /api/warning?return_period=100       分区预警等级(蓝/黄/橙/红) + 城市级预警发布
  GET  /api/evacuation?return_period=100    避难场所 + 疏散路径(A* 避水寻路)
  GET  /api/thematic_map?return_period=100  洪涝风险专题图 PNG(标题/图例/比例尺/指北针)
  GET  /api/realtime_rain                   实时雨情(演示数据, 每10分钟一情景)
  POST /api/assistant                       防汛智能问答(本地意图解析, 离线可用)
  GET  /api/report                          公众报汛列表
  POST /api/report                          公众报汛上报(可附照片)
  POST /api/report/{id}/status              报汛核实状态变更(需管理员)
  POST /api/auth/login                      用户登录(管理员/公众角色)
  GET  /api/auth/me                         当前登录用户
  POST /api/auth/logout                     退出登录
  GET  /api/realevent                       真实事件注册表(多事件)
  GET  /api/realevent/{event_id}            真实事件元数据(UNet 反演水深)
  GET  /api/realevent_extent?event=         真实事件淹没多边形(掩膜矢量化)
  GET  /api/geoscene                        GeoScene/ArcGIS Online 服务配置
  POST /api/predict                         上传 5 波段影像 -> UNet 水体掩膜 PNG
  静态: 前端页面/资源(白名单扩展名, 拒绝 .env/.pt/.npz 等敏感与大文件)

运行: uvicorn app:app --host 127.0.0.1 --port 8001
"""
import io, json, math, os, re, time, uuid, random, datetime, base64
import threading
from contextlib import closing
import numpy as np
try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None
from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401  PROJ 冲突修复(须在 import rasterio 之前)
from backend.floodviz.core import clock as app_clock  # 全站时间口径(北京时间): 零第三方依赖
import tifffile
import rasterio
from rasterio.windows import from_bounds
from PIL import Image
from fastapi import FastAPI, UploadFile, File, Query, Body, HTTPException, Depends, Request
from fastapi.responses import JSONResponse, Response, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.exceptions import RequestValidationError
import logging
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
_log = logging.getLogger("flood")


class _TokenRedactFilter(logging.Filter):
    """uvicorn 访问日志会把 query 里的 token 原文落盘(2026-10 审计 SEC-05):
    进入 stdout/容器日志/采集器, 也被浏览器历史与 Referer 带走。统一替换为 ***。"""
    _PAT = re.compile(r"([?&]token=)[^&\s]+")

    def filter(self, record):
        msg = record.getMessage()
        if "token=" in msg:
            record.msg = self._PAT.sub(r"\1***", msg)
            record.args = ()
        return True


logging.getLogger("uvicorn.access").addFilter(_TokenRedactFilter())

from backend.floodviz.paths import ROOT
# 读取 .env(可选): 提供 FLOOD_DB_* / GEOSCENE_* 配置; 未配置口令时数据库连接失败, 接口自动回退本地数据
if load_dotenv:
    load_dotenv(os.path.join(ROOT, ".env"))
def _env_port(name, default):
    try:
        port = int(os.environ.get(name, str(default)))
        if not 1 <= port <= 65535:
            raise ValueError
        return port
    except ValueError:
        _log.warning("%s 不是有效端口，使用默认值", name)
        return default


DB = dict(
    host=os.environ.get("FLOOD_DB_HOST", "localhost"),
    port=_env_port("FLOOD_DB_PORT", 5432),
    connect_timeout=3,
    options="-c statement_timeout=3000",
    dbname=os.environ.get("FLOOD_DB_NAME", "flood_analysis"),
    user=os.environ.get("FLOOD_DB_USER", "postgres"),
    password=os.environ.get("FLOOD_DB_PASSWORD"),
)
from backend.floodviz.core.config import (DEPTH_THRESH, RUNOFF_COEF, STUDY_WS,
                            DEPTH_BINS, cell_area_m2, gz_rainfall_intensity,
                            RETURNS, LON_MIN, LAT_MIN, LON_MAX, LAT_MAX)  # 全仓唯一权威常量
from backend.floodviz.storage.store import (_REPORT_DIR, _load_reports, _save_reports,
                    _report_lock,
                    _rate_ok, _client_ip, _clean_text,
                    _load_subscribers,
                    _verify_pw, _upgrade_pw, _load_users)
from backend.floodviz.storage import store as store  # 数据目录等运行期设置的权威来源(属性访问, 便于测试替换)
from backend.floodviz.core.render import colorize   # 水深色带唯一实现(app/导出脚本共用, ARC-01)
from rasterio.features import shapes as _rio_shapes
from backend.floodviz.ml.apply import load_model, predict_mask

# GeoScene / ArcGIS Online 服务(可选; 满足竞赛"不脱离GeoScene服务器端"要求)
# 配置任一项即启用对应部分(发布至少一个服务即可形成对 GeoScene 服务器端的依赖)
GEOSCENE_EXTENT_URL = os.environ.get("GEOSCENE_EXTENT_URL", "").strip()
GEOSCENE_DEPTH_URL = os.environ.get("GEOSCENE_DEPTH_URL", "").strip()
GEOSCENE_ENABLED = bool(GEOSCENE_EXTENT_URL or GEOSCENE_DEPTH_URL)

# ==== 外部集成(对标§四9/10/17/21; 全部可选, 缺配置自动回退演示/规则路径) ====
from backend.floodviz.core.externals import (fetch_openmeteo, llm_chat, notify_async, notify_due)
WECOM_WEBHOOK_URL = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
SMTP_CFG = {
    "host": os.environ.get("SMTP_HOST", "").strip(),
    "port": _env_port("SMTP_PORT", 587 if os.environ.get("SMTP_SECURITY") == "starttls" else 465),
    "security": os.environ.get("SMTP_SECURITY") or ("ssl" if os.environ.get("SMTP_USE_TLS", "1") != "0" else "none"),
    "user": os.environ.get("SMTP_USER", "").strip(),
    "password": os.environ.get("SMTP_PASSWORD", "").strip(),
    "use_tls": os.environ.get("SMTP_USE_TLS", "1").strip() != "0",
}
LLM_CFG = {
    "api_key": os.environ.get("LLM_API_KEY", "").strip(),
    "base_url": os.environ.get("LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").strip(),
    "model": os.environ.get("LLM_MODEL", "glm-4-flash").strip(),
}
# 预警触达冷却状态: 与报汛/订阅/用户表同在数据目录(FLOOD_DATA_DIR)。
# 容器内只有该目录可写; 放在代码目录下会让 notify_due 永远写不进盘, 发布预警恒失败。
_NOTIFY_STATE = os.path.join(store.DATA_DIR, "notify_state.json")

try:
    import psycopg2
except ImportError:
    psycopg2 = None


# ==== 分层(2026-12 重构): 计算与数据加载已迁出到 flood_*.py, 本文件只保留 HTTP 层 ====
# 地形/水深/建筑/人口是可替换的数据源接缝: 调用处一律写 flood_terrain.xxx()(调用时按模块属性取值),
# 这样测试里 monkeypatch.setattr(flood_terrain, ...) 对所有调用方同时生效。不要用裸名字调用它们。
from backend.floodviz.domain import terrain as flood_terrain
# 兼容门面(只读): 历史脚本与测试仍可写 app.<名字>。要替换某个定义, 请作用于它所属的模块 ——
# setattr(app, ...) 不会影响已迁出的代码。各模块职责见其文件头说明。
from backend.floodviz.domain.terrain import (  # noqa: F401
    POP_DENSITY,
    _dtm_m,
    _bld_m,
    _pop_m,
    _get_dtm,
    _flood_m,
    _get_flood_model,
    _load_depth_tif,
    _zone_ratios,
    _ring_area_m2,
    _get_buildings,
    PUBLIC_KEYS,
    _building_type,
    _get_pop,
    _sample_grid)
from backend.floodviz.domain.impact import (  # noqa: F401
    UNIT_COST,
    _HAZUS_CURVE_PTS,
    _interp_curve,
    _loss_rate,
    _building_loss,
    impact_stats,
    _ring_area_km2,
    hotspot_stats)
from backend.floodviz.domain.warning import (  # noqa: F401
    _WARN_RANK,
    _WARN_STYLE,
    _zone_depth_stats,
    _zone_level,
    _CITY_AREAS,
    _city_level_by_area,
    _compute_warning)
from backend.floodviz.domain.evacuation import (  # noqa: F401
    _evac_m,
    _SHELTER_KEYS,
    _pick_shelters,
    _astar,
    _nearest_cell,
    _island_labels,
    _evacuation_core,
    _evacuation_build)
from backend.floodviz.domain.thematic import (  # noqa: F401
    _THEME_BINS,
    _load_cjk_font,
    _HAZ_BINS,
    _theme_product_layers,
    _theme_hillshade,
    _theme_blend,
    _theme_grid_and_frame,
    _theme_decorate,
    _theme_legend,
    _theme_map_png)
from backend.floodviz.domain.rain import (  # noqa: F401
    _STATIONS,
    _om_now_index,
    _intensity_level,
    _realtime_rain_payload)
from backend.floodviz.domain.sim import (  # noqa: F401
    _C_LO,
    C_HI,
    _bathtub,
    _online_sim_core,
    _hydrograph_core,
    _ens_m,
    _design_rain,
    _ensemble_core)

# 交互式 API 文档默认关闭(不向访客暴露接口面); 设 FLOOD_DOCS=1 按需开启
_DOCS = os.environ.get("FLOOD_DOCS", "").strip() == "1"
_state = {"db_fallbacks": 0, "scenarios_source": "file"}
_db_fallback_lock = threading.Lock()


def _mark_db_fallback():
    with _db_fallback_lock:
        _state["db_fallbacks"] += 1

app = FastAPI(
    title="广东降雨洪涝可视化（vibe）服务层", version="1.7",
    docs_url="/docs" if _DOCS else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _DOCS else None,
    # 关闭斜杠自动重定向: 否则 "//x" 会被规范化链路兜回欢迎页(200 HTML),
    # 让 getJSON 的 r.ok 检查通过却解析出 HTML, 掩盖真实 404; 也防 "//key" 类探测借道
    redirect_slashes=False)
# 响应 gzip 压缩: Cesium/ECharts 等静态文本体积降 70–85%(首屏 4.7MB → ~1MB)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def _slow_request_log(request, call_next):
    """慢请求观测: >300ms 打 warning, 现场卡顿时可立刻定位是哪一端。"""
    t0 = time.perf_counter()
    resp = await call_next(request)
    ms = (time.perf_counter() - t0) * 1000
    if ms > 300:
        _log.warning("SLOW %s %s -> %d (%.0f ms)", request.method, request.url.path,
                     resp.status_code, ms)
    return resp


@app.exception_handler(HTTPException)
async def _http_exc_as_error(request, exc: HTTPException):
    """HTTPException 统一渲染为前端约定的 {"error": ...} 形状。"""
    return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def _validation_exc_as_error(request, exc: RequestValidationError):
    """422 校验错误同样渲染为 {"error": ...}(修聊天/前端读 d.error 得 undefined)。"""
    brief = "; ".join("%s %s" % (".".join(map(str, e.get("loc", [])[1:])), e.get("msg", ""))
                      for e in exc.errors()[:3])
    return JSONResponse({"error": "参数校验失败: " + brief}, status_code=422)


def _depth_or_404(return_period: int = Query(100, ge=2, le=100)):
    """公共依赖: 载入重现期水深栅格, 缺档统一 404(替代 6 处三行重复前奏)。"""
    d = flood_terrain._load_depth_tif(return_period)
    if d is None:
        raise HTTPException(status_code=404, detail="无 %d 年水深栅格" % return_period)
    return d


def get_conn():
    if psycopg2 is None:
        raise RuntimeError("psycopg2 未安装")
    return psycopg2.connect(**DB)


# colorize 已下沉 flood_render.py(共享唯一实现, 顶部 import 使用)


# 有界 single-flight 缓存；实现独立于 API，保留名称兼容已有调用。
from backend.floodviz.core.support import Memo as _Memo, RequestGuardMiddleware
app.add_middleware(RequestGuardMiddleware)

_png_m = _Memo()
_hist_m = _Memo()
_zone_m = _Memo()
_hotspot_m = _Memo()
_unc_m = _Memo()


# _bathtub 已下沉 _get_flood_model + flood_core(多洼地独立水面, 对标§四1)


# _cell_area_m2 已上提 pipeline_config.cell_area_m2(面积换算唯一权威, ARC-01)


# ==== 真实事件(多事件注册表) ====
def _check_event_registry(reg):
    """注册表须为 {default: 事件 id 或 null, events: [{id, name, dir}, ...]}(三个字段均为字符串)。
    不合规抛 ValueError, 由 _event_registry 按损坏处理 —— 消费方都是直接下标访问, 结构不对会 500。"""
    if not isinstance(reg, dict) or not isinstance(reg.get("events"), list):
        raise ValueError("须为含 events 数组的对象")
    if "default" not in reg or (reg["default"] is not None and not isinstance(reg["default"], str)):
        raise ValueError("default 须为事件 id 或 null")
    for ev in reg["events"]:
        if not isinstance(ev, dict) or not all(isinstance(ev.get(k), str) for k in ("id", "name", "dir")):
            raise ValueError("事件记录须含字符串字段 id/name/dir: %r" % (ev,))


def _event_registry():
    reg_p = os.path.join(ROOT, "realevent_out", "events.json")
    if os.path.exists(reg_p):
        try:
            with open(reg_p, encoding="utf-8") as f:
                reg = json.load(f)
            _check_event_registry(reg)
            return reg
        except Exception as e:
            _log.warning("事件注册表 realevent_out/events.json 解析失败或结构非法, 改用兜底注册表: %s", e)
    # 旧单事件布局兜底(产物在 realevent_out/ 根目录)
    if os.path.exists(os.path.join(ROOT, "realevent_out", "realevent.json")):
        return {"default": "yingde",
                "events": [{"id": "yingde", "name": "北江特大洪水(2022-06) · 英德城区", "dir": ""}]}
    return {"default": None, "events": []}


def _event_dir(event_id):
    reg = _event_registry()
    ev = next((e for e in reg["events"] if e["id"] == event_id), None)
    if ev is None:
        return None
    return os.path.join(ROOT, "realevent_out", ev.get("dir", ""))


# ---------------- API ----------------
def _artifact(rel):
    return os.path.exists(os.path.join(ROOT, rel))


_db_health_cache = None


def _db_reachable():
    global _db_health_cache
    now = time.monotonic()
    if _db_health_cache is not None and now - _db_health_cache[0] < 15:
        return _db_health_cache[1]
    result = False
    if psycopg2 is not None:
        try:
            with closing(get_conn()) as conn, conn.cursor() as cursor:
                cursor.execute("SELECT 1")
            result = True
        except Exception:
            _log.warning("PostGIS 健康探活失败", exc_info=True)
    _db_health_cache = (now, result)
    return result


def _query_db(sql, params=()):
    """有连接超时与语句超时；连接和游标均在 finally 中关闭。"""
    with closing(get_conn()) as conn, conn.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        columns = [column[0] for column in cursor.description]
    return columns, rows


@app.get("/api/health", tags=["系统"])
def health():
    """运行状态: 版本/DB 可达性/数据源策略/关键产物存在性/缓存观测/降级计数。
    DB 降级不再无声——这里能看出 scenarios 走的是库还是文件。"""
    memos = {"dtm": _dtm_m, "flood_model": _flood_m, "png": _png_m, "hist": _hist_m,
             "zone": _zone_m, "hotspot": _hotspot_m, "bld": _bld_m, "pop": _pop_m,
             "unc": _unc_m, "evac": _evac_m}
    hits = sum(m.stats()[0] for m in memos.values())
    misses = sum(m.stats()[1] for m in memos.values())
    return {
        "status": "ok", "service": "flood-viz-vibe", "version": app.version,
        "db_reachable": _db_reachable(), "db_first": _db_first(),
        "scenarios_source": _state.get("scenarios_source", "file"),
        "db_fallbacks": _state.get("db_fallbacks", 0),
        "store_quarantines": store._state_quarantines[0],
        "rate_keys": len(store._report_rl),
        "artifacts": {
            "design_storm_24h": _artifact(os.path.join("flood_out", "design_storm_24h.json")),
            "flood_tiles": _artifact(os.path.join("flood_out", "flood_tiles", "meta.json")),
            "unet_water_pt": _artifact(os.path.join("unet_out", "unet_water.pt")),
            "study_dtm": _artifact(os.path.join("dem", "study_dtm.tif")),
            "scenarios_json": _artifact(os.path.join("flood_out", "scenarios.json")),
            "config_local_js": _artifact(os.path.join("frontend", "assets", "config.local.js")),
        },
        "cache": {"hits": hits, "misses": misses,
                  "hit_rate": round(hits / max(hits + misses, 1), 3),
                  "sizes": {k: len(m._data) for k, m in memos.items()}},
    }


_uncertainty_cache = None


def _get_uncertainty():
    """缓存读 flood_out/uncertainty.json(tools/uncertainty_bands.py 生成); 缺失返回 None。"""
    def _load():
        p = os.path.join(ROOT, "flood_out", "uncertainty.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        return None
    return _unc_m.get_or_compute("unc", _load)


def _db_first():
    """数据源策略: 默认本地优先(与重算管线/栅格端点同源, 避免 DB 旧快照与新结果自相矛盾);
    .env 设 FLOOD_DB_FIRST=1 时恢复"库优先、失败回退本地"(PostGIS 演示模式)。"""
    return os.environ.get("FLOOD_DB_FIRST", "").strip() == "1"


@app.get("/api/scenarios", tags=["情景与栅格"])
def scenarios():
    source = "local"
    base = None
    if _db_first():
        try:
            cols, rows = _query_db("""SELECT return_period_y, rain_mm, runoff_depth_m, water_level_m,
                                      max_depth_m, mean_depth_m, flooded_area_km2, flooded_cells, river_cells
                               FROM flood_scenarios ORDER BY return_period_y""")
            base = [dict(zip(cols, row, strict=False)) for row in rows]
            source = "postgis"
        except Exception as e:
            _log.warning("PostGIS flood_scenarios 查询失败, 回退本地文件: %s", e)
            _mark_db_fallback()
            base = None
    if base is None:
        # 本地文件(与 pipeline/bathtub_flood.py 重算产物同源)
        p = os.path.join(ROOT, "flood_out", "scenarios.json")
        if not os.path.exists(p):
            return JSONResponse({"error": "scenarios.json 缺失, 请先运行 pipeline/bathtub_flood.py"}, status_code=404)
        with open(p, encoding="utf-8") as f:
            base = json.load(f)
    # 合并不确定性带(降雨 ±20% 敏感性, tools/uncertainty_bands.py 预生成)
    unc = _get_uncertainty()
    if unc:
        for s in base:
            u = unc.get("scenarios", {}).get(str(s.get("return_period_y")))
            if not u:
                continue
            s["W_low_m"], s["W_high_m"] = u["W"]["low"], u["W"]["high"]
            s["area_low_km2"], s["area_high_km2"] = u["area_km2"]["low"], u["area_km2"]["high"]
            s["uncertainty_note"] = unc.get("note", "")
    for s in base:
        s["source"] = source
    _state["scenarios_source"] = source
    return base


@app.get("/api/flood_extent", tags=["情景与栅格"])
def flood_extent(return_period: int = Query(100, ge=2, le=100)):
    if _db_first():
        try:
            _, rows = _query_db("SELECT ST_AsGeoJSON(geom) FROM flood_extent WHERE return_period_y=%s",
                                (return_period,))
            feats = [{"type": "Feature", "geometry": json.loads(row[0]), "properties": {}}
                     for row in rows]
            if feats:
                _state["scenarios_source"] = "postgis"
                return {"type": "FeatureCollection", "features": feats, "source": "postgis"}
        except Exception as e:
            _log.warning("PostGIS flood_extent(T=%s) 查询失败, 回退本地文件: %s", return_period, e)
            _mark_db_fallback()
    # 本地 geojson(与 pipeline/bathtub_flood.py 重算产物同源; 只有 2/5/10/50/100 五档, 其余重现期 404)
    p = os.path.join(ROOT, "flood_out", "flood_extent_%dy.geojson" % return_period)
    if not os.path.exists(p):
        return JSONResponse({"error": "无 %d 年一遇的淹没范围数据(可用: 2/5/10/50/100)" % return_period},
                            status_code=404)
    with open(p, encoding="utf-8") as f:
        gj = json.load(f)
    gj["source"] = "local"
    _state["scenarios_source"] = "local"
    return gj


@app.get("/api/flood_depth_png", tags=["情景与栅格"])
def flood_depth_png(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100)):
    def _render():
        z, _ = flood_terrain._get_dtm()
        buf = io.BytesIO()
        colorize(d, land=z > 0).save(buf, format="PNG")   # 仅陆域着色, 排除常年河道
        return buf.getvalue()
    return Response(content=_png_m.get_or_compute(return_period, _render), media_type="image/png")


_monthly_cache = None


@app.get("/api/monthly_rain", tags=["情景与栅格"])
def monthly_rain():
    """研究区 5 年逐月降雨(mm), 供数据大屏「降雨态势」图。precip_tif 未随仓库分发时优雅回退。
    结果进程级缓存(数据只读); 命中时仍轻量核验文件存在(环境变化/测试打桩需能触发回退)。"""
    global _monthly_cache
    paths = [os.path.join(ROOT, "precip_tif", "precip_%d.tif" % yr) for yr in (2021, 2022, 2023, 2024, 2025)]
    if _monthly_cache is not None and all(os.path.exists(p) for p in paths):
        return _monthly_cache
    years = [2021, 2022, 2023, 2024, 2025]  # 降雨年份(与 RETURNS 重现期档位无关)
    out = {}
    for yr, p in zip(years, paths, strict=False):
        if not os.path.exists(p):
            _monthly_cache = None
            return {"years": [], "months": [], "monthly_rain": {},
                    "note": "precip_tif 数据未分发, 降雨态势不可用"}
        with rasterio.open(p) as src:
            w = from_bounds(*STUDY_WS, src.transform).round_offsets().round_lengths()
            d = src.read(window=w).astype("float32")
        d[d == -32768] = np.nan
        out[yr] = [round(float(np.nanmedian(d[b])) * 0.1, 1) for b in range(12)]
    _monthly_cache = {"years": years, "months": list(range(1, 13)), "monthly_rain": out}
    return _monthly_cache


@app.get("/api/depth_hist", tags=["情景与栅格"])
def depth_hist(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100)):
    """水深分布直方图 + 预警等级统计(按重现期, 仅陆地淹没, 排除河道)。"""
    def _compute():
        # 排除河道(z<=0): 只统计陆地淹没水深, 与淹没范围一致, 避免河道深水扭曲分布
        z, _ = flood_terrain._get_dtm()
        dd = d[(d > DEPTH_THRESH) & (z > 0)]
        bins = DEPTH_BINS
        labels = ["0-0.5m", "0.5-1m", "1-2m", "2-3m", "3-5m", ">5m"]
        counts = [int(((dd > lo) & (dd <= hi)).sum()) for lo, hi in bins]
        warn = {"蓝": int((dd <= 0.5).sum()), "黄": int(((dd > 0.5) & (dd <= 1)).sum()),
                "橙": int(((dd > 1) & (dd <= 2)).sum()), "红": int((dd > 2).sum())}
        return {"return_period": return_period, "labels": labels, "counts": counts, "warn": warn}
    return _hist_m.get_or_compute(return_period, _compute)


@app.get("/api/geoscene", tags=["GeoScene"])
def geoscene():
    """GeoScene/ArcGIS Online 服务配置。未配置时 enabled=false, 前端回退本地数据。"""
    return {
        "enabled": GEOSCENE_ENABLED,
        "extent_url": GEOSCENE_EXTENT_URL,
        "depth_url": GEOSCENE_DEPTH_URL,
        "note": "未配置时前端自动回退读取本地 flood_out/ 数据",
    }


@app.get("/api/zone_flood", tags=["影响分析"])
def zone_flood(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100),
               grid: int = Query(3, ge=2, le=4)):
    """grid×grid 网格分区淹没占比: "陆地淹没(depth>0且z>0)占陆地之比"。
    排除珠江河道(常年水体, 非淹没), 与淹没范围/水深分布口径一致。"""
    def _compute():
        z, _ = flood_terrain._get_dtm()
        return {"return_period": return_period, "grid": grid, "n": grid * grid,
                "zones": _zone_ratios(z, d, grid)}
    return _zone_m.get_or_compute((return_period, grid), _compute)


@app.get("/api/impact", tags=["影响分析"])
def impact(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100),
           loss_curve: str = Query("demo", pattern="^(demo|hazus)$",
                                   description="损失率曲线: demo=示例参数 / hazus=HAZUS式分类型示意")):
    """淹没影响统计: 受影响建筑(质心处水深>0.05m, Top5 列出最深)与受影响人口(WorldPop)。"""
    try:
        _, transform = flood_terrain._get_dtm()
        return {"return_period": return_period, **impact_stats(d, transform, loss_curve)}
    except RuntimeError as e:
        # 仅数据缺失类配置错误回 404(消息为仓库自有文案, 非内部异常原文)
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception:
        _log.exception("%s 内部错误(真实缺陷, 按 500 上报排查)", "impact")
        return JSONResponse({"error": "服务内部错误, 请联系维护者查看日志"}, status_code=500)


@app.get("/api/hotspots", tags=["影响分析"])
def hotspots(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100),
             top: int = Query(8, ge=1, le=20)):
    """易涝点 Top-N: 按淹没斑块面积排序(仅陆地淹没), 含最大/平均水深与定位 bbox。"""
    def _compute():
        z, transform = flood_terrain._get_dtm()
        flood = (d > DEPTH_THRESH) & (z > 0)
        return {"return_period": return_period, "hotspots": hotspot_stats(flood, d, transform, top)}
    return _hotspot_m.get_or_compute((return_period, top), _compute)


@app.get("/api/critical_assets", tags=["影响分析"])
def critical_assets(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100)):
    """关键设施影响清单(参考 Esri Flood Impact Analysis):
    公共设施(学校/医院/文体/政务等)在质心处的水深与受淹状态, 按水深降序。
    水深口径与 /api/impact 一致: 仅陆域淹没(河道常年水体不计)。"""
    z, transform = flood_terrain._get_dtm()
    d_land = np.where(z > 0, d, 0.0)
    items = []
    for b in flood_terrain._get_buildings():
        if b["btype"] != "公共":
            continue
        dv = _sample_grid(d_land, transform, b["lon"], b["lat"])
        depth = round(dv, 2) if (dv is not None and dv > DEPTH_THRESH) else 0.0
        zg = _sample_grid(z, transform, b["lon"], b["lat"])
        items.append({"name": b["name"] or "公共设施", "lon": b["lon"], "lat": b["lat"],
                      "height_m": b["height_m"], "btype": b["btype"],
                      "ground_m": round(zg, 2) if zg is not None else None,
                      "depth_m": depth, "flooded": depth > 0,
                      "loss_wan": round(_building_loss(b, dv), 1) if (dv is not None and dv > 0) else 0.0})
    # 排序: 受淹按水深降序; 未受淹按地面高程升序(最接近水线 = 最脆弱)
    items.sort(key=lambda x: (-x["depth_m"],
                              x["ground_m"] if x["ground_m"] is not None else 999.0))
    note = ""
    if items and not any(x["flooded"] for x in items):
        note = ("本情景公共设施均高于水面(珠江新城商务区公共设施基底较高); "
                "清单按地面高程升序列出最脆弱设施, 供竖向避险与转移参考。")
    return {"return_period": return_period,
            "total_public": len(items),
            "flooded": sum(1 for x in items if x["flooded"]),
            "note": note,
            "assets": items}


@app.get("/api/online_sim", tags=["在线模拟"])
def online_sim(request: Request,
               rain_mm: float = Query(..., gt=0, le=2000),
               c: float = Query(RUNOFF_COEF, ge=_C_LO, le=C_HI),
               top: int = Query(5, ge=1, le=20),
               drain_mm: float = Query(0, ge=0, le=60,
                                       description="排水系统 24h 折减能力(mm), 工程方案预演")):
    """在线模拟: 输入 24h 雨量(mm)与综合径流系数 c(0.05-0.95, 海绵城市改造可降低 c)
    → 多洼地独立水面实时反演水位/淹没范围/分区占比/影响统计/易涝点。
    drain_mm>0 演示工程调度预案(泵站/管网折减, 对标§四14)。默认 c 与重现期场景同口径。
    同步 def(FastAPI 自动进线程池); 全图反演是重计算 → 30 次/分钟频控(24h 演进动画 8 步不受限)。"""
    if not _rate_ok("sim:" + _client_ip(request), limit=30, window=60.0):
        return JSONResponse({"error": "请求过于频繁, 请稍后再试"}, status_code=429)
    try:
        return _online_sim_core(rain_mm, c, top, drain_mm=drain_mm)
    except RuntimeError as e:
        # 仅数据缺失类配置错误回 404(消息为仓库自有文案, 非内部异常原文)
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception:
        _log.exception("%s 内部错误(真实缺陷, 按 500 上报排查)", "online_sim")
        return JSONResponse({"error": "服务内部错误, 请联系维护者查看日志"}, status_code=500)


@app.get("/api/hydrograph", tags=["在线模拟"])
def hydrograph(request: Request,
               lon: float = Query(..., ge=113.0, le=114.0),
               lat: float = Query(..., ge=22.5, le=23.8),
               rain_mm: float = Query(200, gt=0, le=2000),
               c: float = Query(RUNOFF_COEF, ge=_C_LO, le=C_HI)):
    """单点水淹过程线(对标§四13): 24h 三角形设计雨型(峰现系数 0.4, 与前端演进动画同口径)
    → 逐时段累积径流 → 多洼地反演 → 采样点"何时开始淹/水深过程"时间序列。
    体积守恒模型无出流过程, 序列为单调涨水段(退水需水动力/管网出流, 见路线图);
    未淹点 onset/peak 为 null。与 /api/online_sim 共享频控(每次 16 档反演, 查表级)。"""
    if not _rate_ok("sim:" + _client_ip(request), limit=30, window=60.0):
        return JSONResponse({"error": "请求过于频繁, 请稍后再试"}, status_code=429)
    try:
        out = _hydrograph_core(lon, lat, rain_mm, c)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    if "error" in out:
        return JSONResponse(out, status_code=400)
    return out


@app.get("/api/realevent", tags=["真实事件"])
def realevent_list():
    """真实事件注册表(多事件): [{id, name}] + 默认事件。"""
    reg = _event_registry()
    return {"default": reg["default"],
            "events": [{"id": e["id"], "name": e["name"]} for e in reg["events"]]}


@app.get("/api/realevent/{event_id}", tags=["真实事件"])
def realevent_meta(event_id: str):
    """真实事件元数据(UNet 反演水深)+ 事件档案(摘要/历时/峰值/数据源/验证说明)。
    档案字段来自 realevent_events.json 的 archive 节点(参考 USGS Flood Event Viewer 事件档案模式)。"""
    d = _event_dir(event_id)
    if d is None:
        return JSONResponse({"error": "未知事件 %s" % event_id}, status_code=404)
    p = os.path.join(d, "realevent.json")
    if not os.path.exists(p):
        return JSONResponse({"error": "事件数据未生成, 请先运行 pipeline/realevent_beijiang.py --event %s" % event_id},
                            status_code=404)
    with open(p, encoding="utf-8") as f:
        meta = json.load(f)
    meta["dir"] = os.path.relpath(d, ROOT).replace("\\", "/")
    # 事件档案: 从管线配置 realevent_events.json 的 archive 节点合并输出
    evcfg_p = os.path.join(ROOT, "realevent_events.json")
    if os.path.exists(evcfg_p):
        try:
            with open(evcfg_p, encoding="utf-8") as f:
                evcfg = json.load(f)
            if isinstance(evcfg.get(event_id, {}).get("archive"), dict):
                meta["archive"] = evcfg[event_id]["archive"]
        except Exception as e:
            _log.warning("事件档案(archive)合并失败 %s: %s", event_id, e)
    return meta


@app.get("/api/realevent_extent", tags=["真实事件"])
def realevent_extent(event: str = Query(None)):
    """真实事件 UNet 淹没范围矢量: 从 flood_mask.png 矢量化淹没多边形(4326)。
    供前端把三维水面裁剪成实际淹没形状。"""
    ev_id = event or _event_registry()["default"]
    if not ev_id:
        return JSONResponse({"error": "真实事件数据缺失"}, status_code=404)
    d = _event_dir(ev_id)
    if d is None:
        return JSONResponse({"error": "未知事件 %s" % ev_id}, status_code=404)
    mask_p = os.path.join(d, "flood_mask.png")
    meta_p = os.path.join(d, "realevent.json")
    if not os.path.exists(mask_p) or not os.path.exists(meta_p):
        return JSONResponse({"error": "真实事件数据缺失"}, status_code=404)
    from rasterio.transform import from_origin
    with Image.open(mask_p) as mask_img:
        m = np.asarray(mask_img) > 128
    with open(meta_p, encoding="utf-8") as f:
        meta = json.load(f)
    west, south, east, north = meta["bbox"]
    rows, cols = m.shape
    tr = from_origin(west, north, (east - west) / cols, (north - south) / rows)
    feats = []
    for g, v in _rio_shapes(m.astype("uint8"), mask=m, transform=tr):
        if v == 1:
            feats.append({"type": "Feature", "geometry": g, "properties": {}})
    return {"type": "FeatureCollection", "features": feats}


MAX_PREDICT_BYTES = 64 * 1024 * 1024
MAX_PREDICT_PIXELS = 2048 * 2048
MAX_PREDICT_DECODE_BYTES = 128 * 1024 * 1024
_predict_slots = threading.BoundedSemaphore(2)


def _read_capped(stream, cap=MAX_PREDICT_BYTES):
    """流式截断读取: 边读边弃, 峰值内存有界。
    (SEC-03: 旧版先整份 read 进内存再判长, 2GB 恶意请求即可打爆进程)"""
    buf = bytearray()
    while True:
        chunk = stream.read(1 << 20)
        if not chunk:
            break
        buf += chunk
        if len(buf) > cap:
            raise HTTPException(status_code=413, detail="文件超过 64MB 上限")
    return bytes(buf)


@app.post("/api/predict", tags=["UNet推理"])
def predict(request: Request, file: UploadFile = File(...)):
    """UNet 水体提取: 上传 5 波段 GeoTIFF -> 水体二值掩膜 PNG。
    归一化用 unet_apply.predict_mask 的 auto 策略(与真实事件管线同一路径)。
    同步 def(FastAPI 自动进线程池)不阻塞事件循环; unet_apply.load_model 进程级缓存模型。
    上限 64MB(流式截断); CPU 推理是全站最贵计算 → 5 次/分钟频控; 非 GeoTIFF 输入归 400。"""
    if not _rate_ok("predict:" + _client_ip(request), limit=5, window=60.0):
        return JSONResponse({"error": "请求过于频繁, 请稍后再试"}, status_code=429)
    ckpt = os.path.join(ROOT, "unet_out", "unet_water.pt")
    if not os.path.exists(ckpt):
        return JSONResponse({"error": "模型尚未训练完成"}, status_code=503)
    try:
        load_model(ckpt)    # 进程级缓存: 权重损坏/不兼容在解析输入之前暴露, 与"输入不支持"区分开(2026-12-25 审计 P2-4)
    except Exception:
        _log.exception("UNet 模型加载失败(权重损坏或不兼容), /api/predict 暂不可用")
        return JSONResponse({"error": "模型加载失败, 服务暂不可用"}, status_code=503)
    try:
        data = _read_capped(file.file)
        if not _predict_slots.acquire(blocking=False):
            raise HTTPException(503, "推理任务繁忙，请稍后重试")
        try:
            with tifffile.TiffFile(io.BytesIO(data)) as tf:
                if not tf.series:
                    raise HTTPException(400, "TIFF 中没有影像")
                series = tf.series[0]
                shape = series.shape
                if len(shape) != 3 or (shape[-1] != 5 and shape[0] != 5):
                    raise HTTPException(400, "输入应为 5 波段影像 (H,W,5) 或 (5,H,W)")
                height, width = shape[:2] if shape[-1] == 5 else shape[1:]
                if (height * width > MAX_PREDICT_PIXELS or
                        math.prod(shape) * (series.dtype.itemsize + 4) > MAX_PREDICT_DECODE_BYTES):
                    raise HTTPException(413, "影像像素或解码内存超过上限")
                I = series.asarray().astype(np.float32, copy=False)
            if I.shape[-1] != 5:
                I = I.transpose(1, 2, 0)
            if not np.isfinite(I).all():
                raise HTTPException(400, "影像包含非有限数值")
            mask = predict_mask(I, 128, ckpt_path=ckpt)
        finally:
            _predict_slots.release()
        buf = io.BytesIO()
        Image.fromarray(mask, "L").save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png")
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("UNet 推理失败(输入不支持或文件损坏): %s", e)
        return JSONResponse({"error": "推理失败: 输入不是受支持的 5 波段 GeoTIFF"}, status_code=400)


# ================= 复赛增强: 预警 / 疏散 / 专题图 / 问答 / 雨情 / 报汛 / 认证 =================

# ==== 用户认证(轻量: 文件用户表 + 内存 token, 管理员/公众两角色) ====
_tokens = {}   # token -> {username, role, ts}
_tokens_lock = threading.RLock()


def _gc_tokens():
    """会话清扫与登录写入共享锁；保留最多 4096 个活跃会话。"""
    with _tokens_lock:
        now = time.time()
        expired = [k for k, v in _tokens.items() if now - v["ts"] > 12 * 3600]
        for key in expired:
            _tokens.pop(key, None)
        for key in sorted(_tokens, key=lambda k: _tokens[k]["ts"])[:max(0, len(_tokens) - 4096)]:
            _tokens.pop(key, None)


def _current_user(req_token):
    with _tokens_lock:
        t = _tokens.get(req_token) if req_token else None
        if not t:
            return None
        if time.time() - t["ts"] > 12 * 3600:
            _tokens.pop(req_token, None)
            return None
        return {"username": t["username"], "role": t["role"]}


def _require_admin(req_token):
    u = _current_user(req_token)
    if not u or u["role"] != "admin":
        return None
    return u


def _token_from(request, query_token):
    """token 提取: 优先 Authorization: Bearer / x-auth-token 头, query 兼容。
    (SEC-05: query 里的 token 会进访问日志与浏览器历史; 头部优先, query 仅为兼容存量前端)"""
    auth = (request.headers.get("authorization") or "") if request else ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if request is not None:
        h = request.headers.get("x-auth-token")
        if h:
            return h
    return query_token


def _local_demo_request(request):
    """请求是否来自本机。部署在可信反代之后(FLOOD_TRUST_PROXY=1)时 socket 对端恒为反代本身(127.0.0.1),
    必须改看转发的真实客户端地址(与频控同口径), 否则"演示账号仅限本机访问"对外网访客形同虚设。"""
    import ipaddress
    from backend.floodviz.storage import store as store
    if store._TRUST_PROXY:
        host = store._client_ip(request)
    else:
        host = request.client.host if request.client else ""
    if host == "testclient":
        return True  # ASGI TestClient，无真实网络对端
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@app.get("/api/auth/config")
def auth_config(request: Request):
    from backend.floodviz.storage import store as store
    return {"demo": store.demo_enabled() and _local_demo_request(request)}


@app.post("/api/auth/login")
def auth_login(request: Request, payload: dict = Body(...)):
    uname = str(payload.get("username", "")).strip()
    pw = str(payload.get("password", ""))
    # 爆破防护(SEC-02): IP+用户名双键滑窗限流 5 次/分钟;
    # 叠加纯 IP 维度 30 次/分钟(2026-10 审计 BE-05: 轮换用户名的口令喷洒可绕过双键)
    if not _rate_ok("login:%s|%s" % (_client_ip(request), uname[:40]), limit=5, window=60.0):
        return JSONResponse({"error": "尝试过于频繁, 请 1 分钟后再试"}, status_code=429)
    if not _rate_ok("login_ip:" + _client_ip(request), limit=30, window=60.0):
        return JSONResponse({"error": "尝试过于频繁, 请 1 分钟后再试"}, status_code=429)
    from backend.floodviz.storage import store as store
    if len(uname) > 120 or len(pw) > 1024:
        return JSONResponse({"error": "用户名或密码错误"}, status_code=401)
    if store.demo_enabled() and not _local_demo_request(request):
        return JSONResponse({"error": "演示账号仅限本机访问"}, status_code=403)
    users = _load_users()
    found = next(((i, user) for i, user in enumerate(users) if user["username"] == uname), None)
    if found is None:
        store._hash_pw(pw, "unknownuserdummysalt")  # 与 PBKDF2 用户错误口令等价工作量
        return JSONResponse({"error": "用户名或密码错误"}, status_code=401)
    i, user = found
    verified = _verify_pw(pw, user)
    if not str(user.get("hash", "")).startswith("pbkdf2$"):
        store._hash_pw(pw, "legacy-user-dummy-salt")
    if not verified:
        return JSONResponse({"error": "用户名或密码错误"}, status_code=401)
    if not store.demo_enabled() and pw in ("admin123", "123456"):
        return JSONResponse({"error": "该账号仍使用演示口令，请维护者重设口令"}, status_code=503)
    _upgrade_pw(users, i, pw)
    with _tokens_lock:
        tok = uuid.uuid4().hex
        _tokens[tok] = {"username": uname, "role": user["role"], "ts": time.time()}
        _gc_tokens()
    exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=12)).isoformat()
    return {"token": tok, "username": uname, "role": user["role"],
            "expires_at": exp, "expires_in_hours": 12}


@app.get("/api/auth/me")
def auth_me(request: Request, token: str = Query(None)):
    u = _current_user(_token_from(request, token))
    if not u:
        return JSONResponse({"error": "未登录"}, status_code=401)
    return u


@app.post("/api/auth/logout")
def auth_logout(payload: dict = Body(...)):
    with _tokens_lock:
        _tokens.pop(str(payload.get("token", "")), None)
    return {"ok": True}


_warn_cache = {}


@app.get("/api/warning", tags=["预警发布"])
def warning(return_period: int = Query(100, ge=2, le=100)):
    key = ("T", return_period)
    if key in _warn_cache:
        w = dict(_warn_cache[key])
        w["published_at"] = _now_cn().strftime("%Y-%m-%d %H:%M:%S")   # 缓存命中也用新鲜发布时间
    else:
        d = flood_terrain._load_depth_tif(return_period)
        if d is None:
            return JSONResponse({"error": "无 %d 年水深栅格" % return_period}, status_code=404)
        w = _compute_warning(flood_terrain._get_dtm()[0], d, "%d年一遇" % return_period)
        _warn_cache[key] = w
        w = dict(w)
    # 订阅触达(参考 Flood Hub Email Subscriptions): 橙/红预警触发
    # 2026-10 对标§四21: 配置 WECOM_WEBHOOK_URL / SMTP_* 后真实发送(企业微信+邮件),
    # 同"情景+等级"30 分钟冷却去重; 未配置时保持原演示统计口径, 后台发送不阻塞响应
    if _WARN_RANK.get(w.get("city_level", "无"), 0) >= 2:
        channel = "企业微信+邮件" if (WECOM_WEBHOOK_URL or SMTP_CFG["host"]) else "邮件(演示登记, 未真实发送)"
        note = "仅展示预警；通知须由管理员显式发布，且仅发往已确认的相应分区订阅"
        # 订阅统计只是附加信息: 订阅表受损不能拖垮预警主体(2026-12-25 审计 P2-2)
        try:
            subscribers = len(_load_subscribers())
        except store.StoreUnavailable as e:
            _log.warning("订阅存储不可用, /api/warning 的订阅统计暂缺: %s", e)
            w["notify"] = {"subscribers": None, "channel": channel, "note": "订阅存储不可用, 订阅统计暂缺; " + note,
                           "sent": False, "degraded": True}
        else:
            w["notify"] = {"subscribers": subscribers, "channel": channel, "note": note, "sent": False}
    return w


@app.get("/api/evacuation", tags=["疏散分析"])
def evacuation(return_period: int = Query(100, ge=2, le=100),
               max_routes: int = Query(4, ge=1, le=8)):
    """避难场所与疏散路径: 主要易涝点 → 最近可达避难场所, A* 网格寻路(深水阻断/浅水涉水)。"""
    try:
        res = _evacuation_core(return_period, max_routes)
    except RuntimeError as e:
        # 仅数据缺失类配置错误回 404(消息为仓库自有文案, 非内部异常原文)
        return JSONResponse({"error": str(e)}, status_code=404)
    except Exception:
        _log.exception("%s 内部错误(真实缺陷, 按 500 上报排查)", "evacuation")
        return JSONResponse({"error": "服务内部错误, 请联系维护者查看日志"}, status_code=500)
    if res is None:
        return JSONResponse({"error": "无 %d 年水深栅格" % return_period}, status_code=404)
    return res


# ==== 洪涝风险专题图 PNG(纯 PIL 出图: 标题/图例/比例尺/指北针/落款, 无 matplotlib 依赖) ====
_theme_cache = {}                       # (重现期, 产品, None) -> PNG 字节; 自定义标题不入缓存
_theme_cache_lock = threading.Lock()    # 淘汰与写入共用同一把锁
_THEME_CACHE_MAX = 64


@app.get("/api/thematic_map", tags=["专题图"])
def thematic_map(request: Request, return_period: int = Query(100, ge=2, le=100),
                 title: str = Query(None, max_length=60),
                 product: str = Query("extent", pattern="^(extent|facilities|hazard)$")):
    """Copernicus EMS 风格专题图产品系列(map series):
    extent=淹没范围(默认) / facilities=受影响关键设施 / hazard=洪涝危险分级。
    三种产品共用一套制图模板(标题块/3×3分区/指北针/比例尺/图例/落款), 成套交付。
    缓存前置且命中不计频控: 专题图页每次切换请求 3 张图, 命中也计数会让正常浏览撞 429,
    频控只约束真正的渲染。自定义标题不进缓存(key 含用户输入, 防缓存膨胀与挤出默认产品)。
    渲染逻辑在 _theme_map_png 及其 5 个 _theme_* 辅助函数。"""
    if title and any(ord(char) < 32 or ord(char) == 127 for char in title):
        raise HTTPException(400, "标题含控制字符")
    key = (return_period, product, title or None)
    cached = _theme_cache.get(key)
    if cached is not None:
        return Response(content=cached, media_type="image/png")
    if not _rate_ok("theme:" + _client_ip(request), limit=10):
        raise HTTPException(429, "专题图渲染过于频繁")
    d = flood_terrain._load_depth_tif(return_period)
    if d is None:
        return JSONResponse({"error": "无 %d 年水深栅格" % return_period}, status_code=404)
    z, transform = flood_terrain._get_dtm()
    png = _theme_map_png(return_period, title, product, d, z, transform)
    if key[2] is None:
        with _theme_cache_lock:
            if len(_theme_cache) >= _THEME_CACHE_MAX:
                _theme_cache.pop(next(iter(_theme_cache)))
            _theme_cache[key] = png
    return Response(content=png, media_type="image/png")


# 时间口径统一走 app_clock(北京时间, 不依赖宿主机时区); 保留旧名兼容既有调用
_CN_TZ = app_clock.CN_TZ
_now_cn = app_clock.now


@app.get("/api/realtime_rain", tags=["实时雨情"])
def realtime_rain():
    """实时雨情(对标§四9): 优先 Open-Meteo 实况(近24h 逐时降雨→强度分级/站点卡/12h趋势);
    外网不可用或接口失败时回退确定性演示情景(每10分钟一情景), 服务永不因外网 5xx。"""
    om = fetch_openmeteo(past_days=1, forecast_days=3)
    if om is not None:
        return _realtime_rain_payload(om)
    slot = int(time.time() // 600)
    rng = random.Random(slot * 7919)
    # 过去24h逐时雨量: 30%概率处于一场降雨过程中(前强后弱), 否则平稳
    in_storm = rng.random() < 0.45
    hours = []
    for i in range(24):
        if in_storm:
            peak = 22 - i * 0.7     # 当前时次最强, 向过去递减
            hours.append(max(0.0, rng.gauss(max(0.8, peak), 3.0)) if i >= 18 else max(0.0, rng.gauss(1.2, 1.5)))
        else:
            hours.append(max(0.0, rng.gauss(0.8, 1.4)) if rng.random() < 0.4 else 0.0)
    stations = []
    for name, lon, lat in _STATIONS:
        h1 = round(min(60.0, max(0.0, rng.gauss(hours[-1] + 1.5, 2.5))), 1)
        acc = round(sum(hours) + rng.uniform(-8, 8), 1)
        stations.append({"name": name, "lon": lon, "lat": lat,
                         "hour_rain_mm": max(0.0, h1), "rain24h_mm": max(0.0, acc)})
    last1 = hours[-1]
    # 最近 12 小时趋势: hours[-12:] 对应 now-11h..now, 标签须与值同时序
    trend = [{"hour": (_now_cn() - datetime.timedelta(hours=11 - i)).strftime("%H:%M"),
              "mm": round(v, 1)} for i, v in enumerate(hours[-12:])]
    level, advice = _intensity_level(last1)
    return {"updated_at": _now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "slot_minutes": 10, "city_hour_rain_mm": round(last1, 1),
            "city_rain24h_mm": round(sum(hours), 1),
            "intensity_level": level, "advice": advice,
            "stations": stations, "trend_12h": trend,
            "note": "Open-Meteo 不可用, 已回退演示数据: 每10分钟一个确定性雨情情景"}


@app.get("/api/forecast_flood", tags=["实时雨情"])
def forecast_flood(request: Request, c: float = Query(RUNOFF_COEF, ge=_C_LO, le=C_HI)):
    """天气预报驱动的内涝风险推演(对标§四10, Google Flood Hub 模式):
    Open-Meteo(底层 GFS/ICON)未来 72h 逐时降雨 → 6/12/24/48/72h 累计径流
    → 多洼地反演 → 各时距淹没面积/水位/城市预警等级时间线; 附最恶劣时距的淹没
    多边形供三维直接上图。接口失败回 503 并说明(预报无演示兜底: 假预报比没预报更糟)。"""
    if not _rate_ok("fc:" + _client_ip(request), limit=10, window=60.0):
        return JSONResponse({"error": "请求过于频繁, 请稍后再试"}, status_code=429)
    om = fetch_openmeteo(past_days=0, forecast_days=3)
    if om is None:
        return JSONResponse({"error": "降雨预报源(Open-Meteo)当前不可用, 请稍后重试"}, status_code=503)
    idx = _om_now_index(om)
    fut = om["precip"][idx + 1:]                     # 未来逐时(不含当前时次)
    if len(fut) < 48:
        return JSONResponse({"error": "预报序列过短"}, status_code=503)
    model, transform = flood_terrain._get_flood_model()
    z = model.z.astype("float32")
    land = z > 0
    area = cell_area_m2(transform)
    dep_lab2d = model._dep_lab.reshape(z.shape)
    series, worst = [], None
    for h in (6, 12, 24, 48, 72):
        cum_mm = sum(fut[:h])
        depth, finfo = model.flood(cum_mm / 1000.0 * c, area)
        flooded = (depth > DEPTH_THRESH) & land
        km2 = round(float(flooded.sum() * area) / 1e6, 3)
        lv = _city_level_by_area(km2)
        series.append({"t_h": h, "rain_cum_mm": round(cum_mm, 1),
                       "flooded_area_km2": km2,
                       "water_level_m": round(float(finfo["water_level_m"]), 2),
                       "city_level": lv})
        if worst is None or km2 > worst["flooded_area_km2"]:
            worst = {"t_h": h, "flooded_area_km2": km2, "flooded": flooded,
                     "depth": depth, "levels": finfo["levels"]}
    feats = []
    for l in worst["levels"]:
        m = worst["flooded"] & (dep_lab2d == l["dep"])
        if not m.any():
            continue
        for g, v in _rio_shapes(m.astype("uint8"), mask=m, transform=transform):
            if v == 1:
                feats.append({"type": "Feature", "geometry": g,
                              "properties": {"W": round(float(l["W_m"]), 2)}})
    return {"source": "open-meteo(GFS/ICON) 72h 逐时降雨预报", "c": round(c, 2),
            "fetched_at": _now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "series": series,
            "worst_t_h": worst["t_h"],
            "extent": {"type": "FeatureCollection", "features": feats},
            "note": "预报→累计径流→多洼地反演; 降雨预报本身有不确定性, 供趋势参考"}


# ==== 防汛智能问答: LLM function-calling(对标§四17)优先, 规则引擎兜底 ====
MAX_QUESTION_CHARS = 500    # 单个问题的字数上限(规则引擎与模型上下文都无需更长)

def _fmt_pop(n):
    return ("%.1f 万人" % (n / 10000)) if n >= 10000 else ("%d 人" % n)


_LLM_SYSTEM = (
    "你是城市洪涝防汛助手, 服务于广州珠江新城洪涝可视化（vibe）平台(多洼地浴缸法淹没模型)。"
    "回答前必须调用工具获取真实数据, 禁止编造数值; 用简体中文、60-150字、直接给结论与建议。"
    "用户未指定重现期时, 情景/预警/影响/疏散类工具一律用 return_period=100(最高档)。"
    "可用能力: 重现期情景(2/5/10/50/100年)、在线模拟(雨量mm/径流系数/排水折减)、"
    "预警等级、易涝点、影响统计(建筑/人口/损失)、疏散路径、单点水淹过程线、实时雨情、72h预报。"
    "若用户问题与防汛无关, 礼貌拉回。"
)

_LLM_TOOLS = [
    {"type": "function", "function": {
        "name": "get_scenario", "description": "按重现期(年)获取设计暴雨与淹没统计",
        "parameters": {"type": "object", "properties": {
            "return_period": {"type": "integer", "enum": [2, 5, 10, 50, 100]}},
            "required": ["return_period"]}}},
    {"type": "function", "function": {
        "name": "run_sim", "description": "在线淹没模拟: 24h雨量mm、径流系数c、排水折减mm(工程预案)",
        "parameters": {"type": "object", "properties": {
            "rain_mm": {"type": "number"}, "c": {"type": "number"},
            "drain_mm": {"type": "number"}}, "required": ["rain_mm"]}}},
    {"type": "function", "function": {
        "name": "get_warning", "description": "按重现期获取分级预警(蓝/黄/橙/红)与建议",
        "parameters": {"type": "object", "properties": {
            "return_period": {"type": "integer"}}, "required": ["return_period"]}}},
    {"type": "function", "function": {
        "name": "get_hotspots", "description": "获取易涝点Top-N(面积/水深/坐标)",
        "parameters": {"type": "object", "properties": {"top": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "get_impact", "description": "按重现期获取受影响建筑/人口/经济损失",
        "parameters": {"type": "object", "properties": {
            "return_period": {"type": "integer"}}, "required": ["return_period"]}}},
    {"type": "function", "function": {
        "name": "get_evacuation", "description": "按重现期获取避难场所与疏散路径",
        "parameters": {"type": "object", "properties": {
            "return_period": {"type": "integer"}}, "required": ["return_period"]}}},
    {"type": "function", "function": {
        "name": "get_hydrograph", "description": "单点24h水淹过程线(何时开始淹/峰值水深)",
        "parameters": {"type": "object", "properties": {
            "lon": {"type": "number"}, "lat": {"type": "number"},
            "rain_mm": {"type": "number"}}, "required": ["lon", "lat"]}}},
    {"type": "function", "function": {
        "name": "get_realtime", "description": "获取研究区实时雨情(近24h实况)",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_forecast", "description": "获取未来72h降雨预报驱动的内涝风险时间线",
        "parameters": {"type": "object", "properties": {
            "c": {"type": "number"}}}}},
]


class _ToolArgError(ValueError):
    """工具参数缺失/非数值/越界; str(exc) 只含参数名, 回给模型供其自行纠正。"""


# 模型生成的工具参数不经过 FastAPI 的 Query 校验: 取值范围与对应端点逐项保持一致
_TOOL_RANGES = {              # 参数名: (下界, 上界, 下界是否开区间)
    "rain_mm": (0, 2000, True), "c": (_C_LO, C_HI, False), "drain_mm": (0, 60, False),
    "lon": (113.0, 114.0, False), "lat": (22.5, 23.8, False), "top": (1, 20, False),
}


def _tool_number(args, key, default=None):
    """越界/非数值一律报错而不静默钳位: 把 -500mm 钳成合法值, 模型会基于它没请求过的情景作答。"""
    lo, hi, lo_open = _TOOL_RANGES[key]
    value = args.get(key)
    if value is None:
        value = default
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or not (lo < value if lo_open else lo <= value) or value > hi:
        raise _ToolArgError(key)
    return value


def _tool_period(args):
    try:
        period = int(args.get("return_period", 100))
    except (TypeError, ValueError):
        raise _ToolArgError("return_period") from None
    if period not in RETURNS:
        raise _ToolArgError("return_period")
    return period


def _llm_tool_exec(name, args):
    """工具执行器: 全部走本地函数, 不出网(雨情/预报除外), 结果裁剪防超长。"""
    if not isinstance(args, dict):
        return {"error": "工具参数必须是 JSON 对象"}
    try:
        if name == "get_scenario":
            T = _tool_period(args)
            p = os.path.join(ROOT, "flood_out", "scenarios.json")
            if not os.path.exists(p):
                return {"error": "无情景数据"}
            with open(p, encoding="utf-8") as f:
                ss = json.load(f)
            return next((s for s in ss if s.get("return_period_y") == T), {"error": "无该档位"})
        if name == "run_sim":
            d = _online_sim_core(_tool_number(args, "rain_mm"), _tool_number(args, "c", RUNOFF_COEF),
                                 top=3, drain_mm=_tool_number(args, "drain_mm", 0))
            im = d["impact"]
            return {k: d[k] for k in ("rain_mm", "c", "drain_mm", "water_level_m",
                                      "flooded_area_km2", "max_depth_m", "mean_depth_m", "n_pools")} | {
                "affected_buildings": im["affected_buildings"], "buildings_total": im["buildings_total"],
                "affected_population": im["affected_population"],
                "estimated_loss_wan": im["estimated_loss_wan"],
                "top_hotspots": [{"lon": h["lon"], "lat": h["lat"],
                                  "area_km2": h["area_km2"], "max_depth_m": h["max_depth_m"]}
                                 for h in d["hotspots"][:3]]}
        if name == "get_warning":
            T = _tool_period(args)
            d = flood_terrain._load_depth_tif(T)
            if d is None:
                return {"error": "无该档水深栅格"}
            w = _compute_warning(flood_terrain._get_dtm()[0], d, "%d年一遇" % T)
            return {k: w[k] for k in ("city_level", "advice", "flooded_area_km2", "thresholds")} | {
                "high_zones": [z0 for z0 in w["zones"] if z0["level"] != "无"]}
        if name == "get_hotspots":
            d = flood_terrain._load_depth_tif(100)
            z0, tr0 = flood_terrain._get_dtm()
            hs = hotspot_stats((d > DEPTH_THRESH) & (z0 > 0), d, tr0, int(_tool_number(args, "top", 3))) if d is not None else []
            return {"hotspots": hs}
        if name == "get_impact":
            T = _tool_period(args)
            d = flood_terrain._load_depth_tif(T)
            if d is None:
                return {"error": "无该档水深栅格"}
            return impact_stats(d, flood_terrain._get_dtm()[1])
        if name == "get_evacuation":
            ev = _evacuation_core(_tool_period(args))
            if not ev:
                return {"error": "无数据"}
            return {"shelters": ev["shelters"],
                    "routes": [{"to": r["to"]["name"], "distance_m": r["distance_m"]}
                               for r in ev["routes"]],
                    "stranded": ev["stranded"]}
        if name == "get_hydrograph":
            # _hydrograph_core(lon, lat, rain_mm, c) 需要径流系数; 漏传会让本工具恒定失败
            return _hydrograph_core(_tool_number(args, "lon"), _tool_number(args, "lat"),
                                    _tool_number(args, "rain_mm", 200), _tool_number(args, "c", RUNOFF_COEF))
        if name == "get_realtime":
            d = realtime_rain()
            return {k: d[k] for k in ("city_hour_rain_mm", "city_rain24h_mm",
                                      "intensity_level", "advice", "note")}
        if name == "get_forecast":
            om = fetch_openmeteo(past_days=0, forecast_days=3)
            if om is None:
                return {"error": "预报源不可用"}
            idx = _om_now_index(om)
            fut = om["precip"][idx + 1:]
            return {"next_24h_mm": round(sum(fut[:24]), 1),
                    "next_72h_mm": round(sum(fut[:72]), 1),
                    "note": "Open-Meteo 72h 逐时预报; 详见 /api/forecast_flood"}
    except _ToolArgError as e:
        return {"error": "工具参数 %s 无效, 请核对取值范围后重试" % e}
    except Exception:
        # 异常原文只进日志: 工具结果会进入发往外部模型的上下文, 也可能被原样写进回答
        _log.exception("LLM 工具 %s 执行失败", name)
        return {"error": "工具执行失败"}
    return {"error": "未知工具 %s" % name}


def _assistant_llm(q):
    """LLM 问答编排(最多 3 回合工具调用); 未配置/失败返回 None(回退规则引擎)。"""
    if not LLM_CFG["api_key"]:
        return None
    messages = [{"role": "system", "content": _LLM_SYSTEM},
                {"role": "user", "content": q}]
    for _ in range(3):
        resp = llm_chat(LLM_CFG["base_url"], LLM_CFG["api_key"], LLM_CFG["model"],
                        messages, tools=_LLM_TOOLS)
        if resp is None:
            return None
        msg = resp["choices"][0].get("message") or {}
        calls = msg.get("tool_calls") or []
        if not calls:
            return {"answer": (msg.get("content") or "").strip() or None,
                    "engine": "llm(%s)" % LLM_CFG["model"]}
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         "tool_calls": calls})
        for c in calls:
            fn = (c.get("function") or {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            out = _llm_tool_exec(fn.get("name") or "", args)
            messages.append({"role": "tool", "tool_call_id": c.get("id") or "",
                             "content": json.dumps(out, ensure_ascii=False)[:6000]})
    return None


@app.post("/api/assistant", tags=["智能问答"])
def assistant(request: Request, payload: dict = Body(...)):
    """防汛问答: LLM function-calling 优先(对标§四17, .env 配 LLM_API_KEY 启用,
    工具直连本地 26 端点核心逻辑, 失败自动回退), 规则解析兜底(重现期/雨量模拟/易涝点/
    影响/损失/预警/疏散/原理), 全离线可用。"""
    q = str(payload.get("question", "")).strip()
    if not q:
        return JSONResponse({"error": "问题不能为空"}, status_code=400)
    if len(q) > MAX_QUESTION_CHARS:
        # 规则引擎只需一句话; 超长文本只会原样进入发往外部模型的上下文(费用与隐私)
        return JSONResponse({"error": "问题过长, 请限制在 %d 字以内" % MAX_QUESTION_CHARS}, status_code=400)
    if _rate_ok("chat:" + _client_ip(request), limit=12, window=60.0):
        llm = _assistant_llm(q)
        if llm and llm.get("answer"):
            llm.setdefault("data", {})
            return llm
    import re as _re

    def has(*words):
        return any(w in q for w in words)

    def scen(T):
        p = os.path.join(ROOT, "flood_out", "scenarios.json")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            ss = json.load(f)
        return next((s for s in ss if s["return_period_y"] == T), None)

    # 重现期问题
    m = _re.search(r"(\d{1,3})\s*年", q)
    T = int(m.group(1)) if m and (has("一遇", "重现期", "年一遇") or
                                  (has("淹", "雨") and int(m.group(1)) in (2, 5, 10, 50, 100))) else None
    if T and has("避难", "疏散", "逃生"):
        ev = _evacuation_core(T)
        rts = (ev or {}).get("routes", [])[:3]
        if rts:
            ans = "%d年一遇情景下的疏散建议: " % T + \
                  "; ".join("从最大易涝点(%.2fkm²)沿规划路径向「%s」疏散(约%d米)"
                            % (r["from"]["area_km2"], r["to"]["name"], r["distance_m"]) for r in rts) + \
                  "。已在三维场景中绘制路径。"
        else:
            ans = "%d年一遇情景的疏散路径生成失败或当前无主要易涝点。" % T
        return {"answer": ans, "data": ev or {}, "action": {"type": "evacuation", "return_period": T}}

    # 自定义雨量
    m = _re.search(r"(\d+(?:\.\d+)?)\s*(?:mm|毫米)", q)
    if m and has("雨", "淹", "mm", "毫米", "暴雨"):
        rain = float(m.group(1))
        if not (10 <= rain <= 2000):
            return {"answer": "请提供 10–2000 mm 范围的 24h 雨量, 例如: 降雨 300 毫米会怎么样?"}
        d = _online_sim_core(rain, 0.5)
        z0, _ = flood_terrain._get_dtm()
        lv = _compute_warning(z0, _bathtub(rain / 1000 * 0.5)[1], "%gmm模拟" % rain)
        ans = ("模拟 %.0f mm/24h(径流系数C=0.5): 反演水位 %.2f m, 淹没 %.2f km², "
               "最大水深 %.2f m; 受影响建筑 %s 栋, 约 %s, 估算直接损失约 %.0f 万元。城市预警等级: %s。"
               % (rain, d["water_level_m"], d["flooded_area_km2"], d["max_depth_m"],
                  d["impact"]["affected_buildings"], _fmt_pop(d["impact"]["affected_population"]),
                  d["impact"]["estimated_loss_wan"], lv["city_level"]))
        return {"answer": ans, "data": d,
                "action": {"type": "online_sim", "rain_mm": rain, "c": 0.5}}

    if T:
        s = scen(T)
        if not s:
            return {"answer": "目前有 2/5/10/50/100 年一遇 5 档情景, 可以问我其中一档。"}
        dt = flood_terrain._load_depth_tif(T)
        z0, tr0 = flood_terrain._get_dtm()
        im = impact_stats(dt, tr0) if dt is not None else {}
        land_km2 = float((z0 > 0).sum()) * cell_area_m2(tr0) / 1e6   # 陆域面积(河道不计)
        pct = 100.0 * s["flooded_area_km2"] / land_km2 if land_km2 else 0.0
        ans = ("%d年一遇(24h设计雨量 %s mm): 反演水位 %.2f m, 淹没 %.2f km²(占陆域约 %.0f%%), "
               "平均/最大水深 %.2f/%.2f m; 受影响建筑 %s/%s 栋、约 %s, 估算直接经济损失约 %.0f 万元。"
               % (T, s["rain_mm"], s["water_level_m"], s["flooded_area_km2"], pct,
                  s["mean_depth_m"], s["max_depth_m"],
                  im.get("affected_buildings", "--"), im.get("buildings_total", "--"),
                  _fmt_pop(im.get("affected_population", 0)), im.get("estimated_loss_wan", 0)))
        return {"answer": ans, "data": s, "action": {"type": "scenario", "return_period": T}}

    if has("易涝", "哪里", "积水点", "内涝点"):
        d100 = flood_terrain._load_depth_tif(100)
        z0, tr0 = flood_terrain._get_dtm()
        hs = hotspot_stats((d100 > DEPTH_THRESH) & (z0 > 0), d100, tr0, 3) if d100 is not None else []
        if not hs:
            return {"answer": "当前数据不足以解析易涝点。"}
        ans = "100年一遇情景下最易涝的 3 处: " + \
              "; ".join("%d) 面积 %.2f km²、最深 %.2f m(%.5f, %.5f)" %
                        (i + 1, h["area_km2"], h["max_depth_m"], h["lon"], h["lat"])
                        for i, h in enumerate(hs)) + "。已定位最严重一处。"
        return {"answer": ans, "data": {"hotspots": hs},
                "action": {"type": "hotspot", "bbox": hs[0]["bbox"], "lon": hs[0]["lon"], "lat": hs[0]["lat"]}}

    if has("影响", "多少栋", "建筑", "人口", "多少人"):
        dt100 = flood_terrain._load_depth_tif(100)
        if dt100 is None:
            return {"answer": "100年一遇水深栅格缺失, 暂无法统计影响。", "data": {}}
        im = impact_stats(dt100, flood_terrain._get_dtm()[1])
        ans = ("100年一遇情景: 受影响建筑 %s/%s 栋, 受影响人口约 %s(%s口径), 淹没陆域 %.2f km²; "
               "分类型损失(万元): %s。"
               % (im["affected_buildings"], im["buildings_total"], _fmt_pop(im["affected_population"]),
                  "格网" if im["pop_source"] == "worldpop" else "密度估算", im["flooded_land_km2"],
                  im["loss_by_type_wan"]))
        return {"answer": ans, "data": im}

    if has("损失", "经济损失", "多少钱", "赔偿"):
        dt100 = flood_terrain._load_depth_tif(100)
        if dt100 is None:
            return {"answer": "100年一遇水深栅格缺失, 暂无法估算损失。", "data": {}}
        im = impact_stats(dt100, flood_terrain._get_dtm()[1])
        ans = ("100年一遇情景建筑直接经济损失约 %.0f 万元(受影响 %s 栋)。分类型: %s。"
               "口径: 底面积×层数×重置单价×水深-损失率曲线(示例参数), 未计交通/管网等间接损失。"
               % (im["estimated_loss_wan"], im["affected_buildings"], im["loss_by_type_wan"]))
        return {"answer": ans, "data": im}

    if has("预警", "警戒", "警报"):
        d100 = flood_terrain._load_depth_tif(100)
        w = _compute_warning(flood_terrain._get_dtm()[0], d100, "100年一遇") if d100 is not None else {}
        zs = sorted([z for z in w.get("zones", []) if z["level"] != "无"],
                    key=lambda x: -_WARN_RANK[x["level"]])[:3]
        ans = "当前查看的 100年一遇情景城市级预警: %s。%s" % (w.get("city_level", "--"), w.get("advice", "")) + \
              ("高等级分区: " + "; ".join("区%d(%s, 占比%.0f%%)" % (z["zone"], z["level"], z["ratio_pct"])
                                      for z in zs) if zs else "各区均低于蓝色阈值。")
        return {"answer": ans, "data": w, "action": {"type": "warning"}}

    if has("避难", "疏散", "逃生", "撤离"):
        ev = _evacuation_core(100)
        rts = (ev or {}).get("routes", [])
        ans = ("已筛选 %d 处避难场所(公共设施/未受淹高层), 并为 %d 处主要易涝点规划了疏散路径(水深≥0.8m 阻断, "
               "0.5–0.8m 高代价, 0.15–0.5m 涉水): "
               % (len((ev or {}).get("shelters", [])), len(rts))) + \
              "; ".join("→%s(%d米)" % (r["to"]["name"], r["distance_m"]) for r in rts[:3]) + \
              "。路径已在三维场景绘制。"
        return {"answer": ans, "data": ev or {}, "action": {"type": "evacuation", "return_period": 100}}

    if has("四预", "预报", "预演", "预案", "数字孪生"):
        return {"answer": "本平台按水利数字孪生「四预」体系组织功能: "
                          "①预报—P-III 设计暴雨与 Gumbel 重现期拟合, 2/5/10/50/100 年情景与自定义雨量即输即得; "
                          "②预警—按全市淹没面积与分区占比自动发布蓝/黄/橙/红四级预警(顶部预警条); "
                          "③预演—在线模拟实时推演自定义雨量/径流系数(海绵城市 C 值), 双屏对比支撑方案比选; "
                          "④预案—A* 避水疏散路径、避难场所与孤岛待援识别, 关键设施影响清单辅助处置。",
                "data": {}}

    if has("浴缸", "原理", "怎么算", "模型", "方法", "unet", "UNet"):
        return {"answer": "核心方法: ①情景模拟—P-III 设计雨量×径流系数→径流深, 浴缸法体积注水反演水位W, 水深=W−地形(仅陆域); "
                          "②真实事件—卫星影像经 UNet(GF-FloodNet 架构)提取水体掩膜, 由边界水位反演真实水面高程; "
                          "③在线模拟—输入任意24h雨量与径流系数C实时反演。全部结果在三维场景中联动展示。",
                "data": {}}

    if has("你好", "您好", "帮助", "你能", "是什么系统"):
        return {"answer": "我是防汛智能助手, 可以回答: 各重现期(2/5/10/50/100年)淹没情况、自定义雨量模拟"
                          "(如\"降雨300毫米会怎么样\")、易涝点位置、影响建筑与人口、经济损失、预警等级、疏散路径等。"
                          "试试点击下方快捷问题。", "data": {}}

    return {"answer": "我还没理解这个问题。你可以问: \"100年一遇淹多大?\"、\"降雨300毫米会怎么样?\"、"
                      "\"哪里最容易涝?\"、\"影响多少建筑?\"、\"现在什么预警?\"、\"怎么疏散?\"",
            "data": {}}


# ==== 公众报汛(移动端 H5: 上报积水点, 管理员核实) ====
@app.post("/api/report", tags=["公众报汛"])
def report_create(request: Request, payload: dict = Body(...)):
    try:
        ip = _client_ip(request)
        if not _rate_ok(ip):
            return JSONResponse({"error": "提交过于频繁, 请稍后再试"}, status_code=429)
        # 类型错乱直接 400(不回显内部异常); 文本剥标签防存储型 XSS
        cat = payload.get("category", "积水")
        if not isinstance(cat, str) or cat not in ("积水", "倒灌", "道路封闭", "其他"):
            cat = "其他"
        try:
            lon = float(payload["lon"]) if payload.get("lon") is not None else None
            lat = float(payload["lat"]) if payload.get("lat") is not None else None
        except (TypeError, ValueError):
            return JSONResponse({"error": "经纬度格式不正确"}, status_code=400)
        if ((lon is None) != (lat is None) or
                (lon is not None and (not math.isfinite(lon) or not math.isfinite(lat)
                                      or not -180 <= lon <= 180 or not -90 <= lat <= 90))):
            return JSONResponse({"error": "经纬度必须为有效的有限地理坐标"}, status_code=400)
        if any(not isinstance(payload.get(key, ""), str) for key in ("location_text", "depth_est", "desc")):
            return JSONResponse({"error": "文本字段必须为字符串"}, status_code=400)
        item = {"lon": lon, "lat": lat,
                "location_text": _clean_text(payload.get("location_text", ""), 120),
                "category": cat,
                "depth_est": _clean_text(payload.get("depth_est", ""), 20),
                "desc": _clean_text(payload.get("desc", ""), 300),
                "status": "待核实",
                "created_at": _now_cn().strftime("%Y-%m-%d %H:%M:%S")}
        img = payload.get("image") or ""
        image_bytes = None
        if img:
            if not isinstance(img, str) or not img.startswith("data:image/") or "," not in img or len(img) >= 3_500_000:
                return JSONResponse({"error": "照片格式不正确或文件过大"}, status_code=400)
            try:
                raw = base64.b64decode(img.split(",", 1)[1], validate=True)
                with Image.open(io.BytesIO(raw)) as photo:
                    if photo.width * photo.height > 20_000_000 or max(photo.size) > 6000:
                        return JSONResponse({"error": "照片像素超过上限"}, status_code=400)
                    with photo.convert("RGB") as rgb:
                        output = io.BytesIO()
                        rgb.save(output, format="JPEG")
                        image_bytes = output.getvalue()
            except (ValueError, OSError, Image.DecompressionBombError):
                return JSONResponse({"error": "照片无效或尺寸过大"}, status_code=400)
        # 解码在锁外，读改写在锁内。容量满时拒绝新记录，不静默丢弃旧报汛。
        with _report_lock:
            lst = _load_reports()
            if len(lst) >= 1000:
                return JSONResponse({"error": "报汛容量已满，请维护者归档后重试"}, status_code=409)
            rid = "r" + uuid.uuid4().hex[:12]
            item["id"] = rid
            if image_bytes is not None:
                os.makedirs(_REPORT_DIR, exist_ok=True)
                fn = "img_%s.jpg" % rid
                with open(os.path.join(_REPORT_DIR, fn), "wb") as photo_file:
                    photo_file.write(image_bytes)
                item["image"] = fn
            lst.insert(0, item)
            _save_reports(lst)
        return {"ok": True, "id": rid, "item": item}
    except RuntimeError as e:
        # 报讯 store 受损(降级写回保护拒绝覆盖) → 503, 现场可立刻识别是存储问题
        _log.error("报讯存储受损(ip=%s): %s", _client_ip(request), e)
        return JSONResponse({"error": str(e)}, status_code=503)
    except OSError as e:
        # 磁盘满/Windows 文件占用(PermissionError)等系统级写盘故障: 不是用户输入的错,
        # 伪装成 400 会让用户误判"字段格式问题"且无法重试(2026-10 审计 REL-01)
        _log.error("报讯写盘失败(系统级, ip=%s): %s", _client_ip(request), e)
        return JSONResponse({"error": "服务暂时无法保存报讯, 请稍后重试"}, status_code=503)
    except Exception:
        # 未预期缺陷交给统一异常处理；不记录位置、描述或照片等自由文本。
        raise


@app.get("/api/report", tags=["公众报汛"])
def report_list(request: Request, limit: int = Query(50, ge=1, le=200), status: str = Query(None)):
    """公众仅查看审核后的摘要；管理员通过请求头查看完整待核实记录。"""
    admin = _require_admin(_token_from(request, None))
    lst = _load_reports()
    if not admin:
        lst = [x for x in lst if x.get("status") in ("已核实", "已处理")]
    if status:
        lst = [x for x in lst if x.get("status") == status]
    total = len(lst)
    rows = []
    for item in lst[:limit]:
        if admin:
            row = dict(item)
            if row.get("image"):
                row["image_url"] = "/reports/" + row["image"]
        else:
            row = {key: item.get(key) for key in ("id", "category", "status", "depth_est", "created_at")}
            for key in ("lon", "lat"):
                value = item.get(key)
                row[key] = round(value, 3) if isinstance(value, (int, float)) and math.isfinite(value) else None
        rows.append(row)
    return {"reports": rows, "total": total}


@app.get("/reports/{filename}", include_in_schema=False)
def report_photo(filename: str, request: Request):
    if not _require_admin(_token_from(request, None)):
        raise HTTPException(401, "照片仅管理员可查看")
    if not re.fullmatch(r"img_[A-Za-z0-9_-]+\.(jpg|png|jpeg)", filename):
        raise HTTPException(404, "照片不存在")
    from pathlib import Path
    base = Path(_REPORT_DIR).resolve()
    path = (base / filename).resolve()
    if path.parent != base or not path.is_file():
        raise HTTPException(404, "照片不存在")
    return FileResponse(path)


@app.post("/api/report/{rid}/status", tags=["公众报汛"])
def report_status(rid: str, payload: dict = Body(...), request: Request = None,
                  token: str = Query(None)):
    if not _require_admin(_token_from(request, token)):
        return JSONResponse({"error": "需要管理员登录"}, status_code=401)
    st = str(payload.get("status", ""))
    if st not in ("待核实", "已核实", "已处理", "误报"):
        return JSONResponse({"error": "非法状态"}, status_code=400)
    # 读改写全程持锁(2026-10 审计 BE-01: 与 report_create 并发时旧快照整表覆盖会丢公众报汛)
    with _report_lock:
        lst = _load_reports()
        for it in lst:
            if it["id"] == rid:
                it["status"] = st
                _save_reports(lst)
                return {"ok": True, "item": it}
    return JSONResponse({"error": "未找到该上报"}, status_code=404)


# ==== 订阅式预警(参考 Google Flood Hub Email Subscriptions; 演示为本地登记+模拟触达) ====
_EMAIL_RE = re.compile(r"[^@\s]{1,64}@[^@\s.]+(\.[^@\s.]+)+")


@app.post("/api/subscribe", tags=["订阅预警"])
def subscribe(request: Request, payload: dict = Body(...)):
    """登记预警订阅: 邮箱 + 关注分区(区1-区9 或 '全部')。演示环境仅本地登记, 不发送真实邮件。
    灌库防护(2026-10 审计 SEC-04): 3 次/分钟频控 + 总量上限 409 + 白名单式邮箱校验 +
    入库前 _clean_text 剥标签(订阅表仅 admin 侧读取, XSS 属潜伏风险, 入口即消毒)。"""
    if not _rate_ok("sub:" + _client_ip(request), limit=3, window=60.0):
        return JSONResponse({"error": "订阅过于频繁, 请稍后再试"}, status_code=429)
    email = _clean_text(str(payload.get("email", "")).strip(), 120)
    zone = _clean_text(str(payload.get("zone", "全部")).strip(), 20) or "全部"
    if not _EMAIL_RE.fullmatch(email):
        return JSONResponse({"error": "邮箱格式不正确"}, status_code=400)
    from backend.floodviz.storage.subscription import normalize_zone, prepare_registration, public_base_url
    from backend.floodviz.storage import store as store
    import hashlib
    try:
        zone = normalize_zone(zone)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    address_key = hashlib.sha256(email.casefold().encode()).hexdigest()
    if not _rate_ok("sub_email:" + address_key, limit=2, window=600):
        return {"ok": True, "note": "如地址可接收确认邮件，请查收；确认后订阅才生效"}
    base = None
    if SMTP_CFG.get("host") and not store.demo_enabled():
        try:
            base = public_base_url(os.environ.get("PUBLIC_BASE_URL", ""))
        except ValueError as exc:
            raise HTTPException(503, str(exc)) from exc
    try:
        confirm, unsubscribe = prepare_registration(email, zone)
    except OverflowError as exc:
        raise HTTPException(409, str(exc)) from exc
    if base:
        body = ("请确认您的洪涝预警订阅（24小时内有效）。若非本人操作，请忽略。\n"
                + base + "/subscription.html#confirm=" + confirm
                + "\n确认后可通过此链接退订：\n" + base + "/subscription.html#unsubscribe=" + unsubscribe)
        notify_async("", SMTP_CFG, "确认洪涝预警订阅", "", body, [email])
    return {"ok": True, "note": "已登记为待确认；如地址可接收确认邮件，请查收。未配置邮件或演示模式不会真实发送"}


@app.post("/api/subscribe/confirm", tags=["订阅预警"])
def subscribe_confirm(request: Request, payload: dict = Body(...)):
    from backend.floodviz.storage.subscription import consume_token
    if not _rate_ok("confirm:" + _client_ip(request), limit=20):
        raise HTTPException(429, "请求过于频繁")
    if not consume_token(payload.get("token")):
        raise HTTPException(400, "确认链接无效或已过期")
    return {"ok": True, "note": "订阅已确认"}


@app.post("/api/subscribe/unsubscribe", tags=["订阅预警"])
def unsubscribe(request: Request, payload: dict = Body(...)):
    from backend.floodviz.storage.subscription import consume_token
    if not _rate_ok("unsubscribe:" + _client_ip(request), limit=20):
        raise HTTPException(429, "请求过于频繁")
    if not consume_token(payload.get("token"), unsubscribe=True):
        raise HTTPException(400, "退订链接无效")
    return {"ok": True, "note": "已退订"}


@app.post("/api/warning/publish", tags=["预警发布"])
def warning_publish(request: Request, payload: dict = Body(...)):
    from backend.floodviz.storage.subscription import confirmed_recipients
    user = _require_admin(_token_from(request, None))
    if not user:
        raise HTTPException(401, "需要管理员登录")
    if not _rate_ok("publish:" + _client_ip(request), limit=5):
        raise HTTPException(429, "发布过于频繁")
    period = payload.get("return_period", 100)
    if type(period) is not int or period not in RETURNS:
        raise HTTPException(400, "不支持的重现期")
    data = warning(return_period=period)
    if isinstance(data, Response):
        return data
    if _WARN_RANK.get(data.get("city_level"), 0) < 2:
        return {"queued": False, "sent": False, "reason": "未达到通知阈值"}
    if not WECOM_WEBHOOK_URL and not SMTP_CFG.get("host"):
        return {"queued": False, "sent": False, "reason": "未配置通知渠道"}
    recipients = confirmed_recipients(data, _load_subscribers())
    zones = ",".join(str(z["zone"]) for z in data.get("zones", []) if z.get("level") != "无")
    if not notify_due(_NOTIFY_STATE, "T%s:%s:%s" % (period, data["city_level"], zones)):
        return {"queued": False, "sent": False, "reason": "相同预警仍在冷却期或状态存储不可用"}
    subject = "[C2132预警] %s %s" % (data["scenario"], data["city_level"])
    body = "%s\n淹没面积 %.2f km²\n建议：%s\n关注分区：%s" % (subject, data["flooded_area_km2"], data["advice"], zones)
    result = notify_async(WECOM_WEBHOOK_URL, SMTP_CFG, subject, body, body, recipients)
    _log.info("管理员发布预警 period=%s queued=%s targets=%s", period, result.get("queued"), len(recipients))
    return {"queued": bool(result.get("queued")), "sent": False,
            "reason": result.get("reason", ""), "note": "入队不代表送达，实际渠道结果记录于服务日志"}


@app.get("/api/subscribe", tags=["订阅预警"])
def subscribe_list(request: Request, token: str = Query(None)):
    if not _require_admin(_token_from(request, token)):
        return JSONResponse({"error": "需要管理员登录"}, status_code=401)
    subs = _load_subscribers()     # 只读一次: 两次读取之间列表可能变化, total 会与返回的列表对不上
    return {"subscribers": subs, "total": len(subs)}


@app.get("/api/ensemble", tags=["情景与栅格"])
def ensemble(request: Request, return_period: int = Query(100, ge=2, le=100),
             n: int = Query(24, ge=6, le=96)):
    """集合不确定性(对标§四5, GloFAS 概率制图思路): 设计暴雨±20% × C±0.07 的确定性
    蒙特卡洛成员 → 逐格淹没概率/水位分位数/淹没面积区间(把单一 ±20% 敏感性带升级为
    概率场); 概率栅格可视化见 /api/ensemble_png。"""
    if not _rate_ok("ensemble:" + _client_ip(request), limit=6):
        raise HTTPException(429, "请求过于频繁")
    d = flood_terrain._load_depth_tif(return_period)
    if d is None:
        return JSONResponse({"error": "无 %d 年水深栅格" % return_period}, status_code=404)
    e = _ensemble_core(return_period, n)
    return {"return_period": return_period, "members": e["n"], "rain_mm": e["rain_mm"],
            "W_p10": e["W_p10"], "W_p50": e["W_p50"], "W_p90": e["W_p90"],
            "flooded_area_km2_range": [e["area_min_km2"], e["area_max_km2"]],
            "note": "确定性种子蒙特卡洛(雨量±20% × C±0.07); 概率=成员淹没频率"}


@app.get("/api/ensemble_png", tags=["情景与栅格"])
def ensemble_png(return_period: int = Query(100, ge=2, le=100)):
    """集合淹没概率场 PNG(紫色 alpha 随概率, Copernicus GFM 概率图层风格);
    前端以单幅影像叠加(与 ±20% 带同款用法)。"""
    d = flood_terrain._load_depth_tif(return_period)
    if d is None:
        return JSONResponse({"error": "无 %d 年水深栅格" % return_period}, status_code=404)
    e = _ensemble_core(return_period, 24)
    pmask = e["prob"] > 0
    alpha = (np.clip(e["prob"], 0, 1) * 210).astype("uint8")
    img = np.zeros(e["prob"].shape + (4,), dtype="uint8")
    img[..., 0] = np.where(pmask, 156, 0).astype("uint8")       # 紫色 #9c27b0
    img[..., 1] = np.where(pmask, 39, 0).astype("uint8")
    img[..., 2] = np.where(pmask, 176, 0).astype("uint8")
    img[..., 3] = alpha                                                # alpha 随概率
    buf = io.BytesIO()
    Image.fromarray(img, "RGBA").save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")


# ==== OGC API – Features(对标§四8): QGIS/ArcGIS 可直接消费的标准接口 ====
def _ogc_link(href, rel, ftype="application/json", title=""):
    return {"href": href, "rel": rel, "type": ftype, "title": title}


@app.get("/api/ogc", tags=["OGC"])
def ogc_landing(request: Request):
    """OGC API – Features Part 1 入口(landing)。互操作生命线: 标准客户端可发现并遍历集合。"""
    base = "/api/ogc"
    return {"title": "C2132 珠江新城洪涝 OGC API", "description":
            "淹没范围/建筑要素 OGC API – Features 服务(对标§四8, 供 QGIS/ArcGIS 直接加载)",
            "links": [_ogc_link(base, "self"),
                      _ogc_link(base + "/conformance", "conformance"),
                      _ogc_link(base + "/collections", "data", title="要素集合")]}


@app.get("/api/ogc/conformance", tags=["OGC"])
def ogc_conformance():
    return {"conformsTo": [
        "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core",
        "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/geojson"]}


_OGC_COLLECTIONS = {
    "flood-extent": {"title": "淹没范围(多洼地)", "description": "各重现期淹没多边形, 每要素携带自身水面 W(m)",
                     "query": {"return_period": "2/5/10/50/100"}},
    "buildings": {"title": "建筑(珠江新城290栋)", "description": "建筑质心点: 名称/高度/类型/底面积"},
}


@app.get("/api/ogc/collections", tags=["OGC"])
def ogc_collections(request: Request):
    base = "/api/ogc/collections"
    return {"collections": [
        {"id": cid, **meta,
         "links": [_ogc_link(base + "/" + cid, "self", title=meta["title"]),
                   _ogc_link(base + "/" + cid + "/items", "items",
                             "application/geo+json", "要素")]
        } for cid, meta in _OGC_COLLECTIONS.items()], "links": []}


@app.get("/api/ogc/collections/{cid}", tags=["OGC"])
def ogc_collection(cid: str, request: Request):
    base = "/api/ogc/collections"
    if cid not in _OGC_COLLECTIONS:
        return JSONResponse({"error": "未知集合 %s" % cid}, status_code=404)
    return {"id": cid, **_OGC_COLLECTIONS[cid],
            "extent": {"spatial": {"bbox": [[LON_MIN, LAT_MIN, LON_MAX, LAT_MAX]],
                                   "crs": "http://www.opengis.net/def/crs/OGC/1.3/CRS84"}},
            "links": [_ogc_link(base + "/" + cid + "/items", "items",
                                "application/geo+json", "要素"),
                      _ogc_link(base + "/" + cid, "self")]}


@app.get("/api/ogc/collections/{cid}/items", tags=["OGC"])
def ogc_items(cid: str, return_period: int = Query(100, ge=2, le=100),
              limit: int = Query(200, ge=1, le=2000), offset: int = Query(0, ge=0)):
    """OGC Items(GeoJSON): flood-extent 按重现期返回淹没多边形(带 W); buildings 为质心点。
    分页语义: numberMatched/numberReturned + next link(offset)。"""
    if cid == "flood-extent":
        p = os.path.join(ROOT, "flood_out", "flood_extent_%dy.geojson" % return_period)
        if not os.path.exists(p):
            return JSONResponse({"error": "无 %d 年淹没范围" % return_period}, status_code=404)
        with open(p, encoding="utf-8") as f:
            feats = json.load(f).get("features", [])
    elif cid == "buildings":
        feats = [{"type": "Feature",
                  "geometry": {"type": "Point", "coordinates": [b["lon"], b["lat"]]},
                  "properties": {k: b[k] for k in ("name", "height_m", "area_m2", "btype")}}
                 for b in flood_terrain._get_buildings()]
    else:
        return JSONResponse({"error": "未知集合 %s" % cid}, status_code=404)
    total = len(feats)
    page = feats[offset:offset + limit]
    out = {"type": "FeatureCollection", "numberMatched": total,
           "numberReturned": len(page), "features": page}
    if offset + limit < total:
        out["links"] = [_ogc_link("/api/ogc/collections/%s/items?%s" % (
            cid, "&".join(["return_period=%d" % return_period, "limit=%d" % limit,
                           "offset=%d" % (offset + limit)])), "next", "application/geo+json")]
    return JSONResponse(out, media_type="application/geo+json")


# ==== COG(对标§四8): 水深栅格云优化 GeoTIFF, QGIS/GDAL http 直读 ====
@app.get("/api/cog/{return_period}", tags=["OGC"])
def cog(return_period: int):
    """COG 水深栅格(tools/make_cogs.py 生成, 内建金字塔/瓦片序)。
    QGIS 添加 WMS/WCS 之外可直接以 "HTTP(S) / COG" 打开本 URL。"""
    if return_period not in RETURNS:
        return JSONResponse({"error": "重现期须为 %s" % RETURNS}, status_code=404)
    p = os.path.join(ROOT, "flood_out", "cog", "flood_depth_%dy_cog.tif" % return_period)
    if not os.path.exists(p):
        return JSONResponse({"error": "COG 尚未生成, 请先运行 tools/make_cogs.py"}, status_code=404)
    return FileResponse(p, media_type="image/tiff",
                        filename="flood_depth_%dy_cog.tif" % return_period)


# ==== 标准化设计暴雨(对标§四4): 广州官方暴雨强度公式 + 交替块法设计雨型 ====
@app.get("/api/design_storm", tags=["情景与栅格"])
def design_storm(return_period: int = Query(50, ge=2, le=100),
                 duration_min: int = Query(120, ge=30, le=180),
                 step_min: int = Query(5, ge=5, le=15),
                 peak_pos: float = Query(0.4, ge=0.2, le=0.8)):
    """短历时设计暴雨(排水标准做法, 对标§四4): 《广州市暴雨强度公式(2022-12 版,
    中心城区)》分区间参数公式给出各历时雨量 → 交替块法排列成雨型(峰值位于
    peak_pos·T, 等效 Chicago 雨型峰现系数)。
    一致性保证: 任一历时窗口内的最大雨量严格等于官方公式值(交替块法构造性质),
    测试据此校验。源: 广州市水务局 2023-03-07 公告及所附技术报告。"""
    K = duration_min // step_min
    if duration_min % step_min or 60 % step_min or K < 2:
        return JSONResponse({"error": "历时须为步长的整数倍且≥2块"}, status_code=400)
    durs = [(k + 1) * step_min for k in range(K)]
    try:
        cum = [gz_rainfall_intensity(t, return_period) * t for t in durs]   # 各历时累计雨量 mm
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    blocks = [cum[0]] + [cum[k] - cum[k - 1] for k in range(1, K)]
    # 交替块排列: 先生成槽位序列[峰位,+1,-1,+2,-2…](越界跳过), 块按降序依秩次放入;
    # 保证任一历时窗口的最大雨量=官方公式值(交替块法构造性质), 峰值块位于 peak_pos·T
    order = sorted(range(K), key=lambda k: -blocks[k])
    peak = min(K - 1, int(round(peak_pos * K)))
    seq = [peak]
    step = 1
    while len(seq) < K:
        if peak + step < K:
            seq.append(peak + step)
        if len(seq) < K and peak - step >= 0:
            seq.append(peak - step)
        step += 1
    slots = [0] * K
    for rank, k in enumerate(order):
        slots[seq[rank]] = k
    hyeto = [0.0] * K
    for slot_i, block_k in enumerate(slots):
        hyeto[slot_i] = round(blocks[block_k], 2)
    total = round(sum(hyeto), 2)
    return {"source": "广州市暴雨强度公式(2022-12版, 中心城区; 广州市水务局 2023-03 公告)",
            "return_period": return_period, "duration_min": duration_min,
            "step_min": step_min, "peak_pos": peak_pos,
            "total_mm": round(total, 1),
            "max_60min_mm": round(max((sum(hyeto[i:i + min(K, 60 // step_min)])
                                       for i in range(K - min(K, 60 // step_min) + 1)), default=0.0), 1),
            "hyetograph_mm": hyeto,
            "labels_min": [(k + 1) * step_min for k in range(K)],
            "note": "交替块法排列(等效 Chicago 雨型): 任一历时最大窗口雨量=官方公式值; "
                    "24h 情景演进仍用三角雨型(与 P-III 设计暴雨口径一致)"}


# ==== 关键设施受淹与服务缺口(对标§四16 简化版): 天地图 POI + 可选电网节点 ====
_FACILITIES_CACHE = None
_FAC_FAIL_M = 0.5          # 设施场地积水≥0.5m 判"功能受损"(示例参数)
_FAC_SERVICE_KM = {"医院": 3.0, "消防站": 5.0, "派出所": 3.0, "学校": 1.5,
                   "幼儿园": 1.5, "泵站": 2.0, "变电站": 1.5}
_FAC_BACKUP_H = {"医院": 12, "消防站": 24, "派出所": 12, "泵站": 0,
                 "变电站": 0, "学校": 0, "幼儿园": 0}   # 备用电源可用时长(示例, h)


def _load_critical_facilities():
    """读 flood_out/critical_facilities.json(tools/fetch_facilities.py 再生)。
    缺文件按"无设施数据"处理; 顶层不是对象或 features 不是数组按损坏处理 —— 两者都不抛异常。"""
    path = os.path.join(ROOT, "flood_out", "critical_facilities.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"features": [], "source": ""}
    except (OSError, ValueError, TypeError, RecursionError) as e:
        _log.warning("critical_facilities.json 读取失败: %s", e)
        return {"features": [], "source": "数据文件损坏"}
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        _log.warning("critical_facilities.json 结构非法(须为含 features 数组的对象), 按无设施处理")
        return {"features": [], "source": "数据文件损坏"}
    return data


def _critical_facilities():
    global _FACILITIES_CACHE
    if _FACILITIES_CACHE is None:
        _FACILITIES_CACHE = _load_critical_facilities()
    return _FACILITIES_CACHE


def _facility_coords_ok(record):
    """设施记录须为对象且带有限、合法的经纬度(bool 不是坐标); 名称/类别等其余字段允许缺省。"""
    lon, lat = (record.get("lon"), record.get("lat")) if isinstance(record, dict) else (None, None)
    return (type(lon) in (int, float) and type(lat) in (int, float)
            and math.isfinite(lon) and math.isfinite(lat)
            and -180 <= lon <= 180 and -90 <= lat <= 90)


def _haversine_km(lon1, lat1, lon2, lat2):
    from math import cos, radians, sin, asin, sqrt
    lon1, lat1, lon2, lat2 = map(radians, (lon1, lat1, lon2, lat2))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * asin(sqrt(h))


@app.get("/api/cascade", tags=["影响分析"])
def cascade(d=Depends(_depth_or_404), return_period: int = Query(100, ge=2, le=100),
            max_edges: int = Query(40, ge=0, le=200)):
    """关键设施受淹与服务缺口(对标§四16 的数据可得简化版):
    节点=天地图 POI(flood_out/critical_facilities.json, tools/fetch_facilities.py 再生)
    + 可选电网节点(同文件 kind="变电站"; 当前网络环境下变电站公开数据未获取, 如实标注);
    设施场地积水≥0.5m 判功能受损 → 统计其服务半径内的建筑总数/受淹数(服务缺口),
    变电站节点失效时联动列出半径内"失电风险"设施。输出节点+连线供三维上图。"""
    z, transform = flood_terrain._get_dtm()
    d_land = np.where(z > 0, d, 0.0)
    # 先剔除缺坐标/坐标非法的记录: 下面的变电站风险统计会遍历整张表并直接取 lon/lat
    facs, skipped = [], 0
    for record in _critical_facilities().get("features", []):
        if _facility_coords_ok(record):
            facs.append(record)
        else:
            skipped += 1
    if skipped:
        _log.warning("跳过 %d 条缺坐标或坐标非法的设施记录", skipped)
    nodes, edges = [], []
    grid_nodes = [x for x in facs if x.get("kind") == "变电站"]
    have_grid = bool(grid_nodes)
    for f in facs:
        kind = f.get("kind", "")
        dv = _sample_grid(d_land, transform, f["lon"], f["lat"])
        depth = round(dv, 2) if dv is not None else None
        failed = depth is not None and depth > _FAC_FAIL_M
        r_km = _FAC_SERVICE_KM.get(kind, 2.0)
        node = {"name": f.get("name") or kind, "kind": kind,
                "lon": f["lon"], "lat": f["lat"], "depth_m": depth,
                "failed": failed, "service_km": r_km,
                "backup_hours": _FAC_BACKUP_H.get(kind, 0)}
        if failed and kind != "变电站":
            in_r = [b for b in flood_terrain._get_buildings()
                    if _haversine_km(f["lon"], f["lat"], b["lon"], b["lat"]) <= r_km]
            node["buildings_in_radius"] = len(in_r)
            node["flooded_in_radius"] = sum(
                1 for b in in_r
                if (_sample_grid(d_land, transform, b["lon"], b["lat"]) or 0) > DEPTH_THRESH)
            node["service_gap"] = "服务半径内建筑受淹 %d/%d 栋, 该设施功能受损放大缺口" % (
                node["flooded_in_radius"], node["buildings_in_radius"])
            # 连线: 半径内受淹最深的 ≤8 栋(供前端画服务缺口线)
            deep = sorted(((b, _sample_grid(d_land, transform, b["lon"], b["lat"]) or 0.0)
                           for b in in_r), key=lambda x: -x[1])[:8]
            for b, bd in deep:
                if bd > DEPTH_THRESH and len(edges) < max_edges:
                    edges.append({"from": {"lon": f["lon"], "lat": f["lat"]},
                                  "to": {"lon": b["lon"], "lat": b["lat"],
                                         "name": b["name"], "depth_m": round(bd, 2)}})
        if failed and kind == "变电站":
            risk = [{"name": x.get("name"), "kind": x.get("kind"),
                     "backup_hours": _FAC_BACKUP_H.get(x.get("kind"), 0)}
                    for x in facs
                    if x is not f and x.get("kind") != "变电站"
                    and _haversine_km(f["lon"], f["lat"], x["lon"], x["lat"]) <= r_km]
            node["power_outage_risk"] = risk
        nodes.append(node)
    nodes.sort(key=lambda n: (-(n["depth_m"] or 0)))
    n_failed = sum(1 for n in nodes if n["failed"])
    note = ("关键设施 %d 处: 受损 %d(场地积水>%.2fm); 服务半径/备用时长为示例参数。" % (
        len(nodes), n_failed, _FAC_FAIL_M))
    if not have_grid:
        note += (" 电网节点(变电站)公开 POI 在当前数据源不可得(Overpass/OSM 主 API 本机网络"
                 "不可达, 天地图库无覆盖), 网络型连锁失效以'设施受淹→服务缺口'替代, "
                 "tools/fetch_facilities.py 数据补齐后自动纳入电网联动。")
    return {"return_period": return_period,
            "total": len(nodes), "failed": n_failed,
            "grid_nodes": len(grid_nodes),
            "nodes": nodes, "edges": edges,
            "note": note,
            "source": _critical_facilities().get("source", "")}


# ---------------- 前端静态托管(安全白名单) ----------------
_PAGE_DIR = os.path.join(ROOT, "frontend", "pages")
# 页面 2026-12 迁入 frontend/pages/: 对外 URL 仍是 /index.html 等(文档、邮件链接、收藏夹不变)。
# 显式白名单而非通配: 只可能读到这 12 个文件, 不可能借页面路由穿越目录。
# 新增页面必须登记在这里(tests/test_local_resources.py 守着), 否则文件在磁盘上却 404。
_PAGE_NAMES = frozenset({
    "index", "welcome", "online", "dashboard", "realevent", "unet",
    "analysis", "compare", "mobile", "login", "subscription", "thematic",
})


@app.get("/{page}.html", include_in_schema=False)
def page(page: str):
    if page not in _PAGE_NAMES:
        raise HTTPException(404, "页面不存在")
    path = os.path.join(_PAGE_DIR, page + ".html")
    if not os.path.exists(path):
        raise HTTPException(404, "页面不存在")
    return FileResponse(path)


@app.get("/")
def root():
    return RedirectResponse("/welcome.html")


_ALLOWED_EXT = {".html", ".htm", ".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg",
               ".ico", ".json", ".geojson", ".wasm", ".ktx2", ".basis", ".cur",
               ".ttf", ".woff", ".woff2",
               ".xml"}   # 欢迎页离线地球: Cesium 自带 NaturalEarthII 瓦片的 tilemapresource.xml(仓库内唯一 .xml)
# 注: .tif/.tiff 不在白名单(原始 DEM/水深栅格不对外静态下载; 前端仅在 unet.html 的
# <input accept> 提交到 /api/predict, 不经静态路由)

# 凭据/隐私文件无论位于哪个目录都不允许静态下载(应只经 API 带鉴权访问)
_SECRET_BASENAMES = {"web_users.json", "subscribers.json", "reports.json", "notify_state.json"}


def _under_data_dir(path, root, data_dir):
    """相对静态根 root 的 path 是否位于用户数据目录之内。
    数据目录可以就设在静态根之下(Docker: FLOOD_DATA_DIR=/app/state), 其中的用户表、
    报汛照片、触达冷却状态都不该被匿名下载。数据目录等于静态根本身(未设置
    FLOOD_DATA_DIR)时不适用, 否则会把整站资源一并封死 —— 那种布局靠目录名与
    basename 规则防护(reports/、web_users.json 等)。"""
    data_dir = os.path.normcase(os.path.abspath(data_dir))
    if data_dir == os.path.normcase(os.path.abspath(root)):
        return False
    target = os.path.normcase(os.path.abspath(os.path.join(root, path)))
    try:
        return os.path.commonpath([target, data_dir]) == data_dir
    except ValueError:       # 跨盘符, 必然不相交
        return False


class SafeStaticFiles(StaticFiles):
    """静态服务白名单: 只允许前端资源扩展名, 拒绝点文件(.env/.git等)与
    模型/数据库/文档等敏感或大文件(.pt/.npz/.docx/.py/.bat...)被 HTTP 直接下载;
    另设 basename 黑名单拦截凭据/隐私 JSON(web_users/subscribers/reports),
    并整体屏蔽位于静态根之下的用户数据目录(FLOOD_DATA_DIR)。"""

    def lookup_path(self, path):
        # Windows 下 Starlette 会把分隔符反斜杠化(如 reports\subscribers.json),
        # 必须先统一为 "/" 再判定, 否则黑名单与点文件检查均可被绕过
        norm = path.replace("\\", "/")
        parts = [p for p in norm.split("/") if p]
        if any(p.startswith(".") for p in parts):
            return "", None
        if any(p.lower() == "reports" for p in parts):
            return "", None  # 照片只经上面的鉴权路由，禁止副本/子目录绕过
        if parts and parts[-1].lower() in _SECRET_BASENAMES:
            return "", None
        if _under_data_dir(norm, self.directory, store.DATA_DIR):
            return "", None
        ext = os.path.splitext(norm)[1].lower()
        if (not ext and norm != "LICENSE") or (ext and ext not in _ALLOWED_EXT):
            return "", None
        return super().lookup_path(path)


app.mount("/", SafeStaticFiles(directory=ROOT, html=False), name="static")

