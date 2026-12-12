from __future__ import annotations

import random
import subprocess
import os
import math
import re
import threading
import time as time_module
from email.utils import parsedate_to_datetime
from functools import lru_cache
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import airportsdata
import httpx


RYANAIR_FARES = "https://www.ryanair.com/api/farfnd/v4/oneWayFares"
RYANAIR_TIMETABLE = "https://www.ryanair.com/api/timtbl/3/schedules"
RYANAIR_AIRPORTS = "https://www.ryanair.com/api/views/locate/5/airports/en/active"
AIRPORTS = airportsdata.load("IATA")
RYANAIR_MIN_DELAY = float(os.getenv("RYANAIR_MIN_DELAY", "0"))
RYANAIR_MAX_DELAY = float(os.getenv("RYANAIR_MAX_DELAY", "0"))
WIZZAIR_FALLBACK_VERSION = "29.31.1"
WIZZAIR_MIN_DELAY = float(os.getenv("WIZZAIR_MIN_DELAY", "0"))
WIZZAIR_MAX_DELAY = float(os.getenv("WIZZAIR_MAX_DELAY", "0"))
WIZZAIR_WINDOW_DAYS = 30
_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0
_WIZZAIR_REQUEST_LOCK = threading.Lock()
_WIZZAIR_LAST_REQUEST_AT = 0.0


def _throttle_ryanair() -> None:
    """Apply an optional operator-configured delay; disabled by default."""
    global _LAST_REQUEST_AT
    if max(RYANAIR_MIN_DELAY, RYANAIR_MAX_DELAY) <= 0:
        return
    with _REQUEST_LOCK:
        interval = random.uniform(
            min(RYANAIR_MIN_DELAY, RYANAIR_MAX_DELAY),
            max(RYANAIR_MIN_DELAY, RYANAIR_MAX_DELAY),
        )
        remaining = interval - (time_module.monotonic() - _LAST_REQUEST_AT)
        if remaining > 0:
            time_module.sleep(remaining)
        _LAST_REQUEST_AT = time_module.monotonic()


def _throttle_wizzair() -> None:
    """Apply an optional operator-configured delay; disabled by default."""
    global _WIZZAIR_LAST_REQUEST_AT
    if max(WIZZAIR_MIN_DELAY, WIZZAIR_MAX_DELAY) <= 0:
        return
    with _WIZZAIR_REQUEST_LOCK:
        interval = random.uniform(
            min(WIZZAIR_MIN_DELAY, WIZZAIR_MAX_DELAY),
            max(WIZZAIR_MIN_DELAY, WIZZAIR_MAX_DELAY),
        )
        remaining = interval - (time_module.monotonic() - _WIZZAIR_LAST_REQUEST_AT)
        if remaining > 0:
            time_module.sleep(remaining)
        _WIZZAIR_LAST_REQUEST_AT = time_module.monotonic()


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after:
        try:
            return max(0.0, float(retry_after))
        except ValueError:
            try:
                requested_at = parsedate_to_datetime(retry_after)
                if requested_at.tzinfo is None:
                    requested_at = requested_at.replace(tzinfo=timezone.utc)
                return max(0.0, (requested_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return min(1.5 * (2**attempt) * random.uniform(0.85, 1.2), 30.0)


def _get_with_retry(
    client: httpx.Client,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    attempts: int = 5,
) -> httpx.Response:
    """Retry transient airline/API failures with bounded exponential backoff."""
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            _throttle_ryanair()
            response = client.get(url, params=params)
            response.raise_for_status()
            return response
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_error = exc
            retryable = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError)
                and (exc.response.status_code == 429 or exc.response.status_code >= 500)
            )
            if not retryable or attempt == attempts - 1:
                raise
            response = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
            time_module.sleep(_retry_delay(response, attempt))
    raise RuntimeError("Ryanair-Anfrage fehlgeschlagen") from last_error


