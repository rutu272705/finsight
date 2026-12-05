import numpy as np
import pandas as pd
import pytest
from concurrent.futures import ThreadPoolExecutor
import time
from types import SimpleNamespace

from backend.ml import train as trainer
from backend.ml.evaluate import evaluate
from backend.ml.features import FEATURE_NAMES
from backend.ml.labels import CLASSES
from backend.ml import predict as ml_predict
from backend.ml.predict import _explain_prediction, _explanation_summary, predict_latest
from backend.utils.errors import InsufficientDataError, ModelError
from tests.conftest import make_prices


def test_evaluate_metrics_known_values():
    y_true = ["Upward", "Upward", "Downward", "Stable", "Stable", "Stable"]
    y_pred = ["Upward", "Stable", "Downward", "Stable", "Stable", "Upward"]
    m = evaluate(y_true, y_pred)
    assert m["accuracy"] == pytest.approx(4 / 6, abs=1e-4)
    assert m["per_class"]["Downward"]["precision"] == 1.0 and m["per_class"]["Downward"]["recall"] == 1.0
    assert m["per_class"]["Upward"]["precision"] == 0.5 and m["per_class"]["Upward"]["recall"] == 0.5
    cm = np.array(m["confusion_matrix"]["matrix"])
    assert m["confusion_matrix"]["labels"] == CLASSES and cm.sum() == 6 and cm[1][1] == 2


def test_training_is_chronological_and_leak_free(tmp_path):
    meta = trainer.train("TEST", make_prices(700, seed=3), [], horizon=5, threshold=0.01, model_dir=str(tmp_path))
    assert meta["train_period"][1] < meta["test_period"][0]            # test strictly after train
    gap_days = np.busday_count(meta["train_period"][1], meta["test_period"][0])
    assert gap_days >= 5                                              # embargo >= horizon
    assert meta["n_train"] > meta["n_test"] > 30
    assert {c["model"] for c in meta["comparison"]} == {"Logistic Regression", "Random Forest", "Gradient Boosting"}
    assert meta["model_name"] in {c["model"] for c in meta["comparison"]}
    for c in meta["comparison"]:
        assert 0 <= c["test"]["accuracy"] <= 1 and "confusion_matrix" in c["test"]
    assert meta["baseline"]["accuracy"] >= 0 and len(meta["backtest"]) == meta["n_test"]
    assert (tmp_path / "TEST.joblib").exists()


def test_insufficient_history_raises(tmp_path):
    with pytest.raises(InsufficientDataError):
        trainer.train("SHORT", make_prices(120), [], 5, 0.01, str(tmp_path))


def test_missing_corrupt_and_incompatible_models(tmp_path):
    assert trainer.load("MISSING", str(tmp_path)) is None

    corrupt_path = tmp_path / "CORRUPT.joblib"
    corrupt_path.write_bytes(b"not a joblib model")
    with pytest.raises(ModelError):
        trainer.load("CORRUPT", str(tmp_path))

    incompatible_path = tmp_path / "OLD.joblib"
    import joblib
    joblib.dump({"pipeline": object(), "feature_names": ["old"], "meta": {}}, incompatible_path)
    with pytest.raises(ModelError):
        trainer.load("OLD", str(tmp_path))


def test_same_symbol_training_is_serialized(cfg, tmp_path, monkeypatch):
    cfg.MODEL_DIR, cfg.DEMO_MODE = str(tmp_path), False
    bundles = {}
    calls = []

    def fake_load(symbol, model_dir):
        return bundles.get(symbol)

    def fake_train(symbol, *args, **kwargs):
        calls.append(symbol)
        time.sleep(0.03)
        bundles[symbol] = {"meta": {
            "trained_at": pd.Timestamp.now(tz="UTC").isoformat(),
            "horizon_days": cfg.FORECAST_HORIZON,
            "threshold": cfg.TREND_THRESHOLD,
            "demo": cfg.DEMO_MODE,
        }}

    monkeypatch.setattr(ml_predict.trainer, "load", fake_load)
    monkeypatch.setattr(ml_predict.trainer, "train", fake_train)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(
            lambda _: ml_predict.get_or_train("LOCKED", pd.DataFrame(), [], cfg),
            range(5),
        ))

    assert calls == ["LOCKED"]
    assert all(result is bundles["LOCKED"] for result in results)


