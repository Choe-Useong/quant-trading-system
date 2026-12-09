#!/usr/bin/env python3
"""Walk-forward cross-sectional model on a v2 long panel.

Defaults reproduce the original tool: one fixed model setting per fold, fit on the whole
training window. Optional per-fold tuning splits the training window into an inner train
part and the last --inner-valid-months (with an embargo), tries settings from a search
space (random or TPE, scored by the mean per-timestamp rank IC on the inner validation
part), refits the best (or the top K) on the whole training window and predicts the fold.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesRegressor, HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

MODEL_CHOICES = ["hist_gradient_boosting", "random_forest", "extra_trees", "lightgbm", "catboost", "ridge", "rank_average"]
EARLY_STOPPING_MODELS = ("hist_gradient_boosting", "lightgbm", "catboost")
SEARCH_METRIC = "mean per-timestamp Spearman IC of predictions vs label on the inner validation rows"
INNER_SCORES = ("ic", "topk_spread", "topk_spread_ir", "tail_ic")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Train a walk-forward cross-sectional ML model from a v2 long panel and "
            "export predictions as a wide custom source parquet."
        )
    )
    parser.add_argument("--panel-parquet", required=True, help="Input long panel parquet")
    parser.add_argument("--feature-columns", required=True, help="Comma-separated numeric feature columns")
    parser.add_argument("--label-column", required=True, help="Target label column, e.g. fwd_rank_pct_12")
    parser.add_argument("--score-name", required=True, help="Output score name and parquet stem")
    parser.add_argument("--out-dir", required=True, help="Output directory")
    parser.add_argument(
        "--score-copy-dir",
        default="",
        help="Optional directory to also write only the wide score parquet, e.g. a v2 source cache dir",
    )
    parser.add_argument(
        "--model",
        choices=MODEL_CHOICES,
        default="hist_gradient_boosting",
        help=(
            "Estimator family. ridge: median impute + standardize + Ridge(alpha). rank_average: per timestamp, "
            "average the feature ranks, each signed by its mean rank IC in the training window"
        ),
    )
    parser.add_argument("--model-params-json", default="{}", help="Optional estimator params JSON")
    parser.add_argument(
        "--model-config-json",
        default="",
        help="Optional JSON file with {'model': name, 'params': {...}}; overrides --model and --model-params-json",
    )
    parser.add_argument("--train-months", type=int, default=36, help="Rolling training window in months; 0 means expanding")
    parser.add_argument("--predict-months", type=int, default=3, help="Prediction window length in months")
    parser.add_argument("--step-months", type=int, default=3, help="Fold step length in months")
    parser.add_argument(
        "--embargo-bars",
        type=int,
        default=0,
        help="Number of unique timestamps to exclude before each prediction start",
    )
    parser.add_argument("--min-train-rows", type=int, default=1000, help="Minimum usable train rows per fold")
    parser.add_argument("--min-predict-rows", type=int, default=1, help="Minimum prediction rows per fold")
    parser.add_argument(
        "--min-train-timestamps",
        type=int,
        default=20,
        help="Minimum unique train timestamps per fold",
    )
    parser.add_argument("--min-ic-count", type=int, default=5, help="Minimum cross-section count for timestamp IC")
    parser.add_argument(
        "--train-row-filter",
        choices=["none", "base", "selected"],
        default="base",
        help="Rows eligible for training",
    )
    parser.add_argument(
        "--predict-row-filter",
        choices=["none", "base", "selected"],
        default="base",
        help="Rows eligible for prediction output",
    )
    parser.add_argument("--timestamp-column", default="timestamp", help="Timestamp column name")
    parser.add_argument("--market-column", default="market", help="Market column name")
    parser.add_argument("--start-timestamp", default="", help="Optional earliest prediction timestamp")
    parser.add_argument("--end-timestamp", default="", help="Optional latest source timestamp")
    parser.add_argument("--tail-timestamps", type=int, default=None, help="Optional tail timestamp limit for smoke runs")
    parser.add_argument("--random-state", type=int, default=42, help="Random seed for stochastic estimators")
    parser.add_argument("--n-jobs", type=int, default=-1, help="n_jobs for tree ensembles that support it")
    parser.add_argument(
        "--search-space-json",
        default="",
        help=(
            "Optional per-fold setting search: JSON {'model': optional name, 'fixed': {...}, "
            "'params': {name: domain}} with strategy_search_v2 domains (int/float/categorical)"
        ),
    )
    parser.add_argument("--search-trials", type=int, default=20, help="Settings tried per fold when searching")
    parser.add_argument("--search-sampler", choices=["tpe", "random"], default="tpe", help="Optuna sampler")
    parser.add_argument("--search-startup-trials", type=int, default=10, help="Random trials before TPE starts")
    parser.add_argument("--search-seed", type=int, default=None, help="Search seed (default: --random-state)")
    parser.add_argument(
        "--inner-valid-months",
        type=int,
        default=6,
        help="Months at the end of each training window used to score settings and early stopping",
    )
    parser.add_argument(
        "--inner-embargo-bars",
        type=int,
        default=-1,
        help="Panel timestamps dropped before the inner validation part (-1 = same as --embargo-bars)",
    )
    parser.add_argument(
        "--ensemble-top-k",
        type=int,
        default=1,
        help="Average the predictions of the top K searched settings, each refit on the whole training window",
    )
    parser.add_argument(
        "--early-stopping-rounds",
        type=int,
        default=0,
        help=(
            "hist_gradient_boosting/lightgbm/catboost: stop when the inner validation loss has not improved for this many "
            "iterations, then refit on the whole training window with the best iteration count (0 = off)"
        ),
    )
    parser.add_argument(
        "--inner-score",
        choices=list(INNER_SCORES),
        default="ic",
        help=(
            "Inner validation score used to rank searched settings, computed per timestamp then averaged: "
            "ic = Spearman IC; topk_spread = label mean of the top k minus the bottom k predictions; "
            "topk_spread_ir = mean / std of the per-timestamp topk_spread; tail_ic = Spearman IC on the top "
            "and bottom --inner-score-tail-frac predictions only"
        ),
    )
    parser.add_argument("--inner-score-k", type=int, default=10, help="Markets per side for topk_spread scores")
    parser.add_argument(
        "--inner-score-side",
        choices=["both", "top", "bottom"],
        default="both",
        help="topk scores: both = top k - bottom k, top = top k - all, bottom = all - bottom k",
    )
    parser.add_argument(
        "--inner-score-tail-frac",
        type=float,
        default=0.2,
        help="tail_ic: share of markets taken from each end of the prediction ranking per timestamp",
    )
    return parser


def _parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_json_object(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("--model-params-json must decode to a JSON object")
    return parsed


def _load_model_config(path_value: str) -> tuple[str | None, dict[str, Any]]:
    if not path_value:
        return None, {}
    path = Path(path_value)
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("--model-config-json must decode to a JSON object")
    model_name = payload.get("model")
    if model_name is not None and not isinstance(model_name, str):
        raise ValueError("model config field 'model' must be a string")
    params = payload.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("model config field 'params' must be an object")
    return model_name, params


def _json_default(value: Any) -> Any:
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _build_estimator(model_name: str, params: dict[str, Any], *, random_state: int, n_jobs: int) -> Any:
    if model_name == "hist_gradient_boosting":
        defaults: dict[str, Any] = {
            "max_iter": 200,
            "learning_rate": 0.05,
            "max_leaf_nodes": 31,
            "l2_regularization": 0.0,
            "random_state": random_state,
        }
        defaults.update(params)
        return HistGradientBoostingRegressor(**defaults)
    if model_name == "random_forest":
        defaults = {
            "n_estimators": 300,
            "min_samples_leaf": 10,
            "max_features": 1.0,
            "random_state": random_state,
            "n_jobs": n_jobs,
        }
        defaults.update(params)
        return RandomForestRegressor(**defaults)
    if model_name == "extra_trees":
        defaults = {
            "n_estimators": 300,
            "min_samples_leaf": 10,
            "max_features": 1.0,
            "random_state": random_state,
            "n_jobs": n_jobs,
        }
        defaults.update(params)
        return ExtraTreesRegressor(**defaults)
    if model_name == "lightgbm":
        try:
            from lightgbm import LGBMRegressor
        except ImportError as exc:
            raise ImportError("lightgbm is not installed. Install it with: py -m pip install lightgbm") from exc
        defaults = {
            "n_estimators": 300,
            "learning_rate": 0.03,
            "num_leaves": 31,
            "min_child_samples": 50,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "reg_lambda": 1.0,
            "random_state": random_state,
            "n_jobs": n_jobs,
            "verbosity": -1,
        }
        defaults.update(params)
        return LGBMRegressor(**defaults)
    if model_name == "catboost":
        try:
            from catboost import CatBoostRegressor
        except ImportError as exc:
            raise ImportError("catboost is not installed. Install it with: py -m pip install catboost") from exc
        # CatBoost's own defaults otherwise; no log output and no catboost_info folder.
        defaults = {"random_seed": random_state, "thread_count": n_jobs, "verbose": False,
                    "allow_writing_files": False}
        defaults.update(params)
        return CatBoostRegressor(**defaults)
    if model_name == "ridge":
        defaults = {"alpha": 1.0}
        defaults.update(params)
        return Ridge(**defaults)
    raise ValueError(f"unknown model: {model_name}")


def _build_pipeline(model_name: str, params: dict[str, Any], *, random_state: int, n_jobs: int) -> Pipeline:
    steps: list[tuple[str, Any]] = [("imputer", SimpleImputer(strategy="median"))]
    if model_name == "ridge":
        steps.append(("scaler", StandardScaler()))
    steps.append(("model", _build_estimator(model_name, params, random_state=random_state, n_jobs=n_jobs)))
    return Pipeline(steps=steps)


def _mean_rank_ic(timestamps: pd.Series, x: Any, y: Any, *, min_count: int) -> float:
    """Mean over timestamps of the Spearman correlation between x and y across markets.

    Same rule as prediction_ic_by_timestamp.csv: rows with a missing value are dropped,
    timestamps with fewer than min_count rows are skipped and constant ranks give no IC.
    """
    frame = pd.DataFrame(
        {"t": np.asarray(timestamps), "x": np.asarray(x, dtype=float), "y": np.asarray(y, dtype=float)}
    ).replace([np.inf, -np.inf], np.nan).dropna()
    frame = frame[frame.groupby("t")["x"].transform("size") >= max(int(min_count), 2)]
    if frame.empty:
        return float("nan")
    groups = frame["t"]
    x_rank = frame.groupby("t")["x"].rank(method="average")
    y_rank = frame.groupby("t")["y"].rank(method="average")
    x_dev = x_rank - x_rank.groupby(groups).transform("mean")
    y_dev = y_rank - y_rank.groupby(groups).transform("mean")
    numerator = (x_dev * y_dev).groupby(groups).sum()
    denominator = np.sqrt((x_dev * x_dev).groupby(groups).sum() * (y_dev * y_dev).groupby(groups).sum())
    ic = (numerator / denominator.where(denominator > 0.0)).dropna()
    return float(ic.mean()) if len(ic.index) else float("nan")


def _topk_spreads(timestamps: pd.Series, x: Any, y: Any, *, k: int, side: str) -> pd.Series:
    """Per timestamp: label mean of the k highest predictions minus the k lowest (side both),
    minus the timestamp mean (top) or the timestamp mean minus the k lowest (bottom).

    Rows with a missing value are dropped. Timestamps with fewer than 2k (both) or k rows are
    skipped. Ties in the prediction keep row order (stable sort).
    """
    frame = pd.DataFrame(
        {"t": np.asarray(timestamps), "x": np.asarray(x, dtype=float), "y": np.asarray(y, dtype=float)}
    ).replace([np.inf, -np.inf], np.nan).dropna()
    need = 2 * k if side == "both" else k
    values: dict[Any, float] = {}
    for stamp, group in frame.groupby("t", sort=True):
        if len(group.index) < need:
            continue
        labels = group["y"].to_numpy()[np.argsort(-group["x"].to_numpy(), kind="stable")]
        top, bottom, mean = labels[:k].mean(), labels[-k:].mean(), labels.mean()
        values[stamp] = top - bottom if side == "both" else (top - mean if side == "top" else mean - bottom)
    return pd.Series(values, dtype=float)


def _tail_rank_ic(timestamps: pd.Series, x: Any, y: Any, *, frac: float, min_count: int) -> float:
    """Mean per-timestamp Spearman IC using only the top and bottom frac of predictions.

    Each end keeps ceil(frac * n) rows (stable sort on the prediction); when the ends overlap all
    rows are used. Timestamps whose kept rows are fewer than min_count are skipped.
    """
    frame = pd.DataFrame(
        {"t": np.asarray(timestamps), "x": np.asarray(x, dtype=float), "y": np.asarray(y, dtype=float)}
    ).replace([np.inf, -np.inf], np.nan).dropna()
    keep = []
    for _, group in frame.groupby("t", sort=True):
        n = len(group.index)
        m = int(np.ceil(frac * n))
        order = np.argsort(-group["x"].to_numpy(), kind="stable")
        rows = order if 2 * m >= n else np.concatenate([order[:m], order[-m:]])
        keep.append(group.iloc[np.sort(rows)])
    if not keep:
        return float("nan")
    tails = pd.concat(keep)
    return _mean_rank_ic(tails["t"], tails["x"], tails["y"], min_count=min_count)


def _inner_score(timestamps: pd.Series, x: Any, y: Any, args: argparse.Namespace) -> float:
    """Score of one setting on the inner validation rows (see --inner-score)."""
    name = getattr(args, "inner_score", "ic")
    if name == "ic":
        return _mean_rank_ic(timestamps, x, y, min_count=args.min_ic_count)
    if name == "tail_ic":
        return _tail_rank_ic(timestamps, x, y, frac=args.inner_score_tail_frac, min_count=args.min_ic_count)
    spreads = _topk_spreads(timestamps, x, y, k=args.inner_score_k, side=args.inner_score_side)
    if spreads.empty:
        return float("nan")
    if name == "topk_spread":
        return float(spreads.mean())
    std = float(spreads.std(ddof=1)) if len(spreads.index) > 1 else float("nan")
    return float(spreads.mean() / std) if np.isfinite(std) and std > 0.0 else float("nan")


class RankAverageModel:
    """Baseline: per timestamp, the mean of feature ranks, each feature signed by its training mean rank IC.

    A feature whose training IC is zero or missing is left out. Ranks are percent ranks of
    sign * feature within the timestamp, so missing features are skipped row by row.
    """

    def __init__(self, timestamp_column: str, min_ic_count: int) -> None:
        self.timestamp_column = timestamp_column
        self.min_ic_count = int(min_ic_count)
        self.mean_ic_: dict[str, float] = {}
        self.signs_: dict[str, float] = {}

    def fit(self, rows: pd.DataFrame, features: list[str], label: str) -> RankAverageModel:
        for feature in features:
            ic = _mean_rank_ic(rows[self.timestamp_column], rows[feature], rows[label], min_count=self.min_ic_count)
            self.mean_ic_[feature] = ic
            self.signs_[feature] = float(np.sign(ic)) if np.isfinite(ic) else 0.0
        return self

    def predict(self, rows: pd.DataFrame) -> np.ndarray:
        used = [feature for feature, sign in self.signs_.items() if sign != 0.0]
        if not used:
            return np.full(len(rows.index), np.nan)
        signed = rows[used].mul(pd.Series(self.signs_)[used], axis=1)
        ranks = signed.groupby(rows[self.timestamp_column]).rank(method="average", pct=True)
        return ranks.mean(axis=1, skipna=True).to_numpy(dtype=float)


def _load_search_space(path_value: str) -> dict[str, Any] | None:
    if not path_value:
        return None
    from lib.strategy_search_v2.space import only_keys, validate_domain

    payload = json.loads(Path(path_value).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise TypeError("--search-space-json must decode to a JSON object")
    only_keys(payload, {"model", "fixed", "params"}, "search space")
    model = payload.get("model")
    if model is not None and model not in MODEL_CHOICES:
        raise ValueError(f"search space model must be one of {MODEL_CHOICES}")
    fixed = payload.get("fixed", {})
    params = payload.get("params")
    if not isinstance(fixed, dict):
        raise TypeError("search space 'fixed' must be an object")
    if not isinstance(params, dict) or not params:
        raise ValueError("search space 'params' must be a nonempty object of domains")
    for domain in params.values():
        validate_domain(domain)
    return {"model": model, "fixed": fixed, "params": params}


def _embargo_check(args: argparse.Namespace, inner_embargo: int | None) -> dict[str, Any]:
    """Panel rows needed between the last training row and the prediction start so labels do not overlap."""
    match = re.search(r"_(\d+)$", str(args.label_column))
    panel_summary_path = Path(args.panel_parquet).with_name("summary.json")
    if match is None or not panel_summary_path.exists():
        return {"status": "unknown", "reason": "label horizon or panel summary.json not found"}
    panel_summary = json.loads(panel_summary_path.read_text(encoding="utf-8"))
    step = max(1, int(panel_summary.get("sample_step_bars", 1)))
    label_start = str(panel_summary.get("label_start", "close"))
    horizon = int(match.group(1))
    required = math.ceil((horizon + (1 if label_start == "next_open" else 0)) / step)
    checked = [int(args.embargo_bars)] + ([] if inner_embargo is None else [int(inner_embargo)])
    return {
        "status": "ok" if min(checked) >= required else "short",
        "label_horizon_bars": horizon,
        "label_start": label_start,
        "panel_step_bars": step,
        "required_embargo_rows": required,
        "embargo_bars": int(args.embargo_bars),
        "inner_embargo_bars": inner_embargo,
    }


def _inner_split(
    train_rows: pd.DataFrame,
    timestamps: pd.DatetimeIndex,
    *,
    train_end: pd.Timestamp,
    args: argparse.Namespace,
    inner_embargo: int,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Inner train rows end inner_embargo panel timestamps before the last inner_valid_months of the window."""
    valid_start_idx = int(timestamps.searchsorted(pd.Timestamp(train_end) - pd.DateOffset(months=args.inner_valid_months)))
    valid_start = pd.Timestamp(timestamps[min(valid_start_idx, len(timestamps) - 1)])
    inner_end = pd.Timestamp(timestamps[max(0, valid_start_idx - inner_embargo)])
    stamps = train_rows[args.timestamp_column]
    inner_train = train_rows.loc[stamps < inner_end]
    inner_valid = train_rows.loc[stamps >= valid_start]
    info = {
        "inner_train_end_exclusive": inner_end,
        "inner_valid_start": valid_start,
        "inner_train_rows": len(inner_train.index),
        "inner_train_timestamps": int(inner_train[args.timestamp_column].nunique()),
        "inner_valid_rows": len(inner_valid.index),
        "inner_valid_timestamps": int(inner_valid[args.timestamp_column].nunique()),
    }
    return inner_train, inner_valid, info


