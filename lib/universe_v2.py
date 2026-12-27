from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np
import pandas as pd
from numba import njit, prange

from lib.dataframes import age_days_frame
from lib.specs import FilterStageSpec, RankFilterSpec, UniverseSpec, ValueFilterSpec
from lib.dataframes import CACHE_ELIGIBILITY_FRAME


@dataclass(frozen=True)
class UniverseV2Result:
    selection_mask: pd.DataFrame
    base_eligible_mask: pd.DataFrame


RankCache = dict[tuple[object, ...], pd.DataFrame]
ENTRY_ELIGIBILITY_FRAME = "__universe_entry_eligible__"


def validate_holding_selection_config(universe: UniverseSpec, weight, backtest: dict) -> None:
    """Keep the optional target holding clock ahead of allocation and execution.

    Also refuses a breach check with execution at the open: its cut follows prices up to the close of the
    row it is applied on.
    """
    if getattr(weight, "breach_weight", None) is not None and (
            "open" in str(backtest.get("price_column", "")).lower()
            or str(backtest.get("engine", "vectorbt")).lower() != "vectorbt"):
        raise ValueError("breach_weight requires engine='vectorbt' and execution at the close, not at the open")
    if universe.holding is None:
        return
    if getattr(weight, "target_average", None) is not None:
        raise ValueError("universe.holding cannot be combined with weight target_average")
    if weight.weighting != "fixed" or weight.position_score_feature is not None:
        raise ValueError("universe.holding requires fixed weighting without position_score_feature")
    if weight.fixed_weight is None or not np.isfinite(weight.fixed_weight) or weight.fixed_weight == 0:
        raise ValueError("universe.holding requires a finite nonzero fixed_weight")
    frequency = str(weight.rebalance_frequency).strip().lower().replace("-", "_")
    if frequency not in {"every_bar", "change_only"} or weight.gross_exposure_update_frequency:
        raise ValueError("universe.holding requires every_bar/change_only allocation without a separate exposure schedule")
    if backtest.get("numba_futures", {}).get("max_holding_hours") is not None:
        raise ValueError("universe.holding cannot be combined with numba_futures.max_holding_hours")


def holding_selection_start(backtest: dict, *, eval_start=None, trim_start_mode=None):
    """Warm indicators on the prefix, but start the target book with the account."""
    start = pd.to_datetime(eval_start, utc=True) if eval_start is not None else None
    mode = backtest.get("trim_start_mode", "none") if trim_start_mode is None else trim_start_mode
    if mode == "timestamp":
        configured = backtest.get("trim_start_timestamp")
        if configured is None:
            raise ValueError("trim_start_mode='timestamp' requires trim_start_timestamp")
        configured = pd.to_datetime(configured, utc=True)
        if pd.isna(configured):
            raise ValueError("Invalid holding trim_start_timestamp")
        start = configured if start is None else max(start, configured)
    return start