def _local_datetime(value: str, airport: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        return parsed
    timezone_name = AIRPORTS.get(airport, {}).get("tz") or "UTC"
    return parsed.replace(tzinfo=ZoneInfo(timezone_name))


def _parse_ryanair_fare(raw: dict[str, Any]) -> dict[str, Any] | None:
    outbound = raw.get("outbound") or {}
    departure = outbound.get("departureDate")
    arrival = outbound.get("arrivalDate")
    price = raw.get("summary", {}).get("price", {})
    origin = outbound.get("departureAirport", {}).get("iataCode")
    destination = outbound.get("arrivalAirport", {}).get("iataCode")
    if not all((departure, arrival, origin, destination, price.get("value") is not None)):
        return None
    return {
        "provider": "ryanair",
        "airline": "Ryanair",
        "flight_number": outbound.get("flightNumber"),
        "origin": origin,
        "destination": destination,
        "departure_time": _local_datetime(departure, origin),
        "arrival_time": _local_datetime(arrival, destination),
        "price": float(price["value"]),
        "currency": price.get("currencyCode", "EUR"),
        "booking_url": "https://www.ryanair.com/",
    }


@lru_cache(maxsize=4096)
def _ryanair_schedule(origin: str, destination: str, year: int, month: int) -> dict[tuple[int, str], tuple[str, str]]:
    url = f"{RYANAIR_TIMETABLE}/{origin}/{destination}/years/{year}/months/{month}"
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "FareGraph/0.3"}) as client:
        response = _get_with_retry(client, url)
    schedule: dict[tuple[int, str], tuple[str, str]] = {}
    for day in response.json().get("days", []):
        for flight in day.get("flights", []):
            number = f"{flight.get('carrierCode', '')}{flight.get('number', '')}".replace(" ", "")
            schedule[(int(day["day"]), number)] = (flight["departureTime"], flight["arrivalTime"])
    return schedule


def _matches_ryanair_timetable(offer: dict[str, Any]) -> bool:
    departure = offer["departure_time"]
    schedule = _ryanair_schedule(
        offer["origin"], offer["destination"], departure.year, departure.month
    )
    expected = schedule.get((departure.day, (offer["flight_number"] or "").replace(" ", "")))
    if not expected:
        return False
    departure_local = departure.astimezone(ZoneInfo(AIRPORTS.get(offer["origin"], {}).get("tz") or "UTC"))
    arrival_local = offer["arrival_time"].astimezone(ZoneInfo(AIRPORTS.get(offer["destination"], {}).get("tz") or "UTC"))
    return departure_local.strftime("%H:%M") == expected[0] and arrival_local.strftime("%H:%M") == expected[1]


def fetch_ryanair(origin: str, date_from: date, date_to: date, max_price: float) -> list[dict[str, Any]]:
    offers: list[dict[str, Any]] = []
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "FareGraph/0.1"}) as client:
        chunk_from = date_from
        while chunk_from <= date_to:
            # Ryanair's fare finder can omit valid fares from broad date
            # windows even when every result page is consumed. Three-day
            # windows stay complete in practice without requiring one request
            # per calendar day.
            chunk_to = min(chunk_from + timedelta(days=2), date_to)
            params = {
                "departureAirportIataCode": origin.upper(),
                "outboundDepartureDateFrom": chunk_from.isoformat(),
                "outboundDepartureDateTo": chunk_to.isoformat(),
                "currency": "EUR",
                "language": "de",
                "market": "de-de",
                "offset": 0,
            }
            seen_offsets = {0}
            page_count = 0
            while True:
                response = _get_with_retry(client, RYANAIR_FARES, params=params)
                payload = response.json()
                rows = payload.get("fares", [])
                for row in rows:
                    parsed = _parse_ryanair_fare(row)
                    if parsed and parsed["price"] <= max_price and _matches_ryanair_timetable(parsed):
                        offers.append(parsed)
                if not payload.get("nextPage") or not rows:
                    break
                next_offset = int(params["offset"]) + len(rows)
                page_count += 1
                if next_offset in seen_offsets or page_count >= 200:
                    raise httpx.TransportError(
                        "Ryanair-Paginierung konnte nicht vollständig abgeschlossen werden"
                    )
                seen_offsets.add(next_offset)
                params["offset"] = next_offset
            chunk_from = chunk_to + timedelta(days=1)
    return offers


def fetch_ryanair_airports() -> list[dict[str, Any]]:
    """Return Ryanair's active airport catalogue with canonical coordinates."""
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "FareGraph/0.4"}) as client:
        response = _get_with_retry(client, RYANAIR_AIRPORTS)
    airports: list[dict[str, Any]] = []
    for raw in response.json():
        coordinates = raw.get("coordinates") or {}
        code = (raw.get("code") or "").strip().upper()
        latitude = coordinates.get("latitude")
        longitude = coordinates.get("longitude")
        if len(code) != 3 or latitude is None or longitude is None:
            continue
        airports.append({
            "code": code,
            "name": raw.get("name") or code,
            "city": (raw.get("city") or {}).get("name") or "",
            "country": (raw.get("country") or {}).get("name") or "",
            "timezone": raw.get("timeZone") or "",
            "latitude": float(latitude),
            "longitude": float(longitude),
        })
    return airports


