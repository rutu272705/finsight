"""Orchestration: combines market data, news, NLP and ML into the payloads the API returns."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import pandas as pd

from ..config import Config
from ..database.repository import Repository
from ..ml import predict as ml_predict
from ..nlp import pipeline as nlp
from ..utils.cache import cache
from ..utils.errors import AppError, RateLimitError
from . import market_data, news_service

log = logging.getLogger(__name__)
REFRESH_COOLDOWN_SECONDS = 60


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check_refresh_allowed(symbol: str, refresh: bool) -> bool:
    """Throttle manual refreshes so users cannot burn through API quotas. Returns the effective refresh flag."""
    if not refresh:
        return False
    key = f"refresh:{symbol}"
    last = cache.get(key)
    if last is not None:
        wait = int(REFRESH_COOLDOWN_SECONDS - (time.time() - last))
        raise RateLimitError(f"Data for {symbol} was refreshed moments ago. Try again in {max(wait, 1)} seconds.")
    cache.set(key, time.time(), ttl=REFRESH_COOLDOWN_SECONDS)
    return True


def unavailable(exc: Exception) -> dict:
    msg = exc.message if isinstance(exc, AppError) else "An unexpected error occurred."
    return {"unavailable": True, "reason": msg}


def run_news_analysis(symbol: str, profile: dict, days: int, cfg: Config, repo: Repository, refresh: bool = False) -> dict:
    """Cached wrapper so the dashboard and the news page share one analysis per symbol/window."""
    key = f"analysis:{symbol}:{days}:{cfg.SENTIMENT_BACKEND}:{cfg.DEMO_MODE}"
    if not refresh:
        hit = cache.get(key)
        if hit is not None:
            return hit
    result = _run_news_analysis(symbol, profile, days, cfg, repo, refresh)
    cache.set(key, result, ttl=cfg.CACHE_TTL_SECONDS)
    return result


def _run_news_analysis(symbol: str, profile: dict, days: int, cfg: Config, repo: Repository, refresh: bool = False) -> dict:
    """Fetch -> analyse -> store. Returns {articles, aggregate, topics, providers_used, warnings, demo}."""
    fetched = news_service.fetch_news(symbol, profile["name"], days, cfg, refresh=refresh)
    analyzed = nlp.analyze_articles(fetched["articles"], symbol, profile["name"], cfg)
    if analyzed:
        repo.save_articles(symbol, analyzed, is_demo=fetched["demo"])
    stored = repo.load_articles(symbol, limit=len(analyzed) or 1) if analyzed else []
    by_hash = {a["url"] or a["title"]: a for a in stored}
    for a in analyzed:  # attach database ids so the UI can reopen articles later
        match = by_hash.get(a.get("url") or a["title"])
        if match:
            a["id"] = match["id"]
    return {
        "articles": analyzed,
        "aggregate": nlp.aggregate(analyzed, cfg),
        "topics": nlp.summarize_topics(analyzed),
        "providers_used": fetched["providers_used"],
        "warnings": fetched["warnings"],
        "demo": fetched["demo"],
    }


def stored_sentiment_daily(symbol: str, repo: Repository) -> list[dict]:
    arts = [a for a in repo.load_articles(symbol, limit=500) if a["sentiment"]["label"]]
    return nlp.daily_sentiment(arts, symbol)


def build_prediction(symbol: str, cfg: Config, repo: Repository, retrain: bool = False) -> dict:
    prices = market_data.get_history(symbol, cfg.TRAIN_HISTORY_PERIOD, cfg)
    return _predict_with_prices(symbol, prices, cfg, repo, retrain)


def _predict_with_prices(symbol: str, prices: pd.DataFrame, cfg: Config, repo: Repository,
                         retrain: bool = False) -> dict:
    pred = ml_predict.predict_latest(symbol, prices, stored_sentiment_daily(symbol, repo), cfg, retrain=retrain)
    repo.save_prediction(symbol, pred, is_demo=cfg.DEMO_MODE)
    return pred


def build_dashboard(symbol: str, period: str, days: int, cfg: Config, repo: Repository, refresh: bool = False) -> dict:
    started = time.monotonic()
    market_data.validate_period(period)
    refresh = check_refresh_allowed(symbol, refresh)

    # Prediction needs this range anyway. Derive a shorter chart window from the same
    # response instead of performing another (often rate-limited) Yahoo request.
    training_period = market_data.validate_period(cfg.TRAIN_HISTORY_PERIOD)
    operation_started = time.monotonic()
    log.info("Dashboard market history started for %s (period=%s)", symbol, training_period)
    try:
        training_prices = market_data.get_history(symbol, training_period, cfg, refresh=refresh)
    except Exception:
        log.exception(
            "Dashboard market history failed for %s (period=%s elapsed=%.2fs)",
            symbol, training_period, time.monotonic() - operation_started,
        )
        raise
    log.info(
        "Dashboard market history completed for %s (period=%s rows=%d elapsed=%.2fs)",
        symbol, training_period, len(training_prices), time.monotonic() - operation_started,
    )
    if market_data.PERIOD_ORDER[period] <= market_data.PERIOD_ORDER[training_period]:
        history = market_data.slice_history(training_prices, period)
    else:
        operation_started = time.monotonic()
        log.info("Dashboard display history started for %s (period=%s)", symbol, period)
        history = market_data.get_history(symbol, period, cfg, refresh=refresh)
        log.info(
            "Dashboard display history completed for %s (period=%s rows=%d elapsed=%.2fs)",
            symbol, period, len(history), time.monotonic() - operation_started,
        )
    operation_started = time.monotonic()
    log.info("Dashboard profile started for %s", symbol)
    profile = market_data.get_profile(symbol, cfg)
    log.info("Dashboard profile completed for %s (elapsed=%.2fs)", symbol, time.monotonic() - operation_started)
    quote = market_data.get_quote(history)
    warnings: list[str] = []
    try:
        repo.add_search(symbol, profile["name"])
    except Exception:
        log.exception("Could not save dashboard search for %s", symbol)
        warnings.append("Search history could not be saved.")

    sections: dict[str, dict] = {}
    operation_started = time.monotonic()
    log.info("Dashboard news analysis started for %s", symbol)
    try:
        sections["news"] = run_news_analysis(symbol, profile, days, cfg, repo, refresh=refresh)
        log.info("Dashboard news analysis completed for %s (elapsed=%.2fs)", symbol, time.monotonic() - operation_started)
    except AppError as exc:
        log.warning(
            "News unavailable for %s after %.2fs: %s",
            symbol, time.monotonic() - operation_started, exc.message,
        )
        sections["news"] = unavailable(exc)
    except Exception:  # defensive: sklearn/pandas errors must not blank the dashboard
        log.exception("News analysis crashed for %s after %.2fs", symbol, time.monotonic() - operation_started)
        sections["news"] = {"unavailable": True, "reason": "News analysis is temporarily unavailable."}
    operation_started = time.monotonic()
    log.info("Dashboard prediction started for %s", symbol)
    try:
        sections["prediction"] = _predict_with_prices(symbol, training_prices, cfg, repo)
        log.info("Dashboard prediction completed for %s (elapsed=%.2fs)", symbol, time.monotonic() - operation_started)
    except AppError as exc:
        log.warning(
            "Prediction unavailable for %s after %.2fs: %s",
            symbol, time.monotonic() - operation_started, exc.message,
        )
        sections["prediction"] = unavailable(exc)
    except Exception:
        log.exception("Prediction crashed for %s after %.2fs", symbol, time.monotonic() - operation_started)
        sections["prediction"] = {"unavailable": True, "reason": "The prediction model is temporarily unavailable."}

    news = sections["news"]
    try:
        in_watchlist = repo.in_watchlist(symbol)
    except Exception:
        log.exception("Could not read watchlist status for %s", symbol)
        in_watchlist = None
        warnings.append("Watchlist status could not be loaded.")
    if news.get("unavailable"):
        warnings.append("News analysis is unavailable.")
    if sections["prediction"].get("unavailable"):
        warnings.append("Prediction is unavailable.")
    log.info("Dashboard completed for %s in %.2fs", symbol, time.monotonic() - started)
    return {
        "symbol": symbol, "profile": profile, "quote": quote,
        "in_watchlist": in_watchlist,
        "history": market_data.history_to_records(history), "period": period,
        "news": news, "prediction": sections["prediction"],
        "sentiment_daily": nlp.daily_sentiment(news["articles"], symbol) if not news.get("unavailable") else [],
        "demo": cfg.DEMO_MODE, "last_updated": now_iso(), "warnings": warnings,
    }


def build_analytics(symbol: str, start: str | None, end: str | None, cfg: Config, repo: Repository) -> dict:
    history = market_data.get_history(symbol, "2y", cfg)
    profile = market_data.get_profile(symbol, cfg)
    if not repo.load_articles(symbol, limit=1):
        try:
            run_news_analysis(symbol, profile, 30, cfg, repo)
        except AppError as exc:
            log.info("Analytics proceeding without news: %s", exc.message)
    daily = pd.DataFrame(stored_sentiment_daily(symbol, repo))

    df = pd.DataFrame({"close": history["Close"]})
    df["return_pct"] = df["close"].pct_change() * 100
    if not daily.empty:
        daily["date"] = pd.to_datetime(daily["date"])
        # a session that is not a trading day rolls forward to the next trading day
        daily["date"] = [df.index[min(df.index.searchsorted(d), len(df) - 1)] for d in daily["date"]]
        g = daily.groupby("date").apply(lambda x: pd.Series({"sentiment": (x["score"] * x["count"]).sum() / x["count"].sum(), "articles": x["count"].sum()}), include_groups=False)
        df = df.join(g)
    else:
        df["sentiment"], df["articles"] = float("nan"), float("nan")
    df["next_return_pct"] = df["return_pct"].shift(-1)

    lo = pd.Timestamp(start) if start else (df["sentiment"].first_valid_index() or df.index[-60]) - pd.Timedelta(days=10)
    hi = pd.Timestamp(end) if end else df.index[-1]
    view = df.loc[(df.index >= lo) & (df.index <= hi)]

    paired = view.dropna(subset=["sentiment", "return_pct"])
    result: dict = {"n_paired_days": int(len(paired))}
    for name, col in (("same_session", "return_pct"), ("next_session", "next_return_pct")):
        p = view.dropna(subset=["sentiment", col])
        if len(p) >= 8 and p["sentiment"].nunique() > 1 and p[col].nunique() > 1:
            result[name] = {"r": round(float(p["sentiment"].corr(p[col])), 3), "n": int(len(p))}
        else:
            result[name] = None
    result["note"] = ("Correlation measures co-movement, not cause and effect. Prices can move before articles "
                      "are written, and many factors besides news affect returns. News published after the market "
                      "close is matched to the next trading session. With few days of overlap these figures are unreliable.")
    series = [{
        "date": i.strftime("%Y-%m-%d"), "close": round(float(r.close), 2),
        "return_pct": None if pd.isna(r.return_pct) else round(float(r.return_pct), 3),
        "sentiment": None if pd.isna(r.sentiment) else round(float(r.sentiment), 4),
        "articles": 0 if pd.isna(r.articles) else int(r.articles),
    } for i, r in view.iterrows()]
    pred_hist = repo.prediction_history(symbol, 30)
    return {"symbol": symbol, "profile": profile, "range": [lo.strftime("%Y-%m-%d"), hi.strftime("%Y-%m-%d")],
            "series": series, "correlation": result, "prediction_history": pred_hist,
            "demo": cfg.DEMO_MODE, "last_updated": now_iso()}
