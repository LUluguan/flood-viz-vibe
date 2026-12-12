# -*- coding: utf-8 -*-
"""2026-12 全面加固回归: 每条用例对应一个已核实的缺陷, 均先红后绿。

分组: [P0] 功能失效 / [P1] 健壮性与资源 / [P4] 输入校验与信息暴露 / [P3] 一致性。
断言行为而不断言源码字符串; 外网一律经 conftest 或本文件打桩。"""
import datetime
import os
import subprocess
import sys
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
from backend.floodviz import app as app
from backend.floodviz.domain import terrain as flood_terrain  # 数据源接缝的打桩目标: 必须作用于定义所在模块
from backend.floodviz.storage import store as store

# conftest 夹具会逐用例改写 _NOTIFY_STATE, 这里取导入时的默认值。
_DEFAULT_NOTIFY_STATE = app._NOTIFY_STATE


def _deep_water_point():
    """T=100 陆域最深格中心(放一个必受淹的设施用)。"""
    z, transform = app._get_dtm()
    d_land = np.where(z > 0, app._load_depth_tif(100), 0.0)
    r, c = np.unravel_index(int(d_land.argmax()), d_land.shape)
    lon, lat = transform @ (c + 0.5, r + 0.5)
    return float(lon), float(lat), float(d_land[r, c])


# ---------------- [P0] 预警发布: 冷却状态必须落在可写的数据目录 ----------------
def test_notify_state_lives_in_data_dir():
    """Docker 内只有 FLOOD_DATA_DIR(=/app/state)可写; 冷却状态若钉在 ROOT/reports,
    notify_due 永远写不进盘 → 管理员发布预警恒返回"状态存储不可用"。"""
    assert os.path.dirname(os.path.abspath(_DEFAULT_NOTIFY_STATE)) == os.path.abspath(store.DATA_DIR)


def test_publish_cooldown_state_is_writable_under_data_dir(tmp_path, monkeypatch):
    """端到端: 状态文件与数据目录同盘可写, 且第二次发布进入冷却不再排队。"""
    from backend.floodviz.core import externals as externals
    monkeypatch.setattr(app, "_NOTIFY_STATE", str(tmp_path / "state" / "notify_state.json"))
    monkeypatch.setattr(app, "WECOM_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setattr(app, "warning", lambda **kwargs: {
        "scenario": "100年一遇", "city_level": "红色", "flooded_area_km2": 1.7,
        "advice": "转移", "zones": [{"zone": 1, "level": "红色"}]})
    monkeypatch.setattr(app, "_load_subscribers", lambda: [
        {"email": "a@example.com", "zone": "全部", "confirmed": True}])
    queued = []
    monkeypatch.setattr(app, "notify_async", lambda *a: queued.append(a) or {"queued": True, "reason": ""})
    token = "tok" + "f" * 16
    app._tokens[token] = {"username": "admin", "role": "admin", "ts": time.time()}
    client = TestClient(app.app)
    headers = {"Authorization": "Bearer " + token}
    first = client.post("/api/warning/publish", json={"return_period": 100}, headers=headers)
    assert first.status_code == 200 and first.json()["queued"] is True, first.text
    assert (tmp_path / "state" / "notify_state.json").is_file()
    second = client.post("/api/warning/publish", json={"return_period": 100}, headers=headers)
    assert second.json() == {"queued": False, "sent": False,
                             "reason": "相同预警仍在冷却期或状态存储不可用"}
    assert len(queued) == 1
    assert externals.notify_due(str(tmp_path / "state" / "notify_state.json"), "T100:红色:1") is False


# ---------------- [P4] 静态服务: 数据目录与内部状态文件不得被下载 ----------------
@pytest.mark.parametrize("rel", ["notify_state.json", "state/notify_state.json", "STATE/notify_state.json",
                                 "state/reports/img_x.jpg", "state/web_users.json", "state/../state/x.json"])