# --- Wizz Air ---------------------------------------------------------------
#
# Wizz Air's booking API lives at https://be.wizzair.com/{version}/Api, where
# {version} changes with every deployment. The API version is scraped from the
# SPA start page and falls back to a pinned version, which degrades slowly
# instead of breaking hard. Every endpoint needs a session handshake (a warmed
# start page plus userSession/new) and echoes the RequestVerificationToken
# cookie back as the X-RequestVerificationToken header; the token rotates, so
# it is re-read from the cookie jar before every request.
#
# The full availability endpoint search/search sits behind a Kasada bot gate
# and is therefore not used. The un-gated priced surface is
# search/FlightDatesMultiArrival (operating days for up to five destinations
# per request) and search/timetableV2 (cheapest fare per day plus every
# departure time of that day). Two consequences:
#
# 1. Wizz Air offers carry the day's cheapest fare instead of a per-departure
#    price, and no flight numbers.
# 2. The un-gated endpoints publish no arrival times, so arrival is estimated
#    from great-circle distance. Prices come back in the departure station's
#    local currency and are converted to EUR with ECB-referenced daily rates.

_WIZZAIR_VERSION_CACHE: tuple[float, str] | None = None
_WIZZAIR_VERSION_TTL = 6 * 3600.0
_WIZZAIR_NETWORK: dict[str, dict[str, Any]] | None = None
_WIZZAIR_NETWORK_AT = 0.0
_WIZZAIR_NETWORK_TTL = 12 * 3600.0
_WIZZAIR_NETWORK_LOCK = threading.Lock()
_WIZZAIR_RATES: dict[str, float] = {}
_WIZZAIR_RATES_AT = 0.0
_WIZZAIR_RATES_TTL = 12 * 3600.0
_WIZZAIR_RATES_LOCK = threading.Lock()


