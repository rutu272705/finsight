import pandas as pd
import pytest
import time
from concurrent.futures import ThreadPoolExecutor

from backend.services import market_data
from backend.utils.errors import InsufficientDataError, NotFoundError, RateLimitError, UpstreamError, ValidationError
from backend.utils.symbols import normalize_symbol


def _frame(n=30):
    idx = pd.date_range("2024-01-01", periods=n, freq="B", tz="America/New_York")
    return pd.DataFrame({"Open": 10.0, "High": 11.0, "Low": 9.0, "Close": [10 + i * 0.1 for i in range(n)],
                         "Volume": 1000, "Dividends": 0.0}, index=idx)


def test_history_is_cleaned_and_cached(live_cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(market_data, "_download", lambda s, p, attempts=2, timeout=10: calls.append(s) or _frame())
    df = market_data.get_history("AAPL", "1mo", live_cfg)
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"] and df.index.tz is None
    market_data.get_history("AAPL", "1mo", live_cfg)
    assert len(calls) == 1  # second call served from cache


def test_concurrent_history_requests_share_one_download(live_cfg, monkeypatch):
    calls = []

    def download(*args, **kwargs):
        calls.append(args[0])
        time.sleep(0.03)
        return _frame()

    monkeypatch.setattr(market_data, "_download", download)
    with ThreadPoolExecutor(max_workers=4) as pool:
        histories = list(pool.map(lambda _: market_data.get_history("AAPL", "1mo", live_cfg), range(4)))
    assert calls == ["AAPL"]
    assert all(len(history) == len(histories[0]) for history in histories)


def test_unknown_ticker_raises_not_found(live_cfg, monkeypatch):
    monkeypatch.setattr(market_data, "_download", lambda *a, **k: pd.DataFrame())
    with pytest.raises(NotFoundError):
        market_data.get_history("ZZZZ", "1mo", live_cfg)


def test_provider_failure_is_not_replaced_by_fake_data(live_cfg, monkeypatch):
    def boom(*a, **k):
        raise UpstreamError("down")
    monkeypatch.setattr(market_data, "_download", boom)
    with pytest.raises(UpstreamError):
        market_data.get_history("AAPL", "1mo", live_cfg)


def test_rate_limit_is_reported(live_cfg, monkeypatch):
    class YFRateLimitError(Exception):
        pass

    class FakeTicker:
        def __init__(self, s): pass
        def history(self, **k): raise YFRateLimitError("Too Many Requests")

    import yfinance
    monkeypatch.setattr(yfinance, "Ticker", FakeTicker)
    with pytest.raises(RateLimitError):
        market_data._download("AAPL", "1mo")


def test_shorter_display_history_can_reuse_training_history():
    history = _frame(300)
    six_months = market_data.slice_history(history, "6mo")
    assert len(six_months) < len(history)
    assert six_months.index[0] >= history.index[-1] - pd.DateOffset(months=6)


def test_quote_math():
    df = pd.DataFrame({"Close": [100.0, 103.0], "Volume": [10, 20]}, index=pd.to_datetime(["2024-01-02", "2024-01-03"]))
    q = market_data.get_quote(df)
    assert q["price"] == 103.0 and q["change"] == 3.0 and q["change_pct"] == 3.0 and q["as_of"] == "2024-01-03"


def test_quote_needs_two_rows():
    with pytest.raises(InsufficientDataError):
        market_data.get_quote(pd.DataFrame({"Close": [1.0], "Volume": [1]}, index=pd.to_datetime(["2024-01-02"])))


def test_period_and_symbol_validation():
    with pytest.raises(ValidationError):
        market_data.validate_period("10y")
    assert normalize_symbol(" tcs.ns ") == "TCS.NS"
    for bad in ["", "A B", "DROP TABLE;", "x" * 40, "../etc"]:
        with pytest.raises(ValidationError):
            normalize_symbol(bad)


def test_demo_mode_is_explicit_and_deterministic(cfg):
    a, b = market_data.get_history("AAPL", "1y", cfg), market_data.get_history("AAPL", "1y", cfg)
    pd.testing.assert_frame_equal(a, b)
    assert market_data.get_profile("AAPL", cfg)["name"] == "Apple Inc."


def test_known_profile_uses_local_directory_without_yahoo_request(live_cfg, monkeypatch):
    import yfinance

    def unexpected_request(*args, **kwargs):
        raise AssertionError("known profile should not issue a Yahoo request")

    monkeypatch.setattr(yfinance, "Ticker", unexpected_request)
    profile = market_data.get_profile("INFY.NS", live_cfg)
    assert profile["name"] == "Infosys Limited"
    assert profile["exchange"] == "NSE"