def test_static_files_never_serve_data_dir(tmp_path, monkeypatch, rel):
    """FLOOD_DATA_DIR 可位于静态根目录之下(Docker 的 /app/state); 其中任何文件都不应被匿名下载。"""
    data_dir = tmp_path / "state"
    (data_dir / "reports").mkdir(parents=True)
    (data_dir / "notify_state.json").write_text("{}", encoding="utf-8")
    (data_dir / "web_users.json").write_text("[]", encoding="utf-8")
    (data_dir / "reports" / "img_x.jpg").write_bytes(b"x")
    (data_dir / "x.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notify_state.json").write_text("{}", encoding="utf-8")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "ok.js").write_text("// ok", encoding="utf-8")
    monkeypatch.setattr(store, "DATA_DIR", str(data_dir))
    static = app.SafeStaticFiles(directory=str(tmp_path))
    assert static.lookup_path(rel) == ("", None), rel
    assert static.lookup_path("web/ok.js")[0], "正常前端资源不受影响"


def test_static_files_unaffected_when_data_dir_is_root(tmp_path, monkeypatch):
    """未设置 FLOOD_DATA_DIR 时数据目录就是仓库根: 不能因此把整站静态资源一并封死。"""
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "ok.js").write_text("// ok", encoding="utf-8")
    monkeypatch.setattr(store, "DATA_DIR", str(tmp_path))
    static = app.SafeStaticFiles(directory=str(tmp_path))
    assert static.lookup_path("web/ok.js")[0]


# ---------------- [P0] LLM 工具执行器(此前零测试覆盖) ----------------
def _fake_om():
    base = app._now_cn().replace(minute=0, second=0, microsecond=0) - datetime.timedelta(hours=23)
    return {"times": [(base + datetime.timedelta(hours=i)).strftime("%Y-%m-%dT%H:00") for i in range(96)],
            "precip": [1.0] * 96, "fetched_at": time.time()}


@pytest.mark.parametrize("name,args,keys", [
    ("get_scenario", {"return_period": 100}, ("rain_mm", "flooded_area_km2")),
    ("run_sim", {"rain_mm": 200, "c": 0.5, "drain_mm": 5}, ("flooded_area_km2", "estimated_loss_wan")),
    ("get_warning", {"return_period": 100}, ("city_level", "advice")),
    ("get_hotspots", {"top": 3}, ("hotspots",)),
    ("get_impact", {"return_period": 100}, ("affected_buildings", "buildings_total")),
    ("get_evacuation", {"return_period": 100}, ("shelters", "routes")),
    ("get_hydrograph", {"lon": 113.3206, "lat": 23.1190, "rain_mm": 300}, ("series", "peak_depth_m")),
    ("get_realtime", {}, ("city_hour_rain_mm", "intensity_level")),
])
def test_llm_tool_executes(name, args, keys):
    out = app._llm_tool_exec(name, args)
    assert "error" not in out, out
    assert all(key in out for key in keys), out


def test_llm_tool_hydrograph_passes_runoff_coefficient():
    """回归: 工具只传 3 个实参而 _hydrograph_core 需要 4 个(缺 c), 该工具曾恒定失败。"""
    low = app._llm_tool_exec("get_hydrograph", {"lon": 113.3206, "lat": 23.1190, "rain_mm": 300, "c": 0.05})
    high = app._llm_tool_exec("get_hydrograph", {"lon": 113.3206, "lat": 23.1190, "rain_mm": 300, "c": 0.95})
    assert "error" not in low and "error" not in high, (low, high)
    assert len(low["series"]) == 16
    assert high["series"][-1]["depth_m"] >= low["series"][-1]["depth_m"]
    assert high["peak_depth_m"] >= low["peak_depth_m"]


def test_llm_tool_get_forecast(monkeypatch):
    monkeypatch.setattr(app, "fetch_openmeteo", lambda **kwargs: _fake_om())
    out = app._llm_tool_exec("get_forecast", {})
    assert "error" not in out, out
    assert out["next_24h_mm"] == 24.0 and out["next_72h_mm"] == 72.0


