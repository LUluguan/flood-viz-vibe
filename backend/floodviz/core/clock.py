# -*- coding: utf-8 -*-
"""app_clock.py — 全站时间口径(北京时间, 不依赖宿主机时区)。

容器与 CI 主机通常运行在 UTC: naive 的 datetime.now() / fromtimestamp() / time.strftime()
会把制图时间、登记时间写成 UTC, 与报汛 created_at(显式 +08:00)相差 8 小时。
凡是要落盘或展示给用户的本地时刻, 一律经本模块取值。零第三方依赖, 可在任何模块导入。
"""
import datetime
import os

CN_TZ = datetime.timezone(datetime.timedelta(hours=8), "Asia/Shanghai")
FORMAT_TEXT = "%Y-%m-%d %H:%M:%S"
FORMAT_MINUTE = "%Y-%m-%d %H:%M"


def now():
    """当前北京时间(带时区)。"""
    return datetime.datetime.now(CN_TZ)


def now_text():
    return now().strftime(FORMAT_TEXT)


def file_mtime_text(path, fmt=FORMAT_MINUTE):
    """文件修改时间的北京时间文本; 取不到修改时间(文件不存在等)时退回当前时刻。"""
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return now().strftime(fmt)
    return datetime.datetime.fromtimestamp(stamp, CN_TZ).strftime(fmt)