def _wizzair_api_version(client: httpx.Client, html: str | None = None) -> str:
    """Resolve the current booking API version, scraping the SPA start page."""
    global _WIZZAIR_VERSION_CACHE
    override = os.getenv("WIZZAIR_API_VERSION")
    if override:
        return override
    now = time_module.monotonic()
    if _WIZZAIR_VERSION_CACHE is not None and now - _WIZZAIR_VERSION_CACHE[0] < _WIZZAIR_VERSION_TTL:
        return _WIZZAIR_VERSION_CACHE[1]
    version = WIZZAIR_FALLBACK_VERSION
    if html is None:
        try:
            response = client.get("https://www.wizzair.com/en-gb")
            if response.status_code == 200:
                html = response.text
        except (httpx.HTTPError, OSError):
            html = None
    if html:
        match = re.search(r"be\.wizzair\.com/(\d+\.\d+\.\d+)/Api", html)
        if match:
            version = match.group(1)
    if version == WIZZAIR_FALLBACK_VERSION:
        try:
            completed = subprocess.run(
                ["curl", "-sS", "--max-time", "10", "-A",
                 "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                 "https://www.wizzair.com/en-gb"],
                capture_output=True, text=True, timeout=15)
            match = re.search(r"be\.wizzair\.com/(\d+\.\d+\.\d+)/Api", completed.stdout or "")
            if match:
                version = match.group(1)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            pass
    _WIZZAIR_VERSION_CACHE = (now, version)
    return version


def _wizzair_handshake(client: httpx.Client) -> str:
    """Resolve the API version and open an anonymous session."""
    version = _wizzair_api_version(client)
    response = client.get(f"https://be.wizzair.com/{version}/Api/userSession/new",
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"})
    response.raise_for_status()
    return version


def _wizzair_request(
    client: httpx.Client,
    version: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    attempts: int = 5,
) -> Any:
    """Call a Wizz Air endpoint with retries; never retry the Kasada 429 gate."""
    url = f"https://be.wizzair.com/{version}/Api/{path}"
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            _throttle_wizzair()
            headers: dict[str, str] = {}
            token = client.cookies.get("RequestVerificationToken")
            if token:
                headers["X-RequestVerificationToken"] = token
            if payload is not None:
                response = client.post(url, params=params, json=payload, headers=headers)
            else:
                response = client.get(url, params=params, headers=headers)
            response.raise_for_status()
            return response.json()
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_error = exc
            if isinstance(exc, httpx.HTTPStatusError):
                # 429 is the Kasada bot gate with a zero-byte body; retrying
                # only adds load. Other 4xx responses mean the request itself
                # is wrong, so neither is retried.
                if exc.response.status_code < 500:
                    raise
            if attempt == attempts - 1:
                raise
            response = exc.response if isinstance(exc, httpx.HTTPStatusError) else None
            time_module.sleep(_retry_delay(response, attempt))
    raise RuntimeError("Wizz-Air-Anfrage fehlgeschlagen") from last_error


def _wizzair_network(client: httpx.Client, version: str) -> dict[str, dict[str, Any]]:
    """Return Wizz Air's station network from asset/map, cached in memory."""
    global _WIZZAIR_NETWORK, _WIZZAIR_NETWORK_AT
    if _WIZZAIR_NETWORK is not None and time_module.monotonic() - _WIZZAIR_NETWORK_AT < _WIZZAIR_NETWORK_TTL:
        return _WIZZAIR_NETWORK
    with _WIZZAIR_NETWORK_LOCK:
        if _WIZZAIR_NETWORK is not None and time_module.monotonic() - _WIZZAIR_NETWORK_AT < _WIZZAIR_NETWORK_TTL:
            return _WIZZAIR_NETWORK
        data = _wizzair_request(client, version, "asset/map", params={"languageCode": "en-gb"})
        network: dict[str, dict[str, Any]] = {}
        for city in data.get("cities") or []:
            if city.get("isFakeStation"):
                continue
            code = (city.get("iata") or "").strip().upper()
            if len(code) != 3:
                continue
            destinations = set()
            for connection in city.get("connections") or []:
                if not connection.get("isDirectFlight"):
                    continue
                destination = (connection.get("iata") or "").strip().upper()
                if len(destination) == 3:
                    destinations.add(destination)
            network[code] = {
                "destinations": destinations,
                "name": city.get("shortName") or code,
                "country": city.get("countryName") or "",
                "latitude": city.get("latitude"),
                "longitude": city.get("longitude"),
            }
        if not network:
            raise RuntimeError("Der Wizz-Air-Flughafenkatalog ist leer")
        _WIZZAIR_NETWORK = network
        _WIZZAIR_NETWORK_AT = time_module.monotonic()
        return network


def _wizzair_eur_rates() -> dict[str, float]:
    """Daily EUR conversion rates (ECB-referenced) for Wizz price currencies."""
    global _WIZZAIR_RATES, _WIZZAIR_RATES_AT
    if _WIZZAIR_RATES and time_module.monotonic() - _WIZZAIR_RATES_AT < _WIZZAIR_RATES_TTL:
        return _WIZZAIR_RATES
    with _WIZZAIR_RATES_LOCK:
        if _WIZZAIR_RATES and time_module.monotonic() - _WIZZAIR_RATES_AT < _WIZZAIR_RATES_TTL:
            return _WIZZAIR_RATES
        with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "FareGraph/0.4"}) as client:
            response = client.get("https://open.er-api.com/v6/latest/EUR")
        rates = (response.json() or {}).get("rates") or {}
        if "EUR" not in rates:
            raise RuntimeError("Währungskurse konnten nicht geladen werden")
        _WIZZAIR_RATES = {str(code).upper(): float(value) for code, value in rates.items() if value}
        _WIZZAIR_RATES_AT = time_module.monotonic()
        return _WIZZAIR_RATES


def _wizzair_to_eur(amount: float, currency: str) -> float:
    currency = (currency or "EUR").strip().upper()
    if currency == "EUR":
        return float(amount)
    rate = _wizzair_eur_rates().get(currency)
    if not rate:
        raise RuntimeError(f"Kein Wechselkurs für {currency} verfügbar")
    return float(amount) / rate