def _fit_model(
    model_name: str,
    params: dict[str, Any],
    rows: pd.DataFrame,
    features: list[str],
    args: argparse.Namespace,
    fold_id: int,
    *,
    valid_rows: pd.DataFrame | None = None,
) -> tuple[Any, int | None]:
    """Fitted model and, when valid_rows is given (early stopping), the best iteration count."""
    label = args.label_column
    if model_name == "rank_average":
        return RankAverageModel(args.timestamp_column, args.min_ic_count).fit(rows, features, label), None
    pipeline = _build_pipeline(model_name, params, random_state=args.random_state + fold_id - 1, n_jobs=args.n_jobs)
    if valid_rows is None:
        pipeline.fit(rows[features], rows[label])
        return pipeline, None
    rounds = int(args.early_stopping_rounds)
    imputer, model = pipeline.named_steps["imputer"], pipeline.named_steps["model"]
    x_train = imputer.fit_transform(rows[features])
    x_valid = imputer.transform(valid_rows[features])
    if model_name == "lightgbm":
        import inspect

        from lightgbm import early_stopping

        # lightgbm 4.6+ takes eval_X/eval_y and deprecates eval_set; requirements.txt does not pin a version.
        if "eval_X" in inspect.signature(model.fit).parameters:
            evaluation = {"eval_X": x_valid, "eval_y": valid_rows[label]}
        else:
            evaluation = {"eval_set": [(x_valid, valid_rows[label])]}
        model.fit(x_train, rows[label], **evaluation, callbacks=[early_stopping(rounds, verbose=False)])
        best = int(model.best_iteration_ or model.n_estimators)
    elif model_name == "catboost":
        # use_best_model=False keeps every tree; the refit uses best_iteration + 1 trees.
        model.fit(x_train, rows[label], eval_set=(x_valid, valid_rows[label].to_numpy()),
                  early_stopping_rounds=rounds, use_best_model=False)
        best = int(model.get_best_iteration()) + 1
    else:
        # validation_score_[0] is the score before the first iteration; scores are negative losses.
        model.set_params(early_stopping=True, n_iter_no_change=rounds, scoring="loss")
        model.fit(x_train, rows[label], X_val=x_valid, y_val=valid_rows[label])
        best = max(1, int(np.argmax(model.validation_score_)))
    return pipeline, best


