# -*- coding: utf-8 -*-
"""2026-12-25 全量审计回归测试。
Phase 1(P1 正确性与部署修复): P1-2 compose 未透传可选集成配置 / P1-3 疏散分析孤岛识别解包 None / P2-1 健康检查产物路径过期。
Phase 2(P2 稳定性与错误语义): P2-2 预警接口与订阅存储解耦 / P2-3 真实事件注册表结构校验 / P2-4 推理端点模型故障归 503。
疏散、健康检查与注册表用例只用合成栅格与临时目录; 预警用例读取仓库自带的情景数据。pytest 下经 conftest 隔离 store。"""
import ast
import os
import re
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.floodviz.core import proj_fix as proj_fix  # noqa: F401,E402  PROJ 冲突修复(须在 import rasterio 之前)
from rasterio import Affine  # noqa: E402

from backend.floodviz import app as app  # noqa: E402
from backend.floodviz.core.config import DEPTH_THRESH  # noqa: E402
from backend.floodviz.domain import evacuation as flood_evacuation  # noqa: E402
from backend.floodviz.domain import terrain as flood_terrain  # noqa: E402


# ---------------- P1-3 疏散分析: 落在河道里的建筑 ----------------
def _river_grid():
    """101×101 合成栅格: 中间 91 行全是河道(z≤0), 上下各 5 行是可涉水的陆地(互不连通的两个孤岛)。"""
    z = np.full((101, 101), 5.0, dtype="float32")
    z[5:96, :] = -1.0
    # 陆地水深取"淹没判定阈值"与"0.8m 阻断阈值"的中点: 既形成易涝点, 又保持可通行
    d = np.full((101, 101), (DEPTH_THRESH + 0.8) / 2, dtype="float32")
    d[5:96, :] = 0.0
    return z, d, Affine(0.0004, 0, 113.30, 0, -0.0004, 23.13)


def test_evacuation_building_in_wide_river_returns_200(monkeypatch):
    """P1-3: 建筑落在河道内且离最近陆地超过 40 格时, _nearest_cell 返回 None, island_of 解包崩溃,
    /api/evacuation 返回 500。这类建筑不属于任何陆域孤岛: 接口应正常返回, 易涝点按"岛上无避难目标"待救援。"""
    z, d, transform = _river_grid()
    lon, lat = transform @ (50.5, 50.5)
    hospital = {"name": "中心医院", "lon": float(lon), "lat": float(lat),
                "height_m": 40.0, "area_m2": 800.0, "btype": "公共"}
    monkeypatch.setattr(flood_terrain, "_get_dtm", lambda: (z, transform))
    monkeypatch.setattr(flood_terrain, "_get_buildings", lambda: [hospital])
    monkeypatch.setattr(flood_terrain, "_load_depth_tif", lambda T: d if T == 100 else None)
    monkeypatch.setattr(flood_evacuation, "_evac_m", flood_evacuation._Memo())

    r = TestClient(app.app).get("/api/evacuation", params={"return_period": 100})

    assert r.status_code == 200, r.text[:200]
    res = r.json()
    assert [s["name"] for s in res["shelters"]] == ["中心医院"]     # 避难场所筛选口径不变
    assert res["routes"] == []                                      # 两个陆域孤岛上都没有可达目标
    assert res["stranded"] and all(
        s["reason"].startswith("所在陆域孤岛内无干燥高层建筑") for s in res["stranded"]), res["stranded"]


@pytest.mark.parametrize("row, col", [(-1, 0), (0, -1), (5, 0), (0, 5)])
def test_nearest_cell_outside_grid_returns_none(row, col):
    """P1-3: 越界行列必须返回 None —— 负索引在 numpy 里会回绕到对边(假命中), 正越界直接 IndexError。"""
    mask = np.zeros((5, 5), dtype=bool)
    mask[-1, 0] = mask[0, -1] = True     # 负索引回绕后会"命中"的对边格子
    assert flood_evacuation._nearest_cell(mask, row, col) is None


