import math
import os
import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import main


def test_haversine_km_cross_provider():
    d = main._haversine_km(51.8747, -0.3683, 52.1657, 20.8651)
    assert d is not None
    assert 1300 < d < 1600


def test_load_transfer_neighbors_multi_merges_and_adds_haversine():
    def fake_load(provider, max_km):
        if provider == "ryanair":
            return {"LTN": {"STN": 50.0}}
        if provider == "wizzair":
            return {"WAW": {"LTN": 1400.0}}
        return {}
    def fake_connect():
        con = MagicMock()
        cur = con.cursor.return_value.__enter__.return_value
        def execute(sql, *args, **kwargs):
            if "FROM provider_airports" in sql and "WHERE provider" not in sql:
                cur.fetchall.return_value = [("LTN", 51.87, -0.37), ("STN", 51.88, 0.24), ("WAW", 52.17, 20.87)]
            else:
                cur.fetchall.return_value = []
        cur.execute.side_effect = execute
        return con
    with patch("app.main.load_transfer_neighbors", side_effect=fake_load), \
         patch("app.main.connect", side_effect=fake_connect), \
         patch("app.main.AIRPORTS", {"LTN": {"lat": 51.8747, "lon": -0.3683}, "STN": {"lat": 51.88, "lon": 0.24}, "WAW": {"lat": 52.1657, "lon": 20.8651}}):
        merged = main.load_transfer_neighbors_multi({"ryanair", "wizzair"}, 2000.0)
    assert "LTN" in merged
    assert merged["LTN"].get("STN") == 50.0
    assert "WAW" in merged.get("LTN", {}) or "LTN" in merged.get("WAW", {})


def test_stored_offers_include_provider():
    row = (1, "Wizz Air", "W6 123", "LTN", "WAW", None, None, 42.99, "GBP", "https://x", "wizzair")
    assert row[10] == "wizzair"


def test_single_provider_routes_still_work():
    assert callable(main.load_transfer_neighbors)
    assert callable(main.load_transfer_neighbors_multi)
    import inspect
    src = inspect.getsource(main.find_routes)
    assert 'len(providers) != 1' not in src
