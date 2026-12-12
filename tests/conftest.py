# -*- coding: utf-8 -*-
"""所有测试的 JSON store(web_users/reports/subscribers)重定向到临时目录。
2026-10 审计: 任何人跑测试都可能污染交付数据(reports.json 曾被灌到 57 条)。
autouse + monkeypatch → 测试结束自动丢弃, 交付目录零接触。"""
import pytest


@pytest.fixture(autouse=True)
def _isolate_stores(tmp_path, monkeypatch):
    from backend.floodviz import app as app
    from backend.floodviz.storage import store as store
    d = tmp_path / "stores"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(store, "_REPORT_DIR", str(d))
    monkeypatch.setattr(store, "_REPORTS_FILE", str(d / "reports.json"))
    monkeypatch.setattr(store, "_SUBSCRIBERS_FILE", str(d / "subscribers.json"))
    monkeypatch.setattr(store, "_AUTH_FILE", str(d / "web_users.json"))
    monkeypatch.setattr(app, "_tokens", {})
    monkeypatch.setattr(app, "_REPORT_DIR", str(d))
    monkeypatch.setattr(store, "_report_rl", {})   # 频控表逐用例隔离(登录/订阅/报讯互不串扰)
    # 测试密封性: 默认禁用真实 LLM/.env key(个别用例自行打桩回开), 防套件触外网
    monkeypatch.setattr(app, "LLM_CFG", {"api_key": "", "base_url": "", "model": ""})
    monkeypatch.setenv("FLOOD_DEMO", "1")  # 演示兼容测试；安全模式用例自行关闭
    monkeypatch.delenv("FLOOD_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(app, "WECOM_WEBHOOK_URL", "")
    monkeypatch.setattr(app, "SMTP_CFG", {"host": "", "port": 465, "user": "", "password": "", "use_tls": True})
    monkeypatch.setattr(app, "_NOTIFY_STATE", str(d / "notify_state.json"))
    monkeypatch.setattr(app, "fetch_openmeteo", lambda **kwargs: None)
    monkeypatch.setattr(store, "_reports_degraded_from", None)
    for name in ("_subscribers_degraded_from", "_users_degraded_from"):
        monkeypatch.setattr(store, name, None, raising=False)
    monkeypatch.setattr(store, "_state_quarantines", [0])
    monkeypatch.setattr(store, "_rate_gc_next", 0.0, raising=False)
    monkeypatch.setattr(app, "_db_health_cache", None, raising=False)
    yield