# ---------------- P1-2 compose 透传 ----------------
# 镜像内部自用的 PROJ 路径修正(proj_fix.py 自己写入), 不是部署者要填的配置
NOT_DEPLOY_SETTINGS = {"PROJ_LIB", "PROJ_DATA"}


def _is_environ(node):
    return ((isinstance(node, ast.Attribute) and node.attr == "environ")
            or (isinstance(node, ast.Name) and node.id == "environ"))


def _backend_env_names():
    """后端源码里实际读取的环境变量名: os.environ.get(...) / os.environ[...] / getenv / _env_port。
    按 AST 找, 注释与文档字符串里的示例不算。
    盲区(尽力而为的守卫): 别名导入、用变量当键、os.environ.copy() 这类写法识别不到。"""
    names = set()
    for path in sorted(Path(ROOT, "backend").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                func = node.func
                reads = ((isinstance(func, ast.Attribute) and func.attr in ("get", "getenv")
                          and (func.attr == "getenv" or _is_environ(func.value)))
                         or (isinstance(func, ast.Name) and func.id in ("getenv", "_env_port")))
                if reads:
                    names.add(node.args[0].value)
            elif (isinstance(node, ast.Subscript) and _is_environ(node.value)
                  and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)):
                names.add(node.slice.value)
    return names


# compose 里照抄的后端默认值(改后端默认值时必须同步改 compose, 反之亦然)
MIRRORED_DEFAULTS = ("LLM_BASE_URL", "LLM_MODEL", "SMTP_USE_TLS")


def _backend_default_values():
    """后端 os.environ.get("名字", 默认值) 形式的字面量默认值: {名字: {默认值...}}。"""
    defaults = {}
    for path in sorted(Path(ROOT, "backend").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and len(node.args) >= 2
                    and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                    and _is_environ(node.func.value)
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[1], ast.Constant)):
                defaults.setdefault(node.args[0].value, set()).add(str(node.args[1].value))
    return defaults


def _compose_environment():
    compose = yaml.safe_load((Path(ROOT) / "docker-compose.yml").read_text(encoding="utf-8"))
    env = compose["services"]["floodviz"]["environment"]
    if isinstance(env, list):            # compose 也允许写成 ["A=1", "B=2"]
        env = dict(item.split("=", 1) for item in env)
    return env


def test_compose_passes_through_every_backend_setting():
    """P1-2: 后端读取的部署配置若不在 compose 的 environment 里, 容器内部署时静默处于未配置状态
    (LLM 问答、SMTP 确认邮件、预警触达、反代后的频控口径都曾因此失效)。"""
    names = _backend_env_names() - NOT_DEPLOY_SETTINGS
    # 三种读取形态各放一个金丝雀(app.py 的 os.environ.get 与 _env_port、其它模块的读取), 防止 AST 识别整体失效后守卫空转
    assert {"LLM_API_KEY", "SMTP_PORT", "FLOOD_TRUST_PROXY"} <= names, sorted(names)
    env = _compose_environment()
    missing = names - set(env)
    assert not missing, "docker-compose.yml 未透传后端读取的配置项: %s" % sorted(missing)
    for name, value in env.items():
        # 写了插值的项必须引用自己的变量名: SMTP_PORT: "${SMTP_USER:-465}" 这种错配会让上面几条断言全部通过
        assert "${" not in value or value.startswith("${%s:" % name), (
            "compose 的 %s 引用的是别的变量: %s" % (name, value))


def test_compose_mirrored_defaults_match_backend():
    """这几项在 compose 里带了非空默认值, 是后端默认值的第二份拷贝: 两边不一致时容器内的默认行为会被悄悄改掉。"""
    backend = _backend_default_values()
    env = _compose_environment()
    for name in MIRRORED_DEFAULTS:
        default = re.fullmatch(r"\$\{%s:-([^}]*)\}" % name, env[name]).group(1)
        assert default in backend.get(name, ()), "%s: compose 默认值 %r 与后端 %s 不一致" % (
            name, default, sorted(backend.get(name, ())))