def _predict(
    model: Any,
    rows: pd.DataFrame,
    features: list[str],
    *,
    model_name: str = "",
    best_iteration: int | None = None,
) -> np.ndarray:
    if isinstance(model, RankAverageModel):
        return model.predict(rows)
    if best_iteration is not None and model_name == "catboost":
        x = model.named_steps["imputer"].transform(rows[features])
        return np.asarray(model.named_steps["model"].predict(x, ntree_end=best_iteration), dtype=float)
    if best_iteration is not None and model_name == "hist_gradient_boosting":
        # The early-stopped model keeps the non-improving iterations; score the best one.
        x = model.named_steps["imputer"].transform(rows[features])
        for number, staged in enumerate(model.named_steps["model"].staged_predict(x), start=1):
            if number == best_iteration:
                return np.asarray(staged, dtype=float)
    return model.predict(rows[features])


def _final_params(model_name: str, params: dict[str, Any], best_iteration: int | None) -> dict[str, Any]:
    if best_iteration is None:
        return params
    final = dict(params)
    if model_name == "lightgbm":
        final["n_estimators"] = best_iteration
    elif model_name == "catboost":
        final.pop("n_estimators", None)
        final.pop("num_boost_round", None)
        final.pop("num_trees", None)
        final["iterations"] = best_iteration
    else:
        final.update(max_iter=best_iteration, early_stopping=False)
    return final


