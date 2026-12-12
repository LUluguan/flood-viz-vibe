# -*- coding: utf-8 -*-
"""仓库根路径(唯一来源)。

backend/floodviz/<sub>/<module>.py 上溯: 模块目录 -> 子包 -> floodviz -> backend -> 仓库根。
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