@pytest.mark.parametrize("args,field", [
    ({"rain_mm": -5}, "rain_mm"), ({"rain_mm": 5000}, "rain_mm"), ({"rain_mm": "abc"}, "rain_mm"),
    ({"rain_mm": float("nan")}, "rain_mm"), ({"rain_mm": 200, "c": 3}, "c"),
    ({"rain_mm": 200, "drain_mm": -1}, "drain_mm"), ({"rain_mm": 200, "drain_mm": 500}, "drain_mm"),
    ({"lon": "x", "lat": 23.11}, "lon"),
])
def test_llm_tool_rejects_out_of_range_args(args, field):
    """模型生成的参数不受 Query 约束; 越界值须回明确错误而不是算出离谱结论。"""
    name = "get_hydrograph" if "lon" in args else "run_sim"
    out = app._llm_tool_exec(name, args)
    assert "error" in out and field in out["error"], out


def test_llm_tool_errors_do_not_leak_exception_text(monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("internal detail must stay in the log")
    monkeypatch.setattr(app, "_online_sim_core", broken)
    out = app._llm_tool_exec("run_sim", {"rain_mm": 200})
    assert out == {"error": "工具执行失败"}, out
    bad = app._llm_tool_exec("get_scenario", {"return_period": "abc"})
    assert "invalid literal" not in bad["error"] and "return_period" in bad["error"], bad


def test_llm_tool_unknown_name():
    assert "error" in app._llm_tool_exec("no_such_tool", {})


def test_llm_tool_exec_never_raises_on_non_dict_args():
    assert "error" in app._llm_tool_exec("run_sim", None)
    assert "error" in app._llm_tool_exec("run_sim", [1, 2])


# ---------------- [P1] 疏散分析: 质心落在网格外的建筑不得炸掉端点 ----------------
def test_evacuation_ignores_buildings_outside_grid(monkeypatch):
    z, transform = app._get_dtm()
    inv = ~transform
    d = app._load_depth_tif(100)
    real = app._get_buildings()
    baseline = app._evacuation_build(100, 4, d)
    outside = [dict(b, name="网格外设施", lon=113.2985, lat=23.1180, height_m=90.0, btype="公共") for b in real[:2]]
    outside += [dict(b, name="网格外高层", lon=113.3415, lat=23.1000, height_m=150.0, btype="商办") for b in real[2:4]]
    def inside(b):
        col, row = inv @ (b["lon"], b["lat"])
        return 0 <= row < z.shape[0] and 0 <= col < z.shape[1]
    assert not any(inside(b) for b in outside) and all(inside(b) for b in real)
    seen = []

    def _patched():
        seen.append(1)
        return real + outside
    monkeypatch.setattr(flood_terrain, "_get_buildings", _patched)
    result = app._evacuation_build(100, 4, d)        # 旧实现: IndexError -> 500
    assert seen, "打桩未生效: _evacuation_build 没有经 flood_terrain 取建筑表(接缝写法被破坏)"
    assert result == baseline, "网格外建筑不参与分析, 结果应与原数据完全一致"
    west, north, east, south = transform.c, transform.f, transform.c + transform.a * z.shape[1], transform.f + transform.e * z.shape[0]
    assert all(west <= s["lon"] <= east and south <= s["lat"] <= north for s in result["shelters"])


# ---------------- [P1] 关键设施连锁: 畸形记录不得炸掉端点 ----------------
def test_cascade_skips_malformed_facility_records(monkeypatch, caplog):
    lon, lat, depth = _deep_water_point()
    assert depth > app._FAC_FAIL_M
    malformed = ["坏记录-字符串", None, 42,
                 {"name": "缺坐标医院", "kind": "医院"},
                 {"name": "坐标非法医院", "kind": "医院", "lon": "x", "lat": 23.11},
                 {"name": "坐标越界医院", "kind": "医院", "lon": 999.0, "lat": 23.11},
                 {"name": "坐标非有限医院", "kind": "医院", "lon": float("nan"), "lat": 23.11}]
    valid = [{"name": "甲变电站", "kind": "变电站", "lon": lon, "lat": lat},
             {"name": "乙医院", "kind": "医院", "lon": lon + 0.001, "lat": lat}]
    monkeypatch.setattr(app, "_FACILITIES_CACHE", {"features": valid + malformed, "source": "test"})
    with caplog.at_level("WARNING"):
        response = TestClient(app.app).get("/api/cascade", params={"return_period": 100})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 2 and data["grid_nodes"] == 1 and data["failed"] >= 1
    station = next(n for n in data["nodes"] if n["kind"] == "变电站")
    assert [x["name"] for x in station["power_outage_risk"]] == ["乙医院"]
    assert "跳过" in caplog.text


@pytest.mark.parametrize("content", ["[]", '"text"', "42", "{not-json"])
def test_critical_facilities_tolerates_bad_file(monkeypatch, tmp_path, content):
    (tmp_path / "flood_out").mkdir()
    (tmp_path / "flood_out" / "critical_facilities.json").write_text(content, encoding="utf-8")
    monkeypatch.setattr(app, "ROOT", str(tmp_path))
    monkeypatch.setattr(app, "_FACILITIES_CACHE", None)
    loaded = app._critical_facilities()             # 旧实现: 非对象 JSON 抛 AttributeError
    assert loaded["features"] == [] and loaded["source"] == "数据文件损坏"


def test_critical_facilities_tolerates_bad_feature_list(tmp_path, monkeypatch):
    (tmp_path / "flood_out").mkdir()
    (tmp_path / "flood_out" / "critical_facilities.json").write_text('{"features": "x", "source": "s"}', encoding="utf-8")
    monkeypatch.setattr(app, "ROOT", str(tmp_path))
    monkeypatch.setattr(app, "_FACILITIES_CACHE", None)
    assert app._critical_facilities()["features"] == []


# ---------------- [P4] 问答: 问题长度必须有上限 ----------------
@pytest.mark.parametrize("question", ["雨" * 2000, "a" * 501, " \x00" * 400])
def test_assistant_rejects_oversized_question(question):
    response = TestClient(app.app).post("/api/assistant", json={"question": question})
    assert response.status_code == 400, response.text
    assert "过长" in response.json()["error"]


def test_assistant_accepts_question_at_limit():
    response = TestClient(app.app).post("/api/assistant", json={"question": "雨" * 498 + "多大"})
    assert response.status_code == 200, response.text


# ---------------- [P1] 专题图: 缓存命中不计频控 ----------------
def test_thematic_map_cache_hits_are_not_rate_limited(monkeypatch):
    """thematic.html 每次切换请求 3 张图; 旧实现命中缓存也计数, 正常点 4 个情景即 429 裂图。"""
    monkeypatch.setattr(app, "_theme_cache", {})
    client = TestClient(app.app)
    for _ in range(15):
        response = client.get("/api/thematic_map", params={"return_period": 100})
        assert response.status_code == 200, response.text


def test_thematic_map_still_limits_renders(monkeypatch):
    monkeypatch.setattr(app, "_theme_cache", {})
    client = TestClient(app.app)
    statuses = [client.get("/api/thematic_map", params={"return_period": 100, "title": "t%d" % i}).status_code
                for i in range(12)]
    assert statuses[:10] == [200] * 10 and statuses[10:] == [429, 429], statuses


def test_thematic_map_custom_title_is_not_cached(monkeypatch):
    """自定义标题含用户输入: 入缓存既占内存又会把默认产品挤出缓存。"""
    monkeypatch.setattr(app, "_theme_cache", {})
    client = TestClient(app.app)
    assert client.get("/api/thematic_map", params={"return_period": 100}).status_code == 200
    assert client.get("/api/thematic_map", params={"return_period": 100, "title": "自定义标题"}).status_code == 200
    assert all(key[2] in (None, "") for key in app._theme_cache), list(app._theme_cache)


# ---------------- [P1] 订阅: 过期的待确认登记不得永久占满容量 ----------------
def _expired_pending(i):
    return {"email": "pending%d@example.com" % i, "zone": "区1", "confirmed": False,
            "created_at": "2026-01-01 00:00:00", "confirm_hash": "x" * 64, "confirm_expires": 1.0}


def test_expired_pending_subscriptions_are_purged_at_capacity():
    """旧实现: 500 条无人确认的过期登记会把订阅入口永久锁死("订阅数已达上限")。"""
    from backend.floodviz.storage.subscription import consume_token, prepare_registration
    store._atomic_write_json(store._SUBSCRIBERS_FILE, [_expired_pending(i) for i in range(store.SUBSCRIBER_CAP)])
    confirm, _ = prepare_registration("new@example.com", "区2")
    rows = store._load_subscribers()
    assert [row["email"] for row in rows] == ["new@example.com"]
    assert consume_token(confirm) and store._load_subscribers()[0]["confirmed"] is True


def test_subscription_cap_still_holds_for_live_rows():
    from backend.floodviz.storage.subscription import prepare_registration
    live = [{"email": "c%d@example.com" % i, "zone": "区1", "confirmed": True} for i in range(store.SUBSCRIBER_CAP - 1)]
    live.append({"email": "legacy@example.com", "zone": "区1", "confirmed": False})   # 无有效期信息: 不清
    store._atomic_write_json(store._SUBSCRIBERS_FILE, live)
    with pytest.raises(OverflowError):
        prepare_registration("new@example.com", "区2")


def test_subscription_purges_only_expired_unconfirmed_rows():
    from backend.floodviz.storage.subscription import prepare_registration
    now = time.time()
    rows = [_expired_pending(0),
            dict(_expired_pending(1), confirm_expires=now + 3600),
            dict(_expired_pending(2), email="done@example.com", confirmed=True)]
    store._atomic_write_json(store._SUBSCRIBERS_FILE, rows)
    prepare_registration("again@example.com", "区3")       # 未到容量: 不触发清理
    assert len(store._load_subscribers()) == 4


# ---------------- [P3] 时间口径: 不依赖宿主机时区 ----------------
def test_clock_is_independent_of_host_timezone(tmp_path):
    """容器通常是 UTC; 制图时间/登记时间须仍为北京时间。"""
    target = tmp_path / "f.txt"
    target.write_text("x", encoding="utf-8")
    os.utime(target, (0, 0))
    env = dict(os.environ, TZ="UTC0", PYTHONPATH=ROOT, PYTHONUTF8="1")
    code = "import sys; from backend.floodviz.core import clock; print(clock.file_mtime_text(sys.argv[1]))"
    done = subprocess.run([sys.executable, "-c", code, str(target)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "1970-01-01 08:00"


def test_thematic_map_timestamp_uses_cn_timezone(tmp_path, monkeypatch):
    from backend.floodviz.core import clock as app_clock
    seen = []
    monkeypatch.setattr(app_clock, "file_mtime_text", lambda path, fmt="%Y-%m-%d %H:%M": seen.append(fmt) or "1970-01-01 08:00")
    z, transform = app._get_dtm()
    app._theme_map_png(100, None, "extent", app._load_depth_tif(100), z, transform)
    assert seen, "制图时间必须经 app_clock 取值(显式北京时间), 而不是 naive fromtimestamp"


# ---------------- [P4] 演示账号: 反向代理之后的"仅限本机"必须看真实客户端地址 ----------------
def test_demo_account_is_loopback_only_behind_trusted_proxy(monkeypatch):
    """FLOOD_TRUST_PROXY=1 时 socket 对端恒为反代(127.0.0.1): 旧实现只看对端, 外网访客也能用演示口令登录。"""
    monkeypatch.setenv("FLOOD_DEMO", "1")
    cl = TestClient(app.app)

    def login(forwarded):
        return cl.post("/api/auth/login", json={"username": "admin", "password": "admin123"},
                       headers={"X-Forwarded-For": forwarded}).status_code

    def demo_flag(forwarded):
        return cl.get("/api/auth/config", headers={"X-Forwarded-For": forwarded}).json()["demo"]
    monkeypatch.setattr(store, "_TRUST_PROXY", False)          # 默认不信任转发头: 伪造 XFF 不能让自己变成/不再是"本机"
    assert login("203.0.113.9") == 200 and demo_flag("203.0.113.9") is True
    monkeypatch.setattr(store, "_TRUST_PROXY", True)           # 可信反代之后: 按转发的真实客户端地址判断
    assert login("203.0.113.9") == 403, "外网访客经反代也不得使用演示账号"
    assert demo_flag("203.0.113.9") is False
    assert login("127.0.0.1") == 200 and demo_flag("127.0.0.1") is True