def _bucket_for_rank(rank: int, size: int, quantiles: int) -> int:
    if size <= 0:
        raise ValueError("Cross-sectional size must be positive")
    return 1 + (((rank - 1) * quantiles) // size)


def _compare_frame(operator: str, left: pd.DataFrame, right: float) -> pd.DataFrame:
    if operator == "gt":
        return left.gt(right)
    if operator == "ge":
        return left.ge(right)
    if operator == "lt":
        return left.lt(right)
    if operator == "le":
        return left.le(right)
    if operator == "eq":
        return left.eq(right)
    if operator == "ne":
        return left.ne(right)
    raise ValueError(f"Unsupported filter operator: {operator}")


def _effective_universe_spec(spec: UniverseSpec) -> UniverseSpec:
    if int(spec.signal_lag or 0) < 0:
        raise ValueError("signal_lag must be >= 0 for frame_v2 universe")
    effective_rank_filters = tuple(
        RankFilterSpec(
            feature_column=item.feature_column,
            mode=item.mode,
            lag=int(item.lag or 0) + int(spec.signal_lag or 0),
            top_n=item.top_n,
            quantiles=item.quantiles,
            bucket_values=item.bucket_values,
            ascending=item.ascending,
            scope=item.scope,
        )
        for item in spec.rank_filters
    )
    effective_filter_stages = tuple(
        FilterStageSpec(
            mode=item.mode,
            filters=tuple(
                RankFilterSpec(
                    feature_column=rank_filter.feature_column,
                    mode=rank_filter.mode,
                    lag=int(rank_filter.lag or 0) + int(spec.signal_lag or 0),
                    top_n=rank_filter.top_n,
                    quantiles=rank_filter.quantiles,
                    bucket_values=rank_filter.bucket_values,
                    ascending=rank_filter.ascending,
                    scope=rank_filter.scope,
                )
                for rank_filter in item.filters
            ),
        )
        for item in spec.filter_stages
    )
    if not effective_filter_stages and effective_rank_filters:
        effective_filter_stages = (
            FilterStageSpec(
                mode="sequential",
                filters=effective_rank_filters,
            ),
        )
    return UniverseSpec(
        feature_column=spec.feature_column,
        sort_column=spec.sort_column,
        lag=int(spec.lag or 0) + int(spec.signal_lag or 0),
        signal_lag=spec.signal_lag,
        start_min_cross_section_size=spec.start_min_cross_section_size,
        mode=spec.mode,
        top_n=spec.top_n,
        quantiles=spec.quantiles,
        bucket_values=spec.bucket_values,
        ascending=spec.ascending,
        scope=spec.scope,
        exclude_warnings=spec.exclude_warnings,
        min_age_days=spec.min_age_days,
        allowed_markets=spec.allowed_markets,
        excluded_markets=spec.excluded_markets,
        value_filters=tuple(
            ValueFilterSpec(
                feature_column=item.feature_column,
                operator=item.operator,
                value=item.value,
                lag=int(item.lag or 0) + int(spec.signal_lag or 0),
            )
            for item in spec.value_filters
        ),
        rank_filters=effective_rank_filters,
        filter_stages=effective_filter_stages,
        name=spec.name,
        holding=(replace(spec.holding, exit_lag=spec.holding.exit_lag + int(spec.signal_lag or 0))
                 if spec.holding is not None else None),
    )


def _shift_frame(frame: pd.DataFrame, lag: int) -> pd.DataFrame:
    if lag <= 0:
        return frame.copy()
    # Use calendar-row shift semantics.
    # If the immediately prior bar is missing, the lagged value should remain NaN
    # instead of skipping backward to the last valid observation.
    return frame.shift(lag).reindex(index=frame.index, columns=frame.columns).sort_index(axis=1)


def _allowed_market_mask(columns: pd.Index, spec: UniverseSpec) -> pd.Series:
    mask = pd.Series(True, index=columns)
    if spec.allowed_markets:
        mask &= columns.to_series().isin(set(spec.allowed_markets))
    if spec.excluded_markets:
        mask &= ~columns.to_series().isin(set(spec.excluded_markets))
    return mask


def _rank_filter_signature(rank_filter: RankFilterSpec, *, include_cutoff: bool) -> tuple[object, ...]:
    signature: list[object] = [
        rank_filter.feature_column,
        rank_filter.mode,
        int(rank_filter.lag or 0),
        bool(rank_filter.ascending),
        rank_filter.scope or "filtered",
    ]
    if include_cutoff:
        signature.extend(
            [
                rank_filter.top_n,
                rank_filter.quantiles,
                tuple(rank_filter.bucket_values),
            ]
        )
    return tuple(signature)


def _value_filter_signature(value_filter: ValueFilterSpec) -> tuple[object, ...]:
    return (
        value_filter.feature_column,
        value_filter.operator,
        float(value_filter.value),
        int(value_filter.lag or 0),
    )


@njit(parallel=True, cache=True, fastmath=False)
def _rank_rows_first_kernel(values: np.ndarray, ascending: bool) -> np.ndarray:
    n_rows, n_cols = values.shape
    out = np.full((n_rows, n_cols), np.nan)
    for row in prange(n_rows):
        columns = np.empty(n_cols, dtype=np.int64)
        count = 0
        for col in range(n_cols):
            if not np.isnan(values[row, col]):
                columns[count] = col
                count += 1
        if count == 0:
            continue
        keys = np.empty(count)
        for k in range(count):
            value = values[row, columns[k]]
            keys[k] = value if ascending else -value
        # Stable sort: equal values keep column order, as pandas method="first".
        order = np.argsort(keys, kind="mergesort")
        for k in range(count):
            out[row, columns[order[k]]] = k + 1.0
    return out


def rank_rows_first(frame: pd.DataFrame, *, ascending: bool) -> pd.DataFrame:
    """Row-wise rank equal to frame.rank(axis=1, method="first", ascending=...).

    NaN stays NaN; ties rank by column order in both directions.
    """
    if frame.shape[1] == 0 or not all(pd.api.types.is_numeric_dtype(dtype) for dtype in frame.dtypes):
        return frame.rank(axis=1, method="first", ascending=ascending)
    values = np.ascontiguousarray(frame.to_numpy(dtype=np.float64, na_value=np.nan))
    ranks = _rank_rows_first_kernel(values, bool(ascending))
    return pd.DataFrame(ranks, index=frame.index, columns=frame.columns)


def _rank_frame(
    scoped: pd.DataFrame,
    *,
    ascending: bool,
    rank_cache: RankCache | None,
    cache_key: tuple[object, ...] | None,
) -> pd.DataFrame:
    if rank_cache is not None and cache_key is not None:
        cached = rank_cache.get(cache_key)
        if cached is not None:
            return _unpack_ranks(cached)
    ranks = rank_rows_first(scoped, ascending=ascending)
    if rank_cache is not None and cache_key is not None:
        rank_cache[cache_key] = _pack_ranks(ranks)
    return ranks


def _pack_ranks(ranks: pd.DataFrame) -> pd.DataFrame:
    """Ranks are whole numbers from 1, so int16 (0 = missing) keeps them exactly in a quarter of the memory."""
    if ranks.shape[1] > np.iinfo(np.int16).max:
        return ranks
    return pd.DataFrame(np.nan_to_num(ranks.to_numpy(dtype=float), nan=0.0).astype(np.int16),
                        index=ranks.index, columns=ranks.columns)


def _unpack_ranks(cached: pd.DataFrame) -> pd.DataFrame:
    if cached.shape[1] > np.iinfo(np.int16).max:
        return cached
    packed = cached.to_numpy()
    values = packed.astype(float)
    values[packed == 0] = np.nan
    return pd.DataFrame(values, index=cached.index, columns=cached.columns)


def _in_quantile_buckets(ranks: pd.DataFrame, counts: np.ndarray, quantiles: int, bucket_values) -> pd.DataFrame:
    """Whether each rank falls into one of the 1-based quantile buckets of its row (missing: no)."""
    bucket = ranks.to_numpy(dtype=float, copy=True)
    bucket -= 1.0
    bucket *= float(quantiles)
    with np.errstate(divide="ignore", invalid="ignore"):
        bucket /= counts[:, None]
    np.floor(bucket, out=bucket)
    bucket += 1.0
    selected = np.zeros(bucket.shape, dtype=bool)
    for value in bucket_values:
        selected |= bucket == float(value)
    return pd.DataFrame(selected, index=ranks.index, columns=ranks.columns)


def _apply_rank_filter(
    candidates: pd.DataFrame,
    base: pd.DataFrame,
    feature_frame: pd.DataFrame,
    rank_filter: RankFilterSpec,
    *,
    rank_cache: RankCache | None = None,
    rank_cache_namespace: tuple[object, ...] | None = None,
    candidates_key: tuple[object, ...] | None = None,
    base_key: tuple[object, ...] | None = None,
) -> pd.DataFrame:
    # Only read below, so an unlagged feature needs no copy.
    values = feature_frame if rank_filter.lag <= 0 else _shift_frame(feature_frame, rank_filter.lag)
    scope = (rank_filter.scope or "filtered").lower()
    if scope in {"filtered", "candidates"}:
        scoped = values.where(candidates)
        scoped_key = candidates_key
    elif scope in {"global", "base"}:
        scoped = values.where(base)
        scoped_key = base_key
    else:
        raise ValueError(f"Unsupported rank filter scope: {rank_filter.scope}")
    del values
    cache_key = None
    if rank_cache_namespace is not None and scoped_key is not None:
        cache_key = (
            *rank_cache_namespace,
            "rank_filter",
            _rank_filter_signature(rank_filter, include_cutoff=False),
            scoped_key,
        )
    ranks = _rank_frame(
        scoped,
        ascending=rank_filter.ascending,
        rank_cache=rank_cache,
        cache_key=cache_key,
    )
    if rank_filter.mode == "top_n":
        selected = ranks.le(float(rank_filter.top_n)).fillna(False)
        return candidates & selected
    if rank_filter.mode == "quantile":
        counts = scoped.notna().sum(axis=1).to_numpy(dtype=float)
        del scoped
        return candidates & _in_quantile_buckets(ranks, counts, rank_filter.quantiles, rank_filter.bucket_values)
    raise ValueError(f"Unsupported rank filter mode: {rank_filter.mode}")


def _apply_final_selection(
    candidates: pd.DataFrame,
    base: pd.DataFrame,
    sort_frame: pd.DataFrame,
    spec: UniverseSpec,
    *,
    rank_cache: RankCache | None = None,
    rank_cache_namespace: tuple[object, ...] | None = None,
    candidates_key: tuple[object, ...] | None = None,
    base_key: tuple[object, ...] | None = None,
) -> pd.DataFrame:
    if spec.mode == "all":
        return candidates
    scope = (spec.scope or "filtered").lower()
    if scope in {"filtered", "candidates"}:
        scoped = sort_frame.where(candidates)
        scoped_key = candidates_key
    elif scope in {"global", "base"}:
        scoped = sort_frame.where(base)
        scoped_key = base_key
    else:
        raise ValueError(f"Unsupported universe scope: {spec.scope}")
    cache_key = None
    if rank_cache_namespace is not None and scoped_key is not None:
        cache_key = (
            *rank_cache_namespace,
            "final_selection",
            spec.sort_column or spec.feature_column,
            int(spec.lag or 0),
            scope,
            bool(spec.ascending),
            scoped_key,
        )
    ranks = _rank_frame(
        scoped,
        ascending=spec.ascending,
        rank_cache=rank_cache,
        cache_key=cache_key,
    )
    if spec.mode == "top_n":
        selected = ranks.le(float(spec.top_n)).fillna(False)
        return candidates & selected
    if spec.mode == "quantile":
        counts = scoped.notna().sum(axis=1).to_numpy(dtype=float)
        del scoped
        return candidates & _in_quantile_buckets(ranks, counts, spec.quantiles, spec.bucket_values)
    raise ValueError(f"Unsupported universe mode: {spec.mode}")


def _apply_filter_stage(
    candidates: pd.DataFrame,
    candidates_key: tuple[object, ...],
    base: pd.DataFrame,
    base_key: tuple[object, ...],
    feature_frames: dict[str, pd.DataFrame],
    stage: FilterStageSpec,
    *,
    rank_cache: RankCache | None = None,
    rank_cache_namespace: tuple[object, ...] | None = None,
) -> tuple[pd.DataFrame, tuple[object, ...]]:
    mode = (stage.mode or "sequential").lower()
    if mode == "sequential":
        result = candidates
        result_key = candidates_key
        for rank_filter in stage.filters:
            if rank_filter.feature_column not in feature_frames:
                raise ValueError(f"Missing rank filter feature for frame_v2 universe: {rank_filter.feature_column}")
            result = _apply_rank_filter(
                result,
                base,
                feature_frames[rank_filter.feature_column],
                rank_filter,
                rank_cache=rank_cache,
                rank_cache_namespace=rank_cache_namespace,
                candidates_key=result_key,
                base_key=base_key,
            )
            result_key = (
                "rank_filter",
                result_key,
                _rank_filter_signature(rank_filter, include_cutoff=True),
            )
        return result, result_key
    if mode == "and":
        frozen = candidates.copy()
        frozen_key = candidates_key
        result = frozen.copy()
        filter_keys: list[tuple[object, ...]] = []
        for rank_filter in stage.filters:
            if rank_filter.feature_column not in feature_frames:
                raise ValueError(f"Missing rank filter feature for frame_v2 universe: {rank_filter.feature_column}")
            selected = _apply_rank_filter(
                frozen,
                base,
                feature_frames[rank_filter.feature_column],
                rank_filter,
                rank_cache=rank_cache,
                rank_cache_namespace=rank_cache_namespace,
                candidates_key=frozen_key,
                base_key=base_key,
            )
            result &= selected
            filter_keys.append(_rank_filter_signature(rank_filter, include_cutoff=True))
        return result, ("rank_filter_stage_and", frozen_key, tuple(filter_keys))
    raise ValueError(f"Unsupported filter stage mode: {stage.mode}")


def _holding_selection_frame(candidates, eligible, scores, exits, spec, selection_start):
    """Select targets causally; no fill/account state and no persistent candidate queue."""
    index, columns = scores.index, scores.columns
    if not isinstance(index, pd.DatetimeIndex) or not index.is_unique or not index.is_monotonic_increasing or index.hasnans:
        raise ValueError("universe.holding requires ordered unique datetime rows")
    if not columns.is_unique:
        raise ValueError("universe.holding requires unique market columns")

    def aligned_values(frame, dtype):
        if not frame.index.equals(index) or not frame.columns.equals(columns):
            frame = frame.reindex(index=index, columns=columns)
        return frame.to_numpy(dtype=dtype, copy=False, na_value=False if dtype is bool else np.nan)

    values = scores.to_numpy(dtype=float)
    exit_values = aligned_values(exits, float)
    candidate_values = aligned_values(candidates, bool)
    eligible_values = aligned_values(eligible, bool)
    names = columns.astype(str).to_numpy()
    if len(set(names)) != len(names):
        raise ValueError("universe.holding requires unique string market identifiers")
    start = 0
    if selection_start is not None:
        stamp = pd.to_datetime(selection_start, utc=True)
        if pd.isna(stamp):
            raise ValueError("Invalid holding selection_start")
        start = int(pd.to_datetime(index, utc=True).searchsorted(stamp))
    result = np.zeros(values.shape, dtype=bool)
    blocked_until = np.zeros(len(columns), dtype=np.int64)
    active: dict[int, int] = {}
    holding = spec.holding
    for row in range(start, len(index)):
        # All exits precede entries, including across different markets.
        for column, entered_at in list(active.items()):
            expired = holding.max_holding_bars is not None and row - entered_at >= holding.max_holding_bars
            value = exit_values[row, column]
            if not expired and eligible_values[row, column] and not np.isfinite(value):
                raise ValueError(f"Missing/nonfinite holding exit signal for {columns[column]} at {index[row]}")
            if expired or not eligible_values[row, column] or value != 0.0:
                del active[column]
                blocked_until[column] = min(row + holding.cooldown_bars + 1, len(index))
        slots = spec.top_n - len(active)
        if slots > 0:
            available = (candidate_values[row] & eligible_values[row] & np.isfinite(values[row])
                         & np.isfinite(exit_values[row]) & (exit_values[row] == 0.0) & (blocked_until <= row))
            if active:
                available[list(active)] = False
            choices = np.flatnonzero(available)
            if len(choices):
                priority = values[row, choices] if spec.ascending else -values[row, choices]
                # Symbol is a deterministic tiebreaker, independent of column order.
                choices = choices[np.lexsort((names[choices], priority))[:slots]]
                active.update((int(column), row) for column in choices)
        if active:
            result[row, list(active)] = True
    return pd.DataFrame(result, index=index, columns=columns)


def build_universe_mask_v2(
    feature_frames: dict[str, pd.DataFrame],
    market_warning_frame: pd.DataFrame,
    spec: UniverseSpec,
    *,
    rank_cache: RankCache | None = None,
    rank_cache_namespace: tuple[object, ...] | None = None,
    selection_start: pd.Timestamp | str | None = None,
) -> UniverseV2Result:
    effective_spec = _effective_universe_spec(spec)
    sort_column = effective_spec.sort_column or effective_spec.feature_column
    if sort_column not in feature_frames:
        raise ValueError(f"Missing sort feature for frame_v2 universe: {sort_column}")
    sort_frame = _shift_frame(feature_frames[sort_column], effective_spec.lag)
    columns = sort_frame.columns
    index = sort_frame.index

    market_mask = _allowed_market_mask(columns, effective_spec)
    market_mask_frame = pd.DataFrame(
        np.broadcast_to(market_mask.to_numpy(dtype=bool), (len(index), len(columns))).copy(),
        index=index,
        columns=columns,
    )
    # Data/lifecycle eligibility is a holding boundary. Entry screens, missing
    # ranks and value filters must not silently liquidate an existing target.
    holding_eligible = market_mask_frame
    base = sort_frame.notna() & market_mask_frame
    if CACHE_ELIGIBILITY_FRAME in feature_frames:
        usage = feature_frames[CACHE_ELIGIBILITY_FRAME].reindex(index=index, columns=columns).eq(True)
        base &= usage
        if effective_spec.holding is not None:
            holding_eligible = holding_eligible & usage
    if effective_spec.holding is not None and ENTRY_ELIGIBILITY_FRAME in feature_frames:
        base &= feature_frames[ENTRY_ELIGIBILITY_FRAME].reindex(index=index, columns=columns).eq(True)

    if effective_spec.exclude_warnings and not market_warning_frame.empty:
        warning_frame = market_warning_frame.reindex(index=index, columns=columns)
        base &= warning_frame.fillna("NONE").eq("NONE")

    if effective_spec.min_age_days is not None:
        if "trade_price" not in feature_frames:
            raise ValueError("trade_price frame is required for min_age_days in frame_v2")
        age_frame = age_days_frame(feature_frames["trade_price"])
        base &= age_frame.ge(float(effective_spec.min_age_days)).fillna(False)

    started = effective_spec.start_min_cross_section_size <= 0
    base_start_key: object = None
    if not started:
        counts = base.sum(axis=1)
        if (counts >= effective_spec.start_min_cross_section_size).any():
            first_start = counts[counts >= effective_spec.start_min_cross_section_size].index[0]
            base.loc[base.index < first_start, :] = False
            started = True
            base_start_key = str(first_start)
        else:
            base.loc[:, :] = False
            base_start_key = "never"

    candidates = base.copy()
    base_key: tuple[object, ...] = (
        "base",
        sort_column,
        int(effective_spec.lag or 0),
        base_start_key,
        bool(effective_spec.exclude_warnings),
        None if effective_spec.min_age_days is None else float(effective_spec.min_age_days),
        tuple(effective_spec.allowed_markets),
        tuple(effective_spec.excluded_markets),
    )
    if effective_spec.holding is not None:
        # Holding entry validation rejects nonfinite filter values; ranks for
        # the old snapshot policy must not be reused for this different mask.
        base_key += ("holding_entry",)
    candidates_key: tuple[object, ...] = ("candidates", base_key)
    for value_filter in effective_spec.value_filters:
        if value_filter.feature_column not in feature_frames:
            raise ValueError(f"Missing value filter feature for frame_v2 universe: {value_filter.feature_column}")
        value_frame = _shift_frame(feature_frames[value_filter.feature_column], value_filter.lag)
        candidates &= _compare_frame(value_filter.operator, value_frame, float(value_filter.value)).fillna(False)
        if effective_spec.holding is not None:
            candidates &= np.isfinite(value_frame)
        candidates_key = ("value_filter", candidates_key, _value_filter_signature(value_filter))

    for stage in effective_spec.filter_stages:
        candidates, candidates_key = _apply_filter_stage(
            candidates,
            candidates_key,
            base,
            base_key,
            feature_frames,
            stage,
            rank_cache=rank_cache,
            rank_cache_namespace=rank_cache_namespace,
        )

    if effective_spec.holding is not None:
        name = effective_spec.holding.exit_feature
        if name not in feature_frames:
            raise ValueError(f"Missing holding exit feature: {name}")
        exits = _shift_frame(feature_frames[name], effective_spec.holding.exit_lag)
        selection = _holding_selection_frame(candidates, holding_eligible, sort_frame, exits,
                                             effective_spec, selection_start)
        return UniverseV2Result(selection_mask=selection, base_eligible_mask=base)

    selection = _apply_final_selection(
        candidates,
        base,
        sort_frame,
        effective_spec,
        rank_cache=rank_cache,
        rank_cache_namespace=rank_cache_namespace,
        candidates_key=candidates_key,
        base_key=base_key,
    )
    return UniverseV2Result(selection_mask=selection, base_eligible_mask=base)
