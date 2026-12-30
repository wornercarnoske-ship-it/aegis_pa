from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo


from aegis_pa.runtime.deadline import DeadlineClient
from lunardate import LunarDate

from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.runtime.relative_dates import resolve_relative_zh_date as _resolve_relative_zh_date
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec

logger = logging.getLogger(__name__)

_WMO_CODES_ZH: dict[int, str] = {
    0: "晴朗",
    1: "大部晴朗",
    2: "多云",
    3: "阴天",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "小雨",
    55: "中毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷暴伴冰雹",
}

_WEEKDAYS_ZH = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

_CN_CITY_COORDS: dict[str, tuple[str, float, float, str]] = {
    "北京": ("北京", 39.9042, 116.4074, "Asia/Shanghai"),
    "上海": ("上海", 31.2304, 121.4737, "Asia/Shanghai"),
    "深圳": ("深圳", 22.5431, 114.0579, "Asia/Shanghai"),
    "广州": ("广州", 23.1291, 113.2644, "Asia/Shanghai"),
    "杭州": ("杭州", 30.2741, 120.1551, "Asia/Shanghai"),
    "成都": ("成都", 30.5728, 104.0668, "Asia/Shanghai"),
    "南京": ("南京", 32.0603, 118.7969, "Asia/Shanghai"),
    "武汉": ("武汉", 30.5928, 114.3055, "Asia/Shanghai"),
    "西安": ("西安", 34.3416, 108.9398, "Asia/Shanghai"),
    "重庆": ("重庆", 29.5630, 106.5516, "Asia/Shanghai"),
    "香港": ("香港", 22.3193, 114.1694, "Asia/Hong_Kong"),
    "台北": ("台北", 25.0330, 121.5654, "Asia/Taipei"),
    "东京": ("东京", 35.6762, 139.6503, "Asia/Tokyo"),
    "新加坡": ("新加坡", 1.3521, 103.8198, "Asia/Singapore"),
    "纽约": ("纽约", 40.7128, -74.0060, "America/New_York"),
    "旧金山": ("旧金山", 37.7749, -122.4194, "America/Los_Angeles"),
    "伦敦": ("伦敦", 51.5074, -0.1278, "Europe/London"),
}


_CITY_ALIASES: dict[str, str] = {
    "beijing": "北京", "shanghai": "上海", "shenzhen": "深圳", "guangzhou": "广州",
    "hangzhou": "杭州", "chengdu": "成都", "nanjing": "南京", "wuhan": "武汉",
    "xian": "西安", "xi'an": "西安", "chongqing": "重庆", "hong kong": "香港",
    "hongkong": "香港", "taipei": "台北", "tokyo": "东京", "singapore": "新加坡",
    "new york": "纽约", "san francisco": "旧金山", "london": "伦敦",
}


def _normalize_city(city: str) -> str:
    clean = city.strip()
    if clean.endswith("市") and len(clean) >= 3:
        clean = clean[:-1]
    return _CITY_ALIASES.get(clean.lower(), clean)


def _lunar_str(d: date) -> str:
    try:
        ld = LunarDate.fromSolarDate(d.year, d.month, d.day)
        if ld.toSolarDate() != d:
            return "农历换算超出范围"
        leap = "闰" if ld.isLeapMonth else ""
        label = f"农历 {ld.year}年{leap}{ld.month}月{ld.day}日"
        if ld.month == 1 and ld.day == 1 and not ld.isLeapMonth:
            return label + "，正月初一（春节）"
        # The last month need not have thirty days. Test the actual lunar boundary.
        if ld.month == 12 and ld.day >= 29:
            following = d + timedelta(days=1)
            nxt = LunarDate.fromSolarDate(following.year, following.month, following.day)
            if (nxt.year, nxt.month, nxt.day) == (ld.year + 1, 1, 1):
                return label + "，除夕（次日为正月初一）"
        return label
    except Exception:
        return "农历换算超出范围"


