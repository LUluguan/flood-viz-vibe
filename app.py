# -*- coding: utf-8 -*-
"""兼容入口: 服务实现已迁至 backend/floodviz/app.py; uvicorn app:app 保持不变。

本模块把自身替换为真实实现模块(same module object), 因此 `app.LLM_CFG = ...`、测试里的
monkeypatch.setattr(app, ...) 仍然作用于真实模块, 不会出现"改了门面却没改实现"的静默失效。
"""
import sys

from backend.floodviz import app as _impl

sys.modules[__name__] = _impl