def _tune_fold(
    *,
    model_name: str,
    base_params: dict[str, Any],
    space: dict[str, Any] | None,
    inner_train: pd.DataFrame,
    inner_valid: pd.DataFrame,
    features: list[str],
    args: argparse.Namespace,
    fold_id: int,
) -> list[dict[str, Any]]:
    """Inner-validation trials: one per searched setting, or one early-stopping fit of the fixed setting."""
    early_stopping = int(args.early_stopping_rounds) > 0

    def evaluate(params: dict[str, Any]) -> tuple[float, int | None]:
        model, best = _fit_model(model_name, params, inner_train, features, args, fold_id,
                                 valid_rows=inner_valid if early_stopping else None)
        predictions = _predict(model, inner_valid, features, model_name=model_name, best_iteration=best)
        score = _inner_score(inner_valid[args.timestamp_column], predictions, inner_valid[args.label_column], args)
        return score, best

    def record(number: int, params: dict[str, Any], score: float, best: int | None) -> dict[str, Any]:
        row = {"fold_id": fold_id, "trial": number, "params": params, "inner_score": score,
               "best_iteration": best, "state": "complete" if np.isfinite(score) else "fail"}
        if args.inner_score != "ic":
            row["inner_score_name"] = args.inner_score
        return row

    if space is None:
        score, best = evaluate(dict(base_params))
        return [record(0, dict(base_params), score, best)]

    from lib.strategy_search_v2.samplers import load_optuna, make_sampler
    from lib.strategy_search_v2.space import suggest

    optuna = load_optuna()
    seed = args.random_state if args.search_seed is None else args.search_seed
    settings = {"sampler": args.search_sampler, "seed": seed + 1_000_003 * (fold_id - 1),
                "startup_trials": args.search_startup_trials}
    study = optuna.create_study(direction="maximize")
    rows: list[dict[str, Any]] = []
    for number in range(int(args.search_trials)):
        study.sampler = make_sampler(settings, number)
        trial = study.ask()
        params = {**base_params, **space["fixed"]}
        params.update({name: suggest(trial, name, domain) for name, domain in space["params"].items()})
        score, best = evaluate(params)
        if np.isfinite(score):
            study.tell(trial, score)
        else:
            study.tell(trial, state=optuna.trial.TrialState.FAIL)
        rows.append(record(number, params, score, best))
    return rows


