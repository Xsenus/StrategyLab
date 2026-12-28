"""Causal, chronologically calibrated binary forecasts for four-hour trades."""

import numpy as np


def _libraries():
    # Import only for the team study. The base research environment stays small.
    try:
        import catboost
        import lightgbm
    except (ImportError, OSError) as exc:
        raise RuntimeError("TEAM_ML_UNAVAILABLE") from exc
    return catboost, lightgbm


def _train(libs, x, y, future, seed):
    """All learning, including histogram bins, is restricted to the fit slice."""
    cat, light = libs
    classifier = cat.CatBoostClassifier(
        loss_function="Logloss",
        iterations=48,
        depth=4,
        learning_rate=0.06,
        l2_leaf_reg=5.0,
        task_type="CPU",
        thread_count=1,
        has_time=True,
        random_seed=seed,
        allow_writing_files=False,
        verbose=False,
    )
    classifier.fit(x, y)
    scores = classifier.predict_proba(future, thread_count=1)[:, 1]
    params = dict(
        objective="binary",
        device_type="cpu",
        num_threads=1,
        deterministic=True,
        force_col_wise=True,
        seed=seed,
        learning_rate=0.06,
        max_depth=4,
        num_leaves=12,
        min_data_in_leaf=10,
        lambda_l2=5.0,
        verbosity=-1,
    )
    model = light.train(params, light.Dataset(x, label=y), num_boost_round=48)
    return dict(cat=scores, light=model.predict(future, num_threads=1))


def _prior(labels):
    return (float(labels.sum()) + 1.0) / (len(labels) + 2)


def _sigmoid(values):
    return 1.0 / (1.0 + np.exp(-np.clip(values, -35.0, 35.0)))


def _calibrate(raw, labels, count):
    """Fit a ridge-regularized sigmoid on a disjoint trailing calibration set."""
    raw = np.asarray(raw, dtype=np.float64)
    n = len(labels)
    if raw.shape != (n + count,) or not ((raw >= 0) & (raw <= 1)).all():
        raise ValueError("TEAM_ML_PROBABILITY")
    p = np.clip(raw, 1e-6, 1 - 1e-6)
    logits = np.log(p / (1 - p))

    def flat(reason):
        rate = _prior(labels)
        return np.full(count, rate), dict(method=reason, probability=rate)

    if labels.min() == labels.max():
        return flat("single_class")
    if np.ptp(logits[:n]) < 1e-12:
        return flat("constant_score")
    # The intercept and slope shrink towards the identity map on log odds.
    design = np.column_stack((np.ones(n), logits[:n]))
    identity = np.array([0.0, 1.0])
    coef = identity.copy()
    for _ in range(32):
        estimated = _sigmoid(design @ coef)
        grad = design.T @ (estimated - labels) + 2 * (coef - identity)
        weights = estimated * (1 - estimated)
        hessian = (design.T * weights) @ design + 2 * np.eye(2)
        step = np.linalg.solve(hessian, grad)
        size = float(np.max(np.abs(step)))
        if size < 1e-10:
            break
        coef -= step / max(1.0, size)
    if coef[1] <= 0:
        return flat("nonpositive_slope")
    output = _sigmoid(coef[0] + coef[1] * logits[n:])
    return output, dict(
        method="sigmoid", intercept=float(coef[0]), slope=float(coef[1])
    )


def predict(x, y, first: int, block: int = 180, seed: int = 1729) -> dict:
    """Estimate P(net > 0) in expanding walk-forward folds, with two purges.

    Rows are consecutive four-hour decision instants. A label for row j becomes
    observable after decision j+1, so decision i can use at most labels[:i-1].
    Boundaries are zero-based, stop-exclusive. The first rows contain NaN.
    """
    x, y = np.asarray(x), np.asarray(y)
    if (
        x.ndim != 2
        or x.shape[1] == 0
        or x.dtype.kind not in "uif"
        or not np.isfinite(x).all()
        or y.shape != (len(x),)
        or y.dtype.kind not in "buif"
        or not ((y == 0) | (y == 1)).all()
    ):
        raise ValueError("TEAM_ML_INPUT")
    if (
        any(type(v) is not int for v in (first, block, seed))
        or not 48 <= first < len(x)
        or block < 1
        or not 0 <= seed < 2**31
    ):
        raise ValueError("TEAM_ML_WINDOW")
    with np.errstate(over="ignore"):
        x = np.ascontiguousarray(x, dtype=np.float32)
    if not np.isfinite(x).all():
        raise ValueError("TEAM_ML_INPUT")
    y = np.ascontiguousarray(y, dtype=np.int32)
    libs = _libraries()
    versions = dict(catboost=libs[0].__version__, lightgbm=libs[1].__version__)
    forecasts = {name: np.full(len(x), np.nan) for name in ("cat", "light")}
    folds = []
    for start in range(first, len(x), block):
        stop = min(len(x), start + block)
        cal_stop = start - 1
        cal_start = cal_stop - max(12, min(180, cal_stop // 5))
        fit_stop = cal_start - 1
        local_seed = (seed + start) % (2**31 - 1)
        fit_x, fit_y = x[:fit_stop], y[:fit_stop]
        fold = dict(
            start=start,
            stop=stop,
            fitStop=fit_stop,
            calibrationStart=cal_start,
            calibrationStop=cal_stop,
            purged=[fit_stop, cal_stop],
            mode="models",
            seed=local_seed,
            versions=versions,
            calibration={},
        )
        if fit_y.min() == fit_y.max() or not np.any(fit_x != fit_x[0]):
            fold["mode"] = (
                "prior_labels" if fit_y.min() == fit_y.max() else "prior_features"
            )
            known = np.concatenate((fit_y, y[cal_start:cal_stop]))
            fold["probability"] = _prior(known)
            for output in forecasts.values():
                output[start:stop] = fold["probability"]
        else:
            future = np.concatenate((x[cal_start:cal_stop], x[start:stop]))
            raw = _train(libs, fit_x, fit_y, future, local_seed)
            for name, output in forecasts.items():
                output[start:stop], fold["calibration"][name] = _calibrate(
                    raw[name], y[cal_start:cal_stop], stop - start
                )
        folds.append(fold)
    mean = (forecasts["cat"] + forecasts["light"]) * 0.5
    return dict(**forecasts, mean=mean, folds=folds)