def test_env_example_documents_every_setting_compose_reads():
    """部署者照 .env.example 填配置: compose 引用到的每个变量都要在模板里有说明, 否则同样静默不生效。"""
    template = (Path(ROOT) / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]*)\s*=", template, re.M))
    referenced = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)",
                                (Path(ROOT) / "docker-compose.yml").read_text(encoding="utf-8")))
    missing = referenced - documented
    assert not missing, ".env.example 未说明 compose 用到的配置项: %s" % sorted(missing)


# ---------------- P2-1 健康检查产物路径 ----------------
def test_health_reports_config_local_js_at_its_current_path(tmp_path, monkeypatch):
    """P2-1: 页面资源已迁到 frontend/assets/, 健康检查仍查 web/config.local.js,
    artifacts.config_local_js 恒为 false, 与 RUNTIME_CHECKLIST 的"artifacts 全 true"自检相悖。"""
    monkeypatch.setattr(app, "ROOT", str(tmp_path))
    (tmp_path / "frontend" / "assets").mkdir(parents=True)
    (tmp_path / "frontend" / "assets" / "config.local.js").write_text("", encoding="utf-8")
    artifacts = TestClient(app.app).get("/api/health").json()["artifacts"]
    assert artifacts["config_local_js"] is True


def test_health_no_longer_reports_legacy_web_config_path(tmp_path, monkeypatch):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "config.local.js").write_text("", encoding="utf-8")
    monkeypatch.setattr(app, "ROOT", str(tmp_path))
    artifacts = TestClient(app.app).get("/api/health").json()["artifacts"]
    assert artifacts["config_local_js"] is False


# ---------------- P2-2 预警接口与订阅存储解耦 ----------------
def test_warning_survives_corrupt_subscriber_store():
    """P2-2: 订阅统计只是预警的附加信息, 订阅表损坏却让 /api/warning 整体 503。
    预警主体应与健康时逐字段一致, notify 说明订阅统计不可用, 且不把未知的人数冒充成 0。"""
    from backend.floodviz.storage import store as store
    client = TestClient(app.app)
    healthy = client.get("/api/warning", params={"return_period": 100}).json()
    Path(store._SUBSCRIBERS_FILE).write_text("{broken", encoding="utf-8")    # conftest 已把订阅表重定向到临时目录

    r = client.get("/api/warning", params={"return_period": 100})

    def body(w):
        return {k: v for k, v in w.items() if k not in ("notify", "published_at")}    # 发布时间每次请求都刷新

    assert r.status_code == 200, r.text[:200]
    assert body(r.json()) == body(healthy)
    notify = r.json()["notify"]
    assert notify["degraded"] is True and notify["subscribers"] is None and notify["sent"] is False


def test_warning_notify_still_counts_subscribers_when_store_is_healthy():
    """回归保护: 订阅表正常时 notify 保持原口径(订阅人数为整数, 不带降级标记)。"""
    notify = TestClient(app.app).get("/api/warning", params={"return_period": 100}).json()["notify"]
    assert isinstance(notify["subscribers"], int) and "degraded" not in notify


def test_subscribe_list_loads_subscribers_once(monkeypatch):
    """P2-2: subscribe_list 原先调用两次 _load_subscribers(): 多一次磁盘读, 两次读取之间列表还可能变化,
    返回的 total 与 subscribers 对不上。"""
    client = TestClient(app.app)
    tok = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    real, calls = app._load_subscribers, []

    def counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(app, "_load_subscribers", counting)

    r = client.get("/api/subscribe", params={"token": tok})

    assert r.status_code == 200, r.text[:200]
    assert len(calls) == 1
    assert r.json()["total"] == len(r.json()["subscribers"])


