"""Produce the live forecast, retraining automatically when no fresh, compatible saved model exists."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from ..config import Config
from ..utils.cache import cache
from ..utils.errors import InsufficientDataError, ModelError
from . import train as trainer
from .features import FEATURE_NAMES, build_features

log = logging.getLogger(__name__)
_MODEL_LOCKS: dict[str, threading.Lock] = {}
_MODEL_LOCKS_GUARD = threading.Lock()
_TRAINING_LOCK = threading.Lock()
DISCLAIMER = ("Experimental model forecast based on historical patterns. It does not guarantee future price "
              "movements and is not financial advice.")
FEATURE_LABELS = {
    "ret_1": "Price movement over the past day",
    "ret_5": "Price movement over the past 5 days",
    "ret_10": "Price movement over the past 10 days",
    "ret_20": "Price movement over the past 20 days",
    "sma5_vs_sma20": "Short-term compared with longer-term price trend",
    "close_vs_sma20": "Price compared with its 20-day average",
    "close_vs_sma50": "Price compared with its 50-day average",
    "volatility_10": "Price swings over the past 10 days",
    "volatility_20": "Price swings over the past 20 days",
    "volume_ratio_20": "Trading activity compared with its 20-day average",
    "volume_chg_1": "Change in trading activity",
    "rsi_14": "Recent buying and selling strength",
    "macd_hist": "Recent change in price momentum",
    "bb_position": "Price position within its recent range",
    "hl_range_5": "Typical daily price range",
    "sent_mean_5": "Average news tone over the past 5 days",
    "sent_count_5": "Number of news items over the past 5 days",
    "sent_available": "Whether news tone was available",
}


def _explain_prediction(pipe, row: pd.DataFrame, label: str, probability: float) -> list[dict]:
    """Rank single-feature changes against training medians for the predicted class."""
    medians = pipe.named_steps["imp"].statistics_
    ranked = []
    for index, feature in enumerate(FEATURE_NAMES):
        changed = row.copy()
        changed.loc[:, feature] = medians[index]
        altered_probability = pipe.predict_proba(changed)[0][list(pipe.classes_).index(label)]
        impact = probability - float(altered_probability)
        if abs(impact) >= 0.005:
            ranked.append({
                "feature": feature,
                "label": FEATURE_LABELS.get(feature, feature),
                "direction": "increased" if impact > 0 else "decreased",
                "impact_pp": round(abs(impact) * 100, 1),
            })
    return sorted(ranked, key=lambda item: item["impact_pp"], reverse=True)[:3]


def _explanation_summary(label: str, horizon_days: int, explanation: list[dict]) -> str:
    outcome = {
        "Upward": "a possible price rise",
        "Stable": "little price change",
        "Downward": "a possible price fall",
    }.get(label, "this price outlook")
    opening = f"FinSight's model leans toward {outcome} over the next {horizon_days} trading days."
    if not explanation:
        return f"{opening} No single input noticeably shifted the estimate, so the model's outlook is based on several small signals together."

    strongest = explanation[0]
    effect = "raised" if strongest["direction"] == "increased" else "lowered"
    sentence = (
        f"When checked on its own, {strongest['label'].lower()} had the biggest effect: it {effect} "
        f"the model's estimate for this outcome by about {strongest['impact_pp']} percentage points."
    )
    if len(explanation) > 1:
        other = explanation[1]
        other_effect = "raised" if other["direction"] == "increased" else "lowered"
        sentence += (
            f" Checked on its own, {other['label'].lower()} {other_effect} it by about "
            f"{other['impact_pp']} percentage points."
        )
    return f"{opening} {sentence} This describes the model's reading of recent patterns, not a guarantee or a news-based conclusion."


def _is_fresh(meta: dict, cfg: Config) -> bool:
    age = datetime.now(timezone.utc) - datetime.fromisoformat(meta["trained_at"])
    return (age < timedelta(days=cfg.MODEL_MAX_AGE_DAYS)
            and meta["horizon_days"] == cfg.FORECAST_HORIZON
            and abs(meta["threshold"] - cfg.TREND_THRESHOLD) < 1e-9
            and bool(meta.get("demo")) == cfg.DEMO_MODE)


def _model_lock(symbol: str) -> threading.Lock:
    with _MODEL_LOCKS_GUARD:
        return _MODEL_LOCKS.setdefault(symbol, threading.Lock())


def get_or_train(symbol: str, train_prices: pd.DataFrame, sentiment_daily, cfg: Config, retrain: bool = False) -> dict:
    with _model_lock(symbol):
        bundle = None
        if not retrain:
            try:
                bundle = trainer.load(symbol, cfg.MODEL_DIR)
            except ModelError as exc:
                log.warning("%s", exc.message)
        if bundle is not None and _is_fresh(bundle["meta"], cfg):
            return bundle

        # Training is serialized within a worker to cap peak memory across different symbols too.
        with _TRAINING_LOCK:
            if not retrain:
                try:
                    bundle = trainer.load(symbol, cfg.MODEL_DIR)
                except ModelError as exc:
                    log.warning("%s", exc.message)
                if bundle is not None and _is_fresh(bundle["meta"], cfg):
                    return bundle
            started = time.monotonic()
            log.info("Model training started for %s (history rows=%d)", symbol, len(train_prices))
            try:
                trainer.train(
                    symbol, train_prices, sentiment_daily, cfg.FORECAST_HORIZON,
                    cfg.TREND_THRESHOLD, cfg.MODEL_DIR, demo=cfg.DEMO_MODE
                )
            except Exception:
                log.exception("Model training failed for %s after %.2fs", symbol, time.monotonic() - started)
                raise
            bundle = trainer.load(symbol, cfg.MODEL_DIR)
            if bundle is None:
                raise ModelError(f"Model training for {symbol} completed without producing a saved model.")
            log.info("Model training completed for %s in %.2fs", symbol, time.monotonic() - started)
            return bundle


def _prediction_cache_key(symbol: str, prices: pd.DataFrame, sentiment_daily, cfg: Config) -> str:
    model_path = Path(cfg.MODEL_DIR) / f"{symbol.replace('^', '_').replace('=', '_')}.joblib"
    try:
        stat = model_path.stat()
        model_version = f"{stat.st_mtime_ns}:{stat.st_size}"
    except OSError:
        model_version = "missing"
    latest = prices.iloc[-1] if not prices.empty else {}
    inputs = {
        "symbol": symbol, "model_dir": cfg.MODEL_DIR, "model_version": model_version,
        "horizon": cfg.FORECAST_HORIZON, "threshold": cfg.TREND_THRESHOLD, "demo": cfg.DEMO_MODE,
        "as_of": prices.index[-1].isoformat() if not prices.empty else None,
        "close": float(latest["Close"]) if not prices.empty else None,
        "sentiment": sentiment_daily,
    }
    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return f"prediction:{digest}"


def predict_latest(symbol: str, train_prices: pd.DataFrame, sentiment_daily, cfg: Config, retrain: bool = False) -> dict:
    cache_key = _prediction_cache_key(symbol, train_prices, sentiment_daily, cfg)
    if not retrain:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
    bundle = get_or_train(symbol, train_prices, sentiment_daily, cfg, retrain)
    meta, pipe = bundle["meta"], bundle["pipeline"]
    feats = build_features(train_prices, sentiment_daily)
    price_cols = [c for c in FEATURE_NAMES if not c.startswith("sent_")]
    usable = feats.dropna(subset=price_cols)
    if usable.empty:
        raise InsufficientDataError("Not enough recent price history to compute model features.")
    row = usable.iloc[[-1]]
    try:
        proba = pipe.predict_proba(row[FEATURE_NAMES])[0]
    except Exception as exc:
        raise ModelError(f"The model could not produce a prediction ({type(exc).__name__}).") from exc
    probs = {c: round(float(p), 4) for c, p in zip(pipe.classes_, proba)}
    for c in ("Downward", "Stable", "Upward"):
        probs.setdefault(c, 0.0)
    label = max(probs, key=probs.get)
    try:
        explanation = _explain_prediction(pipe, row, label, float(probs[label]))
    except Exception as exc:
        raise ModelError(f"The forecast explanation could not be produced ({type(exc).__name__}).") from exc
    explanation_summary = _explanation_summary(label, meta["horizon_days"], explanation)
    result = {
        "symbol": symbol, "label": label, "confidence": probs[label], "probabilities": probs,
        "explanation": explanation, "explanation_summary": explanation_summary,
        "predicted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "as_of_date": usable.index[-1].strftime("%Y-%m-%d"),
        "horizon_days": meta["horizon_days"], "threshold": meta["threshold"],
        "model_name": meta["model_name"], "trained_at": meta["trained_at"],
        "test_metrics": meta["test_metrics"], "baseline": meta["baseline"], "comparison": meta["comparison"],
        "feature_importance": meta["feature_importance"], "backtest": meta["backtest"],
        "train_period": meta["train_period"], "test_period": meta["test_period"],
        "n_train": meta["n_train"], "n_test": meta["n_test"],
        "class_balance_train": meta["class_balance_train"], "sentiment_coverage_pct": meta["sentiment_coverage_pct"],
        "demo": bool(meta.get("demo")), "disclaimer": DISCLAIMER,
        "definition": (f"Upward: return over the next {meta['horizon_days']} sessions above +{meta['threshold']*100:.1f}%; "
                       f"Downward: below -{meta['threshold']*100:.1f}%; otherwise Stable."),
    }
    if not retrain:
        cache.set(cache_key, result, ttl=min(cfg.CACHE_TTL_SECONDS, 60))
    return result