def test_predict_returns_complete_labelled_forecast(cfg, tmp_path):
    cfg.MODEL_DIR = str(tmp_path)
    cfg.DEMO_MODE = False
    p = predict_latest("TEST", make_prices(600, seed=5), [], cfg)
    assert p["label"] in CLASSES
    assert sum(p["probabilities"].values()) == pytest.approx(1.0, abs=1e-2)
    assert p["confidence"] == max(p["probabilities"].values())
    assert p["horizon_days"] == cfg.FORECAST_HORIZON and p["predicted_at"] and p["as_of_date"]
    assert "not financial advice" in p["disclaimer"]
    assert all(
        set(item) == {"feature", "label", "direction", "impact_pp"}
        and item["direction"] in {"increased", "decreased"}
        and item["impact_pp"] >= 0.5
        for item in p["explanation"]
    )
    assert len(p["explanation"]) <= 3
    assert p["explanation_summary"].startswith("FinSight's model leans toward")
    # second call reuses the saved model (same trained_at)
    assert predict_latest("TEST", make_prices(600, seed=5), [], cfg)["trained_at"] == p["trained_at"]
    # A fresh request after clearing process memory still loads the persisted bundle.
    from backend.utils.cache import cache
    cache.clear()
    restarted_cfg = type(cfg)()
    restarted_cfg.MODEL_DIR = str(tmp_path)
    restarted_cfg.DEMO_MODE = False
    loaded = predict_latest("TEST", make_prices(600, seed=5), [], restarted_cfg)
    assert loaded["trained_at"] == p["trained_at"]


def test_explanation_reports_actual_single_feature_effect():
    class ExampleModel:
        classes_ = np.array(CLASSES)
        named_steps = {"imp": SimpleNamespace(statistics_=np.zeros(len(FEATURE_NAMES)))}

        def predict_proba(self, row):
            up = 0.3 + 0.1 * row["ret_1"].iloc[0]
            return np.array([[(1 - up) / 2, (1 - up) / 2, up]])

    row = pd.DataFrame([{**dict.fromkeys(FEATURE_NAMES, 0.0), "ret_1": 1.0}])
    explanation = _explain_prediction(ExampleModel(), row, "Upward", 0.4)

    assert explanation == [{
        "feature": "ret_1",
        "label": "Price movement over the past day",
        "direction": "increased",
        "impact_pp": 10.0,
    }]
    summary = _explanation_summary("Upward", 5, explanation)
    assert summary.startswith("FinSight's model leans toward a possible price rise over the next 5 trading days.")
    assert "raised the model's estimate for this outcome by about 10.0 percentage points" in summary
    assert "not a guarantee or a news-based conclusion" in summary


def test_explanation_summary_is_clear_when_no_signal_stands_out():
    summary = _explanation_summary("Stable", 5, [])
    assert "leans toward little price change over the next 5 trading days" in summary
    assert "No single input noticeably shifted the estimate" in summary


def test_prediction_changes_model_when_threshold_config_changes(cfg, tmp_path):
    cfg.MODEL_DIR, cfg.DEMO_MODE = str(tmp_path), False
    first = predict_latest("TEST", make_prices(600, seed=5), [], cfg)
    cfg.TREND_THRESHOLD = 0.03
    second = predict_latest("TEST", make_prices(600, seed=5), [], cfg)
    assert second["threshold"] == 0.03 and second["trained_at"] >= first["trained_at"]


def test_sentiment_features_used_when_available(tmp_path):
    prices = make_prices(500, seed=1)
    sent = [{"date": d.strftime("%Y-%m-%d"), "score": 0.2, "count": 2} for d in prices.index[-40:]]
    meta = trainer.train("S", prices, sent, 5, 0.01, str(tmp_path))
    assert 0 < meta["sentiment_coverage_pct"] < 20  # honest: only recent rows have news