# ---------------- P2-3 真实事件注册表结构校验 ----------------
def _write_event_registry(tmp_path, monkeypatch, content):
    (tmp_path / "realevent_out").mkdir()
    (tmp_path / "realevent_out" / "events.json").write_text(content, encoding="utf-8")
    monkeypatch.setattr(app, "ROOT", str(tmp_path))


@pytest.mark.parametrize("content", [
    "{}",                                         # 缺 default 与 events
    "[]",                                         # 顶层不是对象
    '{"default": "a", "events": [{"name": "缺 id"}]}',
    '{"default": 5, "events": []}',               # default 既不是事件 id 也不是 null
    '{"default": null, "events": ["不是对象"]}',
    '{"default": "a", "events": [{"id": "a"}]}',  # 缺 name / dir
])
def test_realevent_registry_with_bad_shape_falls_back_to_empty(tmp_path, monkeypatch, content):
    """P2-3: events.json 是合法 JSON 但结构不对时, /api/realevent 直接 KeyError / TypeError 500。
    应按损坏处理, 回退为空注册表(此处的临时目录里没有旧单事件产物)。"""
    _write_event_registry(tmp_path, monkeypatch, content)

    r = TestClient(app.app).get("/api/realevent")

    assert r.status_code == 200, r.text[:200]
    assert r.json() == {"default": None, "events": []}


def test_realevent_endpoints_report_missing_data_when_registry_shape_is_bad(tmp_path, monkeypatch):
    """同一份坏注册表下, 依赖它的其它真实事件端点应回 404(数据缺失), 而不是 500。"""
    _write_event_registry(tmp_path, monkeypatch, "{}")
    client = TestClient(app.app)
    assert client.get("/api/realevent/yingde").status_code == 404
    assert client.get("/api/realevent_extent").status_code == 404


def test_realevent_registry_corruption_falls_back_to_legacy_single_event(tmp_path, monkeypatch):
    """仓库里仍留着旧单事件布局的产物 realevent_out/realevent.json: 注册表损坏时线上实际退回"仅英德"的单事件注册表
    (与解析失败走同一兜底), 而不是空表。钉住这一实际表现, 免得文档与行为对不上。"""
    _write_event_registry(tmp_path, monkeypatch, "{}")
    (tmp_path / "realevent_out" / "realevent.json").write_text("{}", encoding="utf-8")

    assert TestClient(app.app).get("/api/realevent").json() == {
        "default": "yingde", "events": [{"id": "yingde", "name": "北江特大洪水(2022-06) · 英德城区"}]}


def test_realevent_registry_keeps_valid_entries_with_extra_fields(tmp_path, monkeypatch):
    """回归保护: 结构校验不得过严 —— 带额外字段、dir 为空串的合法注册表照常加载。"""
    _write_event_registry(tmp_path, monkeypatch,
                          '{"default": "x", "events": [{"id": "x", "name": "n", "dir": "", "source": "test"}]}')
    assert TestClient(app.app).get("/api/realevent").json() == {"default": "x", "events": [{"id": "x", "name": "n"}]}


# ---------------- P2-4 推理端点错误语义 ----------------
def test_predict_reports_model_load_failure_as_503(monkeypatch):
    """P2-4: 模型文件损坏/加载失败原先落进"输入不是受支持的 5 波段 GeoTIFF"的 400 分支,
    把服务端故障说成用户输入错误。模型加载失败应 503, 提示里不提"输入"。"""
    def _broken(*_args, **_kwargs):
        raise RuntimeError("ckpt corrupt (模拟)")

    monkeypatch.setattr(app, "load_model", _broken)
    r = TestClient(app.app).post("/api/predict", files={"file": ("x.tif", b"not a tiff", "image/tiff")})

    assert r.status_code == 503, r.text[:200]
    assert "模型加载失败" in r.json()["error"] and "输入" not in r.json()["error"]    # 与"模型尚未训练完成"的那条 503 区分