def _haversine_km(lat1: float | None, lon1: float | None, lat2: float | None, lon2: float | None) -> float:
    if lat1 is None or lon1 is None or lat2 is None or lon2 is None:
        return 0.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _estimate_wizzair_arrival(origin: str, destination: str, departure: datetime) -> datetime:
    """Estimate arrival, because Wizz's un-gated endpoints publish none.

    Block time is approximated from great-circle distance at roughly
    700 km/h cruise plus a 40-minute turnaround overhead; the result is
    rounded to five minutes and anchored in the destination's timezone.
    """
    start = AIRPORTS.get(origin, {})
    end = AIRPORTS.get(destination, {})
    distance = _haversine_km(start.get("lat"), start.get("lon"), end.get("lat"), end.get("lon"))
    minutes = 40 + distance / 700.0 * 60.0
    minutes = max(45.0, round(minutes / 5.0) * 5.0)
    arrival = departure + timedelta(minutes=minutes)
    timezone_name = end.get("tz") or start.get("tz") or "UTC"
    return arrival.astimezone(ZoneInfo(timezone_name))


def _wizzair_operating_days(
    client: httpx.Client,
    version: str,
    origin: str,
    destinations: list[str],
    date_from: date,
    date_to: date,
) -> dict[str, set[date]]:
    """Operating days per destination, queried five destinations at a time."""
    days: dict[str, set[date]] = {}
    for batch_start in range(0, len(destinations), 5):
        batch = destinations[batch_start:batch_start + 5]
        chunk_from = date_from
        while chunk_from <= date_to:
            chunk_to = min(chunk_from + timedelta(days=WIZZAIR_WINDOW_DAYS - 1), date_to)
            data = _wizzair_request(client, version, "search/FlightDatesMultiArrival", payload={
                "departureStation": origin,
                "arrivalStations": batch,
                "from": chunk_from.isoformat(),
                "to": chunk_to.isoformat(),
            })
            routes = data.get("outboundFlights") or data.get("arrivalStationResults") or {}
            for key, values in routes.items():
                arrival = str(key).split("-")[-1].strip().upper()
                if arrival not in batch:
                    continue
                for value in values or []:
                    try:
                        parsed = datetime.fromisoformat(str(value))
                    except ValueError:
                        continue
                    days.setdefault(arrival, set()).add(parsed.date())
            chunk_from = chunk_to + timedelta(days=1)
    return days


def fetch_wizzair(origin: str, date_from: date, date_to: date, max_price: float) -> list[dict[str, Any]]:
    """Collect Wizz Air offers as day-level cheapest fares with all departures."""
    origin = origin.strip().upper()
    offers: list[dict[str, Any]] = []
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "FareGraph/0.4"}) as client:
        version = _wizzair_handshake(client)
        network = _wizzair_network(client, version)
        destinations = sorted(network.get(origin, {}).get("destinations", set()))
        if not destinations:
            return offers
        operating = _wizzair_operating_days(client, version, origin, destinations, date_from, date_to)
        for destination, operating_days in sorted(operating.items()):
            if not operating_days:
                continue
            chunk_from = date_from
            while chunk_from <= date_to:
                chunk_to = min(chunk_from + timedelta(days=WIZZAIR_WINDOW_DAYS - 1), date_to)
                data = _wizzair_request(client, version, "search/timetableV2", payload={
                    "flightList": [{
                        "departureStation": origin,
                        "arrivalStation": destination,
                        "from": chunk_from.isoformat(),
                        "to": chunk_to.isoformat(),
                    }],
                    "priceType": "regular",
                    "adultCount": 1,
                    "childCount": 0,
                    "infantCount": 0,
                })
                for entry in data.get("outboundFlights") or []:
                    price = entry.get("price") or {}
                    # "checkPrice" and "noData" days carry an amount of 0 and
                    # no live fare; taking them at face value would make an
                    # unpriced day look free.
                    if entry.get("priceType") in ("checkPrice", "noData"):
                        continue
                    amount = price.get("amount")
                    if not amount or float(amount) <= 0:
                        continue
                    try:
                        eur_price = round(_wizzair_to_eur(float(amount), price.get("currencyCode", "EUR")), 2)
                    except RuntimeError:
                        continue
                    if eur_price > max_price:
                        continue
                    for departure_raw in entry.get("departureDates") or []:
                        departure_value = departure_raw.get("date") if isinstance(departure_raw, dict) else departure_raw
                        if not departure_value:
                            continue
                        departure = _local_datetime(str(departure_value), origin)
                        offers.append({
                            "provider": "wizzair",
                            "airline": "Wizz Air",
                            "flight_number": None,
                            "origin": origin,
                            "destination": destination,
                            "departure_time": departure,
                            "arrival_time": _estimate_wizzair_arrival(origin, destination, departure),
                            "price": eur_price,
                            "currency": "EUR",
                            "booking_url": "https://www.wizzair.com/",
                        })
                chunk_from = chunk_to + timedelta(days=1)
    return offers


