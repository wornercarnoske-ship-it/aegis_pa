"""Public Open-Meteo transport and conversion to the QA weather contract."""

from typing import Any

import httpx

# Convert WMO weather interpretation codes to QA's OpenWeather condition groups.
_CODES = {
    0: 800, 1: 801, 2: 802, 3: 804, 45: 741, 48: 741,
    51: 300, 53: 301, 55: 302, 56: 511, 57: 511,
    61: 500, 63: 501, 65: 502, 66: 511, 67: 511,
    71: 600, 73: 601, 75: 602, 77: 611,
    80: 520, 81: 521, 82: 522, 85: 620, 86: 622,
    95: 211, 96: 212, 99: 212,
}


async def fetch_open_meteo(client, *, latitude, longitude, **options) -> dict[str, Any]:
    response = await client.get(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": latitude, "longitude": longitude, **options},
    )
    response.raise_for_status()
    return response.json()


def _row(data: dict, *, daily: bool = False) -> dict:
    from aegis_pa.connectors.weather_time import _WMO_CODES_ZH

    code = data["weather_code"]
    row = {
        "dt": data["time"],
        "weather": [{"id": _CODES.get(code), "description": _WMO_CODES_ZH.get(code, f"WMO {code}")}],
    }
    if daily:
        probability = data.get("precipitation_probability_max")
        return {
            **row, "temp": {"min": data["temperature_2m_min"], "max": data["temperature_2m_max"]},
            "sunrise": data.get("sunrise"), "sunset": data.get("sunset"),
            "pop": probability / 100 if probability is not None else None,
            "rain": data.get("rain_sum"), "speed": data.get("wind_speed_10m_max"),
        }
    probability = data.get("precipitation_probability")
    return {
        **row,
        "main": {"temp": data["temperature_2m"], "feels_like": data.get("apparent_temperature"),
                 "humidity": data.get("relative_humidity_2m"), "pressure": data.get("surface_pressure")},
        "wind": {"speed": data.get("wind_speed_10m"), "deg": data.get("wind_direction_10m")},
        "clouds": {"all": data.get("cloud_cover")},
        "visibility": data.get("visibility"),
        "rain": {"1h": data["rain"]} if data.get("rain") is not None else {},
        "pop": probability / 100 if probability is not None else None,
    }


async def query_weather(client, *, query, latitude, longitude, product, timeout):
    """Send only coordinates and forecast fields, never identifiers or user text."""
    from aegis_pa.connectors.weather_time import _CN_CITY_COORDS, _normalize_city
    from .time_weather import TimeWeatherError

    if latitude is None or longitude is None:
        city = _CN_CITY_COORDS.get(_normalize_city(query.split(",")[0]))
        if not city:
            raise TimeWeatherError("LOCATION_NOT_FOUND" if query else "USER_LOCATION_UNAVAILABLE")
        _, latitude, longitude, _ = city
    current = ("weather_code,temperature_2m,apparent_temperature,relative_humidity_2m,"
               "surface_pressure,cloud_cover,wind_speed_10m,wind_direction_10m,rain")
    if product == "current_weather":
        options = dict(current=current, daily="sunrise,sunset", forecast_days=1)
    elif product == "daily_weather":
        options = dict(daily="weather_code,temperature_2m_min,temperature_2m_max,sunrise,sunset,"
                             "precipitation_probability_max,rain_sum,wind_speed_10m_max", forecast_days=16)
    elif product == "hourly_weather":
        options = dict(hourly=current + ",precipitation_probability,visibility", forecast_days=5)
    else:
        raise TimeWeatherError("CAPABILITY_UNAVAILABLE")
    import asyncio
    try:
        async with asyncio.timeout(timeout):
            payload = await fetch_open_meteo(
                client, latitude=latitude, longitude=longitude, timezone="auto", timeformat="unixtime",
                wind_speed_unit="ms", **options,
            )
        place = {"coord": {"lat": latitude, "lon": longitude}, "timezone": payload["utc_offset_seconds"]}
        daily = payload.get("daily") or {}
        if product == "current_weather":
            sun = {k: values[0] for k, values in daily.items() if k in {"sunrise", "sunset"} and values}
            return {**place, **_row(payload["current"]), "sys": sun}
        series = daily if product == "daily_weather" else payload["hourly"]
        rows = [_row({key: values[i] for key, values in series.items()}, daily=product == "daily_weather")
                for i in range(len(series["time"]))]
        return {**place, "list": rows}
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise TimeWeatherError("UPSTREAM_TIMEOUT") from exc
    except httpx.HTTPStatusError as exc:
        raise TimeWeatherError("RATE_LIMITED" if exc.response.status_code == 429 else "UPSTREAM_ERROR") from exc
    except (httpx.HTTPError, KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        raise TimeWeatherError("UPSTREAM_ERROR") from exc