def _row_mask(frame: pd.DataFrame, row_filter: str) -> pd.Series:
    if row_filter == "none":
        return pd.Series(True, index=frame.index)
    column = "base_eligible" if row_filter == "base" else row_filter
    if column not in frame.columns:
        raise ValueError(f"row filter '{row_filter}' requires column '{column}' in panel")
    return frame[column].fillna(False).astype(bool)


def _spearman_corr(x: pd.Series, y: pd.Series) -> float:
    work = pd.DataFrame({"x": x, "y": y}).replace([np.inf, -np.inf], np.nan).dropna()
    if len(work.index) < 2:
        return float("nan")
    xr = work["x"].rank(method="average")
    yr = work["y"].rank(method="average")
    value = xr.corr(yr)
    return float(value) if np.isfinite(value) else float("nan")


def _pearson_corr(x: pd.Series, y: pd.Series) -> float:
    work = pd.DataFrame({"x": x, "y": y}).replace([np.inf, -np.inf], np.nan).dropna()
    if len(work.index) < 2:
        return float("nan")
    value = work["x"].corr(work["y"])
    return float(value) if np.isfinite(value) else float("nan")


def _timestamp_ic_rows(
    prediction_long: pd.DataFrame,
    *,
    timestamp_column: str,
    label_column: str,
    prediction_column: str,
    min_ic_count: int,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    grouped = prediction_long.groupby(timestamp_column, sort=True)
    for timestamp, group in grouped:
        valid = group[[prediction_column, label_column]].replace([np.inf, -np.inf], np.nan).dropna()
        count = int(len(valid.index))
        if count < min_ic_count:
            continue
        rows.append(
            {
                timestamp_column: timestamp,
                "count": count,
                "pearson_ic": _pearson_corr(valid[prediction_column], valid[label_column]),
                "spearman_ic": _spearman_corr(valid[prediction_column], valid[label_column]),
            }
        )
    return rows


def _usable_feature_columns(frame: pd.DataFrame, feature_columns: list[str]) -> list[str]:
    usable: list[str] = []
    for column in feature_columns:
        numeric = pd.to_numeric(frame[column], errors="coerce")
        if bool(np.isfinite(numeric.to_numpy(dtype=float)).any()):
            usable.append(column)
    return usable


def _coerce_numeric_columns(frame: pd.DataFrame, columns: list[str]) -> None:
    for column in columns:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")


def _feature_importance_rows(pipeline: Any, feature_columns: list[str], fold_id: int) -> list[dict[str, Any]]:
    if isinstance(pipeline, RankAverageModel):
        return [
            {"fold_id": fold_id, "feature": feature, "importance": pipeline.mean_ic_.get(feature, float("nan"))}
            for feature in feature_columns
        ]
    model = pipeline.named_steps["model"]
    values = getattr(model, "feature_importances_", None)
    if values is None:
        return []
    return [
        {"fold_id": fold_id, "feature": feature, "importance": float(importance)}
        for feature, importance in zip(feature_columns, values)
    ]


def _fold_start_timestamps(
    timestamps: pd.DatetimeIndex,
    *,
    train_months: int,
    predict_months: int,
    step_months: int,
    start_timestamp: str,
) -> list[pd.Timestamp]:
    if len(timestamps) == 0:
        return []
    min_ts = timestamps.min()
    max_ts = timestamps.max()
    if start_timestamp:
        first_target = pd.Timestamp(start_timestamp)
    elif train_months > 0:
        first_target = min_ts + pd.DateOffset(months=train_months)
    else:
        first_target = timestamps[1] if len(timestamps) > 1 else min_ts

    starts: list[pd.Timestamp] = []
    current = pd.Timestamp(first_target)
    while current <= max_ts:
        idx = timestamps.searchsorted(current, side="left")
        if idx >= len(timestamps):
            break
        actual = pd.Timestamp(timestamps[idx])
        if not starts or actual > starts[-1]:
            starts.append(actual)
        current = current + pd.DateOffset(months=step_months)
        if predict_months <= 0 or step_months <= 0:
            break
    return starts


def _load_panel(args: argparse.Namespace, feature_columns: list[str]) -> pd.DataFrame:
    panel = pd.read_parquet(args.panel_parquet)
    required_columns = [args.timestamp_column, args.market_column, args.label_column, *feature_columns]
    missing = [column for column in required_columns if column not in panel.columns]
    if missing:
        raise ValueError(f"panel is missing required columns: {missing}")
    panel = panel.copy()
    panel[args.timestamp_column] = pd.to_datetime(panel[args.timestamp_column], utc=False)
    if args.end_timestamp:
        panel = panel[panel[args.timestamp_column] <= pd.Timestamp(args.end_timestamp)].copy()
    if args.tail_timestamps is not None:
        if args.tail_timestamps <= 0:
            raise ValueError("--tail-timestamps must be positive")
        timestamps = pd.DatetimeIndex(sorted(panel[args.timestamp_column].dropna().unique()))
        keep = set(timestamps[-args.tail_timestamps :])
        panel = panel[panel[args.timestamp_column].isin(keep)].copy()
    panel[args.market_column] = panel[args.market_column].astype(str).str.upper()
    _coerce_numeric_columns(panel, [args.label_column, *feature_columns])
    panel = panel.replace([np.inf, -np.inf], np.nan)
    return panel.sort_values([args.timestamp_column, args.market_column]).reset_index(drop=True)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.train_months < 0:
        raise ValueError("--train-months must be non-negative")
    if args.predict_months <= 0:
        raise ValueError("--predict-months must be positive")
    if args.step_months <= 0:
        raise ValueError("--step-months must be positive")
    if args.embargo_bars < 0:
        raise ValueError("--embargo-bars must be non-negative")

    feature_columns = _parse_csv(args.feature_columns)
    if not feature_columns:
        raise ValueError("--feature-columns must include at least one column")
    config_model_name, config_model_params = _load_model_config(args.model_config_json)
    model_name = config_model_name or args.model
    model_params = config_model_params if config_model_name is not None or args.model_config_json else _parse_json_object(args.model_params_json)
    search_space = _load_search_space(args.search_space_json)
    if search_space is not None and search_space["model"] is not None:
        model_name = search_space["model"]
    tuning = search_space is not None or args.early_stopping_rounds > 0
    inner_embargo = (args.embargo_bars if args.inner_embargo_bars < 0 else args.inner_embargo_bars) if tuning else None
    if search_space is not None and args.search_trials < 1:
        raise ValueError("--search-trials must be positive")
    if search_space is not None and model_name == "rank_average":
        raise ValueError("rank_average has no settings to search")
    if args.ensemble_top_k < 1 or (args.ensemble_top_k > 1 and search_space is None):
        raise ValueError("--ensemble-top-k must be 1 unless --search-space-json is given")
    if args.early_stopping_rounds < 0:
        raise ValueError("--early-stopping-rounds must be non-negative")
    if args.early_stopping_rounds > 0 and model_name not in EARLY_STOPPING_MODELS:
        raise ValueError(f"--early-stopping-rounds supports {list(EARLY_STOPPING_MODELS)}, not {model_name}")
    if args.inner_score_k < 1:
        raise ValueError("--inner-score-k must be positive")
    if not 0.0 < args.inner_score_tail_frac <= 0.5:
        raise ValueError("--inner-score-tail-frac must be in (0, 0.5]")
    if args.inner_score != "ic" and search_space is None:
        raise ValueError("--inner-score only ranks searched settings; give --search-space-json")
    if tuning and args.inner_valid_months < 1:
        raise ValueError("--inner-valid-months must be positive")
    embargo_check = _embargo_check(args, inner_embargo)
    if embargo_check["status"] == "short":
        print(
            f"warning: embargo {embargo_check['embargo_bars']} (inner {inner_embargo}) panel rows is below the "
            f"{embargo_check['required_embargo_rows']} rows needed for {args.label_column} labels to end before "
            "the next window starts"
        )
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    panel = _load_panel(args, feature_columns)
    timestamps = pd.DatetimeIndex(sorted(panel[args.timestamp_column].dropna().unique()))
    fold_starts = _fold_start_timestamps(
        timestamps,
        train_months=args.train_months,
        predict_months=args.predict_months,
        step_months=args.step_months,
        start_timestamp=args.start_timestamp,
    )
    if not fold_starts:
        raise SystemExit("no walk-forward folds were generated")

    train_base_mask = _row_mask(panel, args.train_row_filter) & panel[args.label_column].notna()
    predict_base_mask = _row_mask(panel, args.predict_row_filter)

    prediction_frames: list[pd.DataFrame] = []
    fold_rows: list[dict[str, Any]] = []
    importance_rows: list[dict[str, Any]] = []
    trial_rows: list[dict[str, Any]] = []

    for fold_id, predict_start in enumerate(fold_starts, start=1):
        predict_end = predict_start + pd.DateOffset(months=args.predict_months)
        predict_start_idx = timestamps.searchsorted(predict_start, side="left")
        train_end_idx = max(0, int(predict_start_idx) - int(args.embargo_bars))
        train_end = pd.Timestamp(timestamps[train_end_idx]) if train_end_idx < len(timestamps) else predict_start
        if train_end_idx <= 0:
            train_end = predict_start

        train_mask = panel[args.timestamp_column] < train_end
        if args.train_months > 0:
            train_start = predict_start - pd.DateOffset(months=args.train_months)
            train_mask &= panel[args.timestamp_column] >= train_start
        else:
            train_start = pd.NaT

        predict_mask = (
            (panel[args.timestamp_column] >= predict_start)
            & (panel[args.timestamp_column] < predict_end)
            & predict_base_mask
        )
        train_rows = panel.loc[train_mask & train_base_mask].copy()
        predict_rows = panel.loc[predict_mask].copy()

        usable_features = _usable_feature_columns(train_rows, feature_columns)
        train_valid = train_rows[args.label_column].notna()
        train_rows = train_rows.loc[train_valid].copy()
        train_timestamp_count = int(train_rows[args.timestamp_column].nunique())
        fold_info: dict[str, Any] = {
            "fold_id": fold_id,
            "train_start": train_start,
            "train_end_exclusive": train_end,
            "predict_start": predict_start,
            "predict_end_exclusive": predict_end,
            "usable_features": usable_features,
            "train_rows": int(len(train_rows.index)),
            "train_timestamps": train_timestamp_count,
            "predict_rows": int(len(predict_rows.index)),
            "status": "skipped",
        }

        if len(train_rows.index) < args.min_train_rows:
            fold_info["skip_reason"] = "insufficient_train_rows"
            fold_rows.append(fold_info)
            continue
        if train_timestamp_count < args.min_train_timestamps:
            fold_info["skip_reason"] = "insufficient_train_timestamps"
            fold_rows.append(fold_info)
            continue
        if len(predict_rows.index) < args.min_predict_rows:
            fold_info["skip_reason"] = "insufficient_predict_rows"
            fold_rows.append(fold_info)
            continue
        if not usable_features:
            fold_info["skip_reason"] = "no_usable_features"
            fold_rows.append(fold_info)
            continue

        members: list[tuple[dict[str, Any], int | None]] = [(model_params, None)]
        if tuning:
            inner_train, inner_valid, inner_info = _inner_split(
                train_rows, timestamps, train_end=train_end, args=args, inner_embargo=int(inner_embargo)
            )
            fold_info.update(inner_info)
            if (
                inner_info["inner_train_rows"] < args.min_train_rows
                or inner_info["inner_train_timestamps"] < args.min_train_timestamps
                or inner_info["inner_valid_timestamps"] < 1
            ):
                fold_info["skip_reason"] = "insufficient_inner_rows"
                fold_rows.append(fold_info)
                continue
            trials = _tune_fold(model_name=model_name, base_params=model_params, space=search_space,
                                inner_train=inner_train, inner_valid=inner_valid, features=usable_features,
                                args=args, fold_id=fold_id)
            trial_rows.extend(trials)
            completed = sorted((trial for trial in trials if trial["state"] == "complete"),
                               key=lambda trial: (-trial["inner_score"], trial["trial"]))
            fold_info.update({"search_trials": len(trials), "search_completed": len(completed)})
            if not completed:
                fold_info["skip_reason"] = "no_scored_setting"
                fold_rows.append(fold_info)
                continue
            chosen = completed[: args.ensemble_top_k]
            members = [(trial["params"], trial["best_iteration"]) for trial in chosen]
            fold_info.update({
                "inner_score_best": chosen[0]["inner_score"],
                "chosen_trials": json.dumps([trial["trial"] for trial in chosen]),
                "chosen_params": json.dumps(chosen[0]["params"], sort_keys=True, default=_json_default),
                "best_iteration": chosen[0]["best_iteration"],
            })

        member_predictions: list[np.ndarray] = []
        pipeline = None
        for params, best_iteration in members:
            fitted, _ = _fit_model(model_name, _final_params(model_name, params, best_iteration),
                                   train_rows, usable_features, args, fold_id)
            pipeline = fitted if pipeline is None else pipeline
            member_predictions.append(_predict(fitted, predict_rows, usable_features))
        predictions = member_predictions[0] if len(member_predictions) == 1 else np.mean(member_predictions, axis=0)

        pred_frame = predict_rows[[args.timestamp_column, args.market_column, args.label_column]].copy()
        pred_frame["prediction"] = predictions.astype(float)
        pred_frame["fold_id"] = fold_id
        pred_frame["train_start"] = train_start
        pred_frame["train_end_exclusive"] = train_end
        pred_frame["predict_start"] = predict_start
        pred_frame["predict_end_exclusive"] = predict_end
        prediction_frames.append(pred_frame)

        fold_info.update(
            {
                "status": "ok",
                "prediction_mean": float(np.nanmean(predictions)) if len(predictions) else float("nan"),
                "label_mean": float(pred_frame[args.label_column].mean()),
                "pearson_ic": _pearson_corr(pred_frame["prediction"], pred_frame[args.label_column]),
                "spearman_ic": _spearman_corr(pred_frame["prediction"], pred_frame[args.label_column]),
            }
        )
        fold_rows.append(fold_info)
        importance_rows.extend(_feature_importance_rows(pipeline, usable_features, fold_id))
        print(
            f"[{fold_id}/{len(fold_starts)}] ok "
            f"train={len(train_rows.index)} predict={len(predict_rows.index)} "
            f"features={len(usable_features)}"
        )

    if not prediction_frames:
        raise SystemExit("no predictions were produced")

    prediction_long = pd.concat(prediction_frames, ignore_index=True)
    prediction_long = prediction_long.sort_values(
        ["fold_id", args.timestamp_column, args.market_column],
        kind="stable",
    )
    prediction_long = prediction_long.drop_duplicates(
        subset=[args.timestamp_column, args.market_column],
        keep="first",
    )
    prediction_column = args.score_name
    prediction_long = prediction_long.rename(columns={"prediction": prediction_column})

    score_wide = prediction_long.pivot(
        index=args.timestamp_column,
        columns=args.market_column,
        values=prediction_column,
    ).sort_index().sort_index(axis=1)
    score_wide.index.name = None

    score_path = out_dir / f"{args.score_name}.parquet"
    score_copy_path = Path(args.score_copy_dir) / f"{args.score_name}.parquet" if args.score_copy_dir else None
    long_path = out_dir / "prediction_long.parquet"
    fold_path = out_dir / "fold_summary.csv"
    ic_path = out_dir / "prediction_ic_by_timestamp.csv"
    importance_path = out_dir / "feature_importance_by_fold.csv"
    summary_path = out_dir / "prediction_summary.json"

    score_wide.to_parquet(score_path)
    if score_copy_path is not None:
        score_copy_path.parent.mkdir(parents=True, exist_ok=True)
        score_wide.to_parquet(score_copy_path)
    prediction_long.to_parquet(long_path, index=False)
    fold_summary = pd.DataFrame(fold_rows)
    fold_summary.to_csv(fold_path, index=False, encoding="utf-8-sig")

    ic_rows = _timestamp_ic_rows(
        prediction_long,
        timestamp_column=args.timestamp_column,
        label_column=args.label_column,
        prediction_column=prediction_column,
        min_ic_count=args.min_ic_count,
    )
    ic_frame = pd.DataFrame(ic_rows)
    ic_frame.to_csv(ic_path, index=False, encoding="utf-8-sig")
    if importance_rows:
        pd.DataFrame(importance_rows).to_csv(importance_path, index=False, encoding="utf-8-sig")
    trials_path = out_dir / "search_trials.csv"
    if trial_rows:
        trials_frame = pd.DataFrame(trial_rows)
        trials_frame["params"] = [json.dumps(params, sort_keys=True, default=_json_default) for params in trials_frame["params"]]
        trials_frame.to_csv(trials_path, index=False, encoding="utf-8-sig")

    ok_folds = fold_summary[fold_summary["status"].eq("ok")] if "status" in fold_summary else pd.DataFrame()
    summary = {
        "panel_parquet": str(args.panel_parquet),
        "score_path": str(score_path),
        "score_copy_path": str(score_copy_path) if score_copy_path is not None else "",
        "prediction_long_path": str(long_path),
        "fold_summary_path": str(fold_path),
        "ic_path": str(ic_path),
        "feature_importance_path": str(importance_path) if importance_rows else "",
        "score_name": args.score_name,
        "model": model_name,
        "model_config_json": str(args.model_config_json),
        "model_params": model_params,
        "feature_columns": feature_columns,
        "label_column": args.label_column,
        "train_months": args.train_months,
        "predict_months": args.predict_months,
        "step_months": args.step_months,
        "embargo_bars": args.embargo_bars,
        "train_row_filter": args.train_row_filter,
        "predict_row_filter": args.predict_row_filter,
        "folds_total": int(len(fold_rows)),
        "folds_ok": int(len(ok_folds.index)),
        "predicted_rows": int(len(prediction_long.index)),
        "predicted_timestamps": int(score_wide.shape[0]),
        "predicted_markets": int(score_wide.shape[1]),
        "prediction_start": str(score_wide.index.min()) if len(score_wide.index) else "",
        "prediction_end": str(score_wide.index.max()) if len(score_wide.index) else "",
        "mean_fold_pearson_ic": float(ok_folds["pearson_ic"].mean()) if "pearson_ic" in ok_folds else float("nan"),
        "mean_fold_spearman_ic": float(ok_folds["spearman_ic"].mean()) if "spearman_ic" in ok_folds else float("nan"),
        "mean_timestamp_pearson_ic": float(ic_frame["pearson_ic"].mean()) if "pearson_ic" in ic_frame else float("nan"),
        "mean_timestamp_spearman_ic": float(ic_frame["spearman_ic"].mean()) if "spearman_ic" in ic_frame else float("nan"),
        "embargo_check": embargo_check,
        "tuning": None if not tuning else {
            "search_space_json": str(args.search_space_json),
            "search_space": search_space,
            "sampler": args.search_sampler if search_space is not None else "",
            "startup_trials": args.search_startup_trials if search_space is not None else None,
            "seed": (args.random_state if args.search_seed is None else args.search_seed) if search_space is not None else None,
            "trials_per_fold": args.search_trials if search_space is not None else 1,
            "total_trials": len(trial_rows),
            "completed_trials": sum(row["state"] == "complete" for row in trial_rows),
            "metric": SEARCH_METRIC if args.inner_score == "ic" else f"--inner-score {args.inner_score} on the inner validation rows",
            "inner_valid_months": args.inner_valid_months,
            "inner_embargo_bars": inner_embargo,
            "ensemble_top_k": args.ensemble_top_k,
            "early_stopping_rounds": args.early_stopping_rounds,
            "trials_path": str(trials_path),
            **({} if args.inner_score == "ic" else {"inner_score": {
                "name": args.inner_score,
                "k": args.inner_score_k,
                "side": args.inner_score_side,
                "tail_frac": args.inner_score_tail_frac,
            }}),
        },
    }
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")

    print(f"Wrote score source to {score_path}")
    print(f"Wrote long predictions to {long_path}")
    print(f"Folds ok: {summary['folds_ok']}/{summary['folds_total']}")
    print(f"Rows: {summary['predicted_rows']}")
    print(f"Mean timestamp Spearman IC: {summary['mean_timestamp_spearman_ic']:.6f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