def fetch_wizzair_airports() -> list[dict[str, Any]]:
    """Return Wizz Air's station catalogue from the route map."""
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "FareGraph/0.4"}) as client:
        version = _wizzair_handshake(client)
        network = _wizzair_network(client, version)
    airports: list[dict[str, Any]] = []
    for code, info in sorted(network.items()):
        latitude = info.get("latitude")
        longitude = info.get("longitude")
        if latitude is None or longitude is None:
            continue
        airports.append({
            "code": code,
            "name": info.get("name") or code,
            "city": info.get("name") or "",
            "country": info.get("country") or "",
            "timezone": AIRPORTS.get(code, {}).get("tz") or "",
            "latitude": float(latitude),
            "longitude": float(longitude),
        })
    return airports


DEMO_CONNECTIONS = {
    "CGN": ["IBZ", "PMI", "DUB", "BGY"],
    "DUS": ["DUB", "PMI", "BGY"],
    "NRN": ["BGY", "DUB", "SOF"],
    "IBZ": ["DUB", "MAN", "BGY"],
    "PMI": ["DUB", "BCN", "CGN"],
    "DUB": ["NRN", "CGN", "SOF"],
    "EIN": ["DUB", "BGY", "SOF"],
    "BGY": ["SOF", "CGN", "NRN"],
    "SOF": ["CGN", "DUS", "NRN"],
    "MAN": ["CGN", "DUS"],
    "BCN": ["CGN", "DUS"],
}


def fetch_provider_airports(provider: str) -> list[dict[str, Any]]:
    if provider == "ryanair":
        return fetch_ryanair_airports()
    if provider == "wizzair":
        return fetch_wizzair_airports()
    if provider == "demo":
        codes = sorted(set(DEMO_CONNECTIONS) | {code for destinations in DEMO_CONNECTIONS.values() for code in destinations})
        result = []
        for code in codes:
            raw = AIRPORTS.get(code, {})
            if raw.get("lat") is None or raw.get("lon") is None:
                continue
            result.append({
                "code": code,
                "name": raw.get("name") or code,
                "city": raw.get("city") or "",
                "country": raw.get("country") or "",
                "timezone": raw.get("tz") or "",
                "latitude": float(raw["lat"]),
                "longitude": float(raw["lon"]),
            })
        return result
    raise ValueError(f"Unbekannter Provider: {provider}")


def fetch_demo(origin: str, date_from: date, date_to: date, max_price: float) -> list[dict[str, Any]]:
    offers: list[dict[str, Any]] = []
    destinations = DEMO_CONNECTIONS.get(origin.upper(), [])
    current = date_from
    while current <= date_to:
        for destination in destinations:
            seed = f"{origin}-{destination}-{current.isoformat()}"
            rng = random.Random(seed)
            if rng.random() < 0.72:
                hour = rng.choice([6, 8, 10, 13, 16, 19, 21])
                departure = datetime.combine(current, time(hour, rng.choice([0, 15, 30, 45])), timezone.utc)
                arrival = departure + timedelta(minutes=rng.randint(85, 190))
                price = round(rng.uniform(12, 58), 2)
                if price <= max_price:
                    offers.append({
                        "provider": "demo",
                        "airline": "Demo Air",
                        "flight_number": f"DE{rng.randint(100, 999)}",
                        "origin": origin.upper(),
                        "destination": destination,
                        "departure_time": departure,
                        "arrival_time": arrival,
                        "price": price,
                        "currency": "EUR",
                        "booking_url": None,
                    })
        current += timedelta(days=1)
    return offers


def fetch_offers(provider: str, origin: str, date_from: date, date_to: date, max_price: float):
    if provider == "demo":
        return fetch_demo(origin, date_from, date_to, max_price)
    if provider == "ryanair":
        return fetch_ryanair(origin, date_from, date_to, max_price)
    if provider == "wizzair":
        return fetch_wizzair(origin, date_from, date_to, max_price)
    raise ValueError(f"Unbekannter Provider: {provider}")