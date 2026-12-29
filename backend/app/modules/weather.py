"""Cliente Open-Meteo (sin API key)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..config import WeatherLocation
from ..schemas.models import CurrentWeather, DailyForecast, HourlyForecast, WeatherData
from .base import PollingModule, utcnow

API_URL = "https://api.open-meteo.com/v1/forecast"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
HOURLY_HOURS = 12
DAILY_DAYS = 5


def _opt_int(value: Any) -> int | None:
    return round(value) if value is not None else None


def _opt_float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _parse_time(value: str | None, tz: ZoneInfo) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value).replace(tzinfo=tz)


# Variables que no se pueden promediar: se toman del primer modelo de la lista.
_FIRST_MODEL_VARS = frozenset({"weather_code", "is_day", "sunrise", "sunset"})
# Variables del "ahora" que se promedian (vía ``minutely_15``, porque Open-Meteo
# devuelve ``current`` de un solo modelo aunque se pidan varios).
_CURRENT_VARS = ("temperature_2m", "apparent_temperature", "relative_humidity_2m", "wind_speed_10m")


def _blend_section(section: dict[str, Any], models: list[str]) -> dict[str, Any]:
    """Convierte las series con sufijo de modelo (``temperature_2m_icon_seamless``...)
    en una sola serie por variable: media de los modelos con dato, o el valor
    del primer modelo para las variables de ``_FIRST_MODEL_VARS``."""
    by_var: dict[str, dict[str, list[Any]]] = {}
    out: dict[str, Any] = {}
    for key, values in section.items():
        model = next((m for m in models if key.endswith(f"_{m}")), None)
        if model is None:
            out[key] = values  # time, interval...
        else:
            by_var.setdefault(key[: -len(model) - 1], {})[model] = values

    for var, per_model in by_var.items():
        series = [per_model[m] for m in models if m in per_model]
        blended: list[Any] = []
        for i in range(max(len(s) for s in series)):
            values = [s[i] for s in series if i < len(s) and s[i] is not None]
            if not values:
                blended.append(None)
            elif var in _FIRST_MODEL_VARS:
                blended.append(values[0])
            else:
                blended.append(round(sum(values) / len(values), 1))
        out[var] = blended
    return out


def blend_models(payload: dict[str, Any], models: list[str]) -> dict[str, Any]:
    """Respuesta multimodelo de Open-Meteo -> mismo formato que con un solo modelo."""
    result = dict(payload)
    for section in ("hourly", "daily", "minutely_15"):
        if section in payload:
            result[section] = _blend_section(payload[section], models)

    current = dict(payload["current"])
    minutely = result.get("minutely_15") or {}
    times = minutely.get("time") or []
    if current.get("time") in times:
        i = times.index(current["time"])
        for var in _CURRENT_VARS:
            value = (minutely.get(var) or [None] * len(times))[i]
            if value is not None:
                current[var] = value
    result["current"] = current
    return result


def parse_air_quality(payload: dict[str, Any]) -> int | None:
    """Índice europeo de calidad del aire (EAQI) actual."""
    return _opt_int((payload.get("current") or {}).get("european_aqi"))


def parse_forecast(payload: dict[str, Any], location: str, air_quality: int | None = None) -> WeatherData:
    tz = ZoneInfo(payload.get("timezone") or "UTC")
    cur = payload["current"]
    current = CurrentWeather(
        temperature=float(cur["temperature_2m"]),
        apparent_temperature=float(cur["apparent_temperature"]),
        humidity=float(cur["relative_humidity_2m"]),
        wind_speed=float(cur["wind_speed_10m"]),
        weather_code=int(cur["weather_code"]),
        is_day=bool(cur["is_day"]),
        european_aqi=air_quality,
    )

    # Próximas horas a partir de la hora en curso.
    now_hour = datetime.fromisoformat(cur["time"]).replace(minute=0, tzinfo=tz)
    h = payload["hourly"]
    hourly: list[HourlyForecast] = []
    for i, raw_time in enumerate(h["time"]):
        when = datetime.fromisoformat(raw_time).replace(tzinfo=tz)
        if when <= now_hour:
            continue
        hourly.append(
            HourlyForecast(
                time=when,
                temperature=float(h["temperature_2m"][i]),
                weather_code=int(h["weather_code"][i]),
                precipitation_probability=_opt_int(h["precipitation_probability"][i]),
                is_day=bool(h["is_day"][i]),
            )
        )
        if len(hourly) == HOURLY_HOURS:
            break

    d = payload["daily"]

    def daily_value(key: str, i: int) -> Any:
        values = d.get(key) or []
        return values[i] if i < len(values) else None

    daily = [
        DailyForecast(
            date=date.fromisoformat(d["time"][i]),
            temperature_min=float(d["temperature_2m_min"][i]),
            temperature_max=float(d["temperature_2m_max"][i]),
            weather_code=int(d["weather_code"][i]),
            precipitation_probability_max=_opt_int(d["precipitation_probability_max"][i]),
            apparent_temperature_min=_opt_float(daily_value("apparent_temperature_min", i)),
            apparent_temperature_max=_opt_float(daily_value("apparent_temperature_max", i)),
            wind_speed_max=_opt_float(daily_value("wind_speed_10m_max", i)),
            uv_index_max=_opt_float(daily_value("uv_index_max", i)),
            sunrise=_parse_time(d["sunrise"][i], tz),
            sunset=_parse_time(d["sunset"][i], tz),
        )
        for i in range(min(DAILY_DAYS, len(d["time"])))
    ]

    return WeatherData(fetched_at=utcnow(), location=location, current=current, hourly=hourly, daily=daily)


class WeatherModule(PollingModule[WeatherData]):
    """Una instancia por ubicación configurada."""

    name = "weather"

    def __init__(self, location: WeatherLocation, interval_minutes: float, client: httpx.AsyncClient) -> None:
        self.name = f"weather:{location.name}"
        super().__init__(interval_minutes * 60, retry_seconds=60)
        self.location = location
        self._client = client

    async def fetch(self) -> WeatherData:
        params = {
            "latitude": self.location.latitude,
            "longitude": self.location.longitude,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code,is_day",
            "hourly": "temperature_2m,weather_code,precipitation_probability,is_day",
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,apparent_temperature_max,"
                "apparent_temperature_min,precipitation_probability_max,wind_speed_10m_max,uv_index_max,sunrise,sunset"
            ),
            "timezone": "auto",
            "forecast_days": DAILY_DAYS + 1,  # margen para las 12 h siguientes cerca de medianoche
            "wind_speed_unit": "kmh",
        }
        models = self.location.models
        if models:
            params["models"] = ",".join(models)
            params["minutely_15"] = ",".join(_CURRENT_VARS)
            params["past_minutely_15"] = 1
            params["forecast_minutely_15"] = 2
        forecast, air_quality = await asyncio.gather(self._client.get(API_URL, params=params), self._fetch_air_quality())
        forecast.raise_for_status()
        payload = forecast.json()
        if models:
            payload = blend_models(payload, models)
        return parse_forecast(payload, self.location.name, air_quality)

    async def _fetch_air_quality(self) -> int | None:
        """Opcional: si falla, el tiempo se muestra igualmente sin este dato."""
        params = {
            "latitude": self.location.latitude,
            "longitude": self.location.longitude,
            "current": "european_aqi",
            "timezone": "auto",
        }
        try:
            response = await self._client.get(AIR_QUALITY_URL, params=params)
            response.raise_for_status()
            return parse_air_quality(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            self.log.warning("Calidad del aire no disponible: %s", exc)
            return None