def register_weather_time_tools(registry: ToolRegistry, redis_cp: RedisControlPlane) -> None:
    async def datetime_calc(args: dict[str, Any]) -> ToolOutcome:
        tz_name = str(args.get("timezone") or "Asia/Shanghai")
        target_tz_name = str(args.get("target_timezone") or "").strip()
        date_expr = str(args.get("date_expression") or "").strip()
        clock = str(args.get("time_of_day") or "").strip()
        offset_days = int(args.get("offset_days") or 0)

        try:
            tz = ZoneInfo(tz_name)
        except (KeyError, ValueError):
            return ToolOutcome("基准时区无效，请提供 IANA 时区名称。", ok=False)

        now_dt = datetime.now(tz)
        resolved_date = now_dt.date()
        if date_expr:
            parsed = _resolve_relative_zh_date(date_expr, now_dt.date())
            if parsed is not None:
                resolved_date = parsed
            else:
                return ToolOutcome(
                    content=f"无法解析日期表达式 '{date_expr}'，请传入 ISO 日期（如 2026-12-16）或中文相对表达（如 下周三、3天后）。",
                    ok=False,
                    provenance="trusted_local",
                )
        if offset_days:
            resolved_date = resolved_date + timedelta(days=offset_days)

        lunar = _lunar_str(resolved_date)
        weekday = _WEEKDAYS_ZH[resolved_date.weekday()]
        days_delta = (resolved_date - now_dt.date()).days

        lines = [
            f"当前时间 ({tz_name}): {now_dt.strftime('%Y-%m-%d %H:%M:%S')} {_WEEKDAYS_ZH[now_dt.weekday()]}",
            f"目标日期: {resolved_date.isoformat()} {weekday} ({lunar})，距今天 {days_delta:+d} 天",
        ]
        details: dict[str, Any] = {
            "card_type": "datetime",
            "timezone": tz_name,
            "current_iso": now_dt.isoformat(),
            "resolved_date": resolved_date.isoformat(),
            "weekday": weekday,
            "lunar": lunar,
            "days_from_today": days_delta,
        }

        if target_tz_name:
            try:
                t_tz = ZoneInfo(target_tz_name)
            except (KeyError, ValueError):
                return ToolOutcome("目标时区无效，请提供 IANA 时区名称。", ok=False)
            source = now_dt
            if date_expr or offset_days or clock:
                try:
                    local = time.fromisoformat(clock) if clock else now_dt.time()
                    if local.tzinfo is not None:
                        raise ValueError
                except ValueError:
                    return ToolOutcome("请用 HH:MM 或 HH:MM:SS 指定当地时间。", ok=False)
                source = datetime.combine(resolved_date, local, tzinfo=tz)
                # UTC round trips distinguish skipped hours from repeated hours at DST changes.
                if source.astimezone(UTC).astimezone(tz) != source:
                    return ToolOutcome("时钟跳变导致该当地时间不存在，请换一个时间。", ok=False)
                if source.replace(fold=0).utcoffset() != source.replace(fold=1).utcoffset():
                    return ToolOutcome("该当地时间重复出现，请确认是切换前还是切换后。", ok=False)
            converted = source.astimezone(t_tz)
            lines.append(f"换算起点 ({tz_name}): {source:%Y-%m-%d %H:%M:%S}")
            lines.append(
                f"目标时区 ({target_tz_name}): {converted:%Y-%m-%d %H:%M:%S} {_WEEKDAYS_ZH[converted.weekday()]}"
            )
            details["source_time"] = source.isoformat()
            details["target_timezone"] = target_tz_name
            details["target_time"] = converted.strftime("%Y-%m-%d %H:%M:%S")

        return ToolOutcome(content="\n".join(lines), details=details, provenance="trusted_local")

    async def weather_forecast(args: dict[str, Any]) -> ToolOutcome:
        city = _normalize_city(str(args.get("city") or ""))
        req_days = int(args.get("days") or 3)
        days = max(1, min(16, req_days))
        if not city:
            return ToolOutcome(content="请提供要查询的城市名称（如 上海、北京、Tokyo）。", ok=False)

        cache_key = f"weather:{city.lower()}:{days}"
        cached = await redis_cp.cache_get(cache_key)
        if cached is not None:
            return ToolOutcome(
                content=cached["content"],
                details=cached["details"],
                provenance="trusted_api",
                cached=True,
            )

        async with DeadlineClient(timeout=10.0) as client:
            if city in _CN_CITY_COORDS:
                display_name, lat, lon, tz_name = _CN_CITY_COORDS[city]
            else:
                geo_resp = await client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": city, "count": 5, "language": "zh", "format": "json"},
                )
                geo_resp.raise_for_status()
                results = geo_resp.json().get("results") or []
                if not results:
                    return ToolOutcome(
                        content=f"未找到城市 '{city}' 的地理坐标，请尝试更标准的城市名或英文名。",
                        ok=False,
                        provenance="trusted_api",
                    )
                g0 = results[0]
                display_name = f"{g0.get('name', city)} ({g0.get('country', '')})".strip()
                lat = float(g0["latitude"])
                lon = float(g0["longitude"])
                tz_name = str(g0.get("timezone") or "auto")

            fc_resp = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "timezone": tz_name,
                    "forecast_days": days,
                },
            )
            fc_resp.raise_for_status()
            data = fc_resp.json()

        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        cur_code = int(cur.get("weather_code") or 0)
        cur_desc = _WMO_CODES_ZH.get(cur_code, f"天气码 {cur_code}")

        forecast_rows: list[dict[str, Any]] = []
        dates = daily.get("time") or []
        codes = daily.get("weather_code") or []
        tmaxs = daily.get("temperature_2m_max") or []
        tmins = daily.get("temperature_2m_min") or []
        precips = daily.get("precipitation_probability_max") or []

        for i in range(min(len(dates), days)):
            wcode = int(codes[i] or 0) if i < len(codes) else 0
            forecast_rows.append(
                {
                    "date": dates[i],
                    "condition": _WMO_CODES_ZH.get(wcode, str(wcode)),
                    "temp_min_c": tmins[i] if i < len(tmins) else None,
                    "temp_max_c": tmaxs[i] if i < len(tmaxs) else None,
                    "precip_prob_pct": precips[i] if i < len(precips) else None,
                }
            )

        lines = [
            f"城市：{display_name}（数据源：Open-Meteo，观测时间：{cur.get('time', '')}）",
            f"当前实时：{cur_desc}，气温 {cur.get('temperature_2m')}°C（体感 {cur.get('apparent_temperature')}°C），"
            f"湿度 {cur.get('relative_humidity_2m')}%，风速 {cur.get('wind_speed_10m')} km/h",
            f"未来 {len(forecast_rows)} 天预报：",
        ]
        for row in forecast_rows:
            lines.append(
                f"- {row['date']}: {row['condition']}，{row['temp_min_c']}°C ~ {row['temp_max_c']}°C，降水概率 {row['precip_prob_pct']}%"
            )

        content = "\n".join(lines)
        details = {
            "card_type": "weather",
            "city": display_name,
            "source": "Open-Meteo",
            "observed_at": cur.get("time", ""),
            "current": {
                "condition": cur_desc,
                "temp_c": cur.get("temperature_2m"),
                "feels_like_c": cur.get("apparent_temperature"),
                "humidity_pct": cur.get("relative_humidity_2m"),
                "wind_kmh": cur.get("wind_speed_10m"),
            },
            "forecast": forecast_rows,
        }
        await redis_cp.cache_set(cache_key, {"content": content, "details": details}, ttl_seconds=900)
        return ToolOutcome(content=content, details=details, provenance="trusted_api")

    registry.register(
        ToolSpec(
            name="datetime_calc",
            description="确定性日期、相对日期（如下周三/3天后）、农历和跨时区换算工具。涉及任何时间与日期推算必须调用此工具。",
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {"type": "string", "description": "基准 IANA 时区，默认 Asia/Shanghai"},
                    "target_timezone": {"type": "string", "description": "可选，目标换算 IANA 时区，如 America/New_York"},
                    "time_of_day": {"type": "string", "description": "跨时区换算用户指定时刻时必填，基准时区当地 24 小时制 HH:MM 或 HH:MM:SS。省略时使用当前钟点。"},
                    "date_expression": {"type": "string", "description": "可选，ISO 日期或中文相对日期，如 '下周三'、'明天'、'5天后'、'2026-12-20'"},
                    "offset_days": {"type": "integer", "description": "可选，在目标日期上再偏移的天数"},
                },
            },
            risk_level="R0",
            provenance="trusted_local",
            category="weather_time",
            handler=datetime_calc,
        )
    )

    registry.register(
        ToolSpec(
            name="weather_forecast",
            description="查询全球任意城市的实时天气及未来 1-16 天逐日预报（Open-Meteo 真实数据）。",
            parameters={
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "城市名称（中文或英文），如 上海、北京、Tokyo"},
                    "days": {
                        "type": "integer",
                        "description": "预报天数（1 到 16），默认 3；查下周或远期天气请传 10 到 16",
                        "minimum": 1,
                        "maximum": 16,
                    },
                },
                "required": ["city"],
            },
            risk_level="R0",
            provenance="trusted_api",
            category="weather_time",
            handler=weather_forecast,
        )
    )
