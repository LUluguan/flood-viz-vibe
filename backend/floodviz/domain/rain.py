# -*- coding: utf-8 -*-
"""Open-Meteo 小时降雨 -> 实时雨情响应的整理逻辑(不出网, 不依赖 FastAPI)。

2026-12 重构: 自 app.py 逐字迁出, 函数体未改; 只生成 import, 并把数据源接缝的调用写成模块属性形式。
"""
import datetime
import math
from backend.floodviz.core.clock import CN_TZ as _CN_TZ, now as _now_cn


# ==== 实时雨情: Open-Meteo 实况(近24h)+预报(未来72h); 失败回退演示情景 ====
_STATIONS = [("猎德大道站", 113.3230, 23.1125), ("花城大道站", 113.3295, 23.1170),
             ("珠江公园站", 113.3355, 23.1195), ("海心沙站", 113.3180, 23.1095),
             ("员村站", 113.3420, 23.1135)]


def _om_now_index(om, now=None):
    """气象源时间为上海当地时刻，不能依赖服务器（容器通常 UTC）时区。"""
    from bisect import bisect_right
    current = now if now is not None else _now_cn()
    if current.tzinfo is None:
        raise ValueError("当前时刻必须包含时区")
    now_key = current.astimezone(_CN_TZ).strftime("%Y-%m-%dT%H:00")
    if not om.get("times"):
        raise ValueError("气象时间序列为空")
    return max(0, min(len(om["times"]) - 1, bisect_right(om["times"], now_key) - 1))


def _intensity_level(last1):
    for threshold, level, advice in [(16, "暴雨", "注意城区积涝"), (8, "大雨", "出行请避开易涝路段"),
                                      (2.5, "中雨", "降雨持续, 关注预警"), (0.1, "小雨", "无积涝风险")]:
        if last1 >= threshold:
            return level, advice
    return "无雨", "天气平静"


def _realtime_rain_payload(om):
    """由 Open-Meteo 小时序列构造响应(站点值 = 格点值 + 确定性空间扰动, 见 note)。"""
    idx = _om_now_index(om)
    past = om["precip"][max(0, idx - 23):idx + 1]      # 近24h(含当前时次)
    last1 = past[-1] if past else 0.0
    stations = []
    for k, (name, lon, lat) in enumerate(_STATIONS):
        jitter = 1.0 + 0.10 * math.sin(k * 2.1 + lon * 137)   # 站点确定性扰动 ±10%
        h1 = min(60.0, max(0.0, last1 * jitter))
        acc = min(200.0, max(0.0, sum(past) * jitter))
        stations.append({"name": name, "lon": lon, "lat": lat,
                         "hour_rain_mm": round(h1, 1), "rain24h_mm": round(acc, 1)})
    trend = [{"hour": (_now_cn() - datetime.timedelta(hours=11 - i)).strftime("%H:%M"),
              "mm": round(v, 1)} for i, v in enumerate(past[-12:])]
    level, advice = _intensity_level(last1)
    return {"updated_at": _now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            "slot_minutes": 10,
            "city_hour_rain_mm": round(last1, 1),
            "city_rain24h_mm": round(sum(past), 1),
            "intensity_level": level, "advice": advice,
            "stations": stations, "trend_12h": trend,
            "forecast_note": "未来降雨见 /api/forecast_flood(Open-Meteo 预报驱动)",
            "note": "Open-Meteo 实况(研究区格点, 站点值为确定性扰动 ±10%); 免费接口无key"}
