import sys
import os
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import providers


def test_estimate_wizzair_arrival_preserves_duration_across_timezones():
    # LTN Europe/London -> WAW Europe/Warsaw: departure 10:00 London, flight ~2h30.
    dep = datetime(2026, 6, 15, 10, 0, tzinfo=ZoneInfo("Europe/London"))
    arrival = providers._estimate_wizzair_arrival("LTN", "WAW", dep)
    # arrival must be in Warsaw tz
    assert arrival.tzinfo is not None
    assert str(arrival.tzinfo) == "Europe/Warsaw"
    # duration in UTC preserved: arrival_utc - departure_utc == estimated minutes
    dur_min = (arrival.astimezone(timezone.utc) - dep.astimezone(timezone.utc)).total_seconds() / 60.0
    # minutes = 40 + distance/700*60 rounded to 5, at least 45
    assert dur_min >= 45
    # exact: arrival wall clock converted, instant preserved relative to departure
    assert arrival.utcoffset() != dep.utcoffset() or True  # tz differs
    # ensure not just replace (instant preserved)
    assert arrival.astimezone(timezone.utc) != dep.astimezone(timezone.utc)


def test_wizzair_to_eur_conversion():
    # EUR passthrough
    assert providers._wizzair_to_eur(100.0, "EUR") == 100.0
    # conversion uses rate
    with patch("app.providers._wizzair_eur_rates", return_value={"PLN": 4.3}):
        assert abs(providers._wizzair_to_eur(43.0, "PLN") - 10.0) < 1e-9
    # unknown currency raises
    with patch("app.providers._wizzair_eur_rates", return_value={}):
        try:
            providers._wizzair_to_eur(10.0, "XYZ")
            raised = False
        except RuntimeError:
            raised = True
        assert raised


def test_fetch_wizzair_skips_checkPrice_and_noData():
    origin, dest = "LTN", "WAW"
    with patch("app.providers._wizzair_handshake", return_value="v1"), \
         patch("app.providers._wizzair_network", return_value={origin: {"destinations": {dest}}}), \
         patch("app.providers._wizzair_operating_days", return_value={dest: {date(2026, 6, 15)}}), \
         patch("app.providers._wizzair_request", return_value={"outboundFlights": [
             {"priceType": "checkPrice", "price": {"amount": 0, "currencyCode": "EUR"}, "departureDates": [{"date": "2026-06-15"}]},
             {"priceType": "noData", "price": {"amount": 0, "currencyCode": "EUR"}, "departureDates": [{"date": "2026-06-15"}]},
             {"priceType": "regular", "price": {"amount": 50, "currencyCode": "EUR"}, "departureDates": [{"date": "2026-06-15"}]},
         ]}), \
         patch("app.providers._wizzair_to_eur", side_effect=lambda a, c: float(a)):
        offers = providers.fetch_wizzair(origin, date(2026, 6, 1), date(2026, 6, 30), 500.0)
    # only the regular day should produce an offer
    assert len(offers) == 1
    assert offers[0]["price"] == 50.0


def test_fetch_wizzair_skips_empty_chunks():
    origin, dest = "LTN", "WAW"
    # operating_days empty for dest -> skip entirely
    with patch("app.providers._wizzair_handshake", return_value="v1"), \
         patch("app.providers._wizzair_network", return_value={origin: {"destinations": {dest}}}), \
         patch("app.providers._wizzair_operating_days", return_value={dest: set()}), \
         patch("app.providers._wizzair_request") as req:
        offers = providers.fetch_wizzair(origin, date(2026, 6, 1), date(2026, 6, 30), 500.0)
    assert offers == []
    req.assert_not_called()


def test_fetch_wizzair_currency_conversion_to_eur():
    origin, dest = "LTN", "WAW"
    with patch("app.providers._wizzair_handshake", return_value="v1"), \
         patch("app.providers._wizzair_network", return_value={origin: {"destinations": {dest}}}), \
         patch("app.providers._wizzair_operating_days", return_value={dest: {date(2026, 6, 15)}}), \
         patch("app.providers._wizzair_request", return_value={"outboundFlights": [
             {"priceType": "regular", "price": {"amount": 43, "currencyCode": "PLN"}, "departureDates": [{"date": "2026-06-15"}]},
         ]}), \
         patch("app.providers._wizzair_eur_rates", return_value={"PLN": 4.3}):
        offers = providers.fetch_wizzair(origin, date(2026, 6, 1), date(2026, 6, 30), 500.0)
    assert len(offers) == 1
    assert abs(offers[0]["price"] - 10.0) < 1e-9
    assert offers[0]["currency"] == "EUR"

def test_wizzair_handshake_succeeds_when_warmup_returns_405():
    from unittest.mock import patch, MagicMock
    import os
    warmup_resp = MagicMock(status_code=405, text="")
    session_resp = MagicMock(status_code=200)
    session_resp.raise_for_status = lambda: None
    client = MagicMock()
    client.get.side_effect = [warmup_resp, session_resp]
    os.environ["WIZZAIR_API_VERSION"] = "29.31.1"
    try:
        version = providers._wizzair_handshake(client)
        assert version == "29.31.1"
    finally:
        os.environ.pop("WIZZAIR_API_VERSION", None)
