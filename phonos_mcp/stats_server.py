"""MCP server for statistics with SciPy/NumPy: ``python -m phonos_mcp.stats_server``.

Group comparisons that pick a sound test and report effect sizes with confidence intervals, curve
fitting (dose-response, kinetics, growth), survival curves, meta-analysis, multiple-testing
correction and power.  Numbers go in as lists; nothing is read from disk.
"""

from __future__ import annotations

import math

from .server import (Server, ToolFailure, figure_png, new_figure, numbers, obj, pairs, real, sig, strings,
                     whole)

server = Server("phonos-stats", "1.0", (
    "Statistics with SciPy. Every answer names the test used and reports an effect size with a confidence "
    "interval, not only a p-value. Small samples are flagged: with n < 8 per group a normality check says little."))

VALUES = {"type": "array", "items": {"type": "number"}}
GROUPS = {"type": "object", "description": "{group name: [values]} (two or more groups).",
          "additionalProperties": VALUES}


def _arr(values):
    import numpy as np

    return np.asarray(values, dtype=float)


def _groups(value, *, minimum: int = 2, min_n: int = 2) -> dict:
    if not isinstance(value, dict) or len(value) < minimum:
        raise ToolFailure(f"groups must be an object with at least {minimum} named lists of numbers.")
    out = {}
    for name, items in value.items():
        data = numbers(items, f"group {name}", minimum=min_n)
        out[str(name)] = _arr(data)
    return out


def _ci_mean(x, level: float = 0.95) -> tuple[float, float]:
    from scipy import stats

    mean, sem = x.mean(), stats.sem(x) if len(x) > 1 else float("nan")
    half = stats.t.ppf((1 + level) / 2, len(x) - 1) * sem if len(x) > 1 else float("nan")
    return mean - half, mean + half


def _summary(x) -> dict:
    lo, hi = _ci_mean(x)
    q1, med, q3 = (float(v) for v in __import__("numpy").percentile(x, [25, 50, 75]))
    return {"n": int(len(x)), "mean": sig(x.mean()), "sd": sig(x.std(ddof=1)) if len(x) > 1 else None,
            "ci95_mean": [sig(lo), sig(hi)], "median": sig(med), "iqr": [sig(q1), sig(q3)],
            "min": sig(x.min()), "max": sig(x.max())}


@server.tool("describe", "Summary statistics of one or more samples: n, mean, SD, 95 % CI of the mean, median, IQR, "
             "range, skewness, outliers (1.5 × IQR) and a Shapiro-Wilk normality check.",
             obj({"groups": GROUPS}, ["groups"]), group="basics")
def describe(args: dict) -> dict:
    from scipy import stats

    rows = {}
    for name, x in _groups(args["groups"], minimum=1).items():
        row = _summary(x)
        q1, q3 = row["iqr"]
        fence = 1.5 * (q3 - q1)
        row["outliers"] = [sig(v) for v in x if v < q1 - fence or v > q3 + fence][:20]
        if len(x) >= 3 and x.std() > 0:
            row["skewness"] = sig(stats.skew(x, bias=False)) if len(x) > 2 else None
            p = stats.shapiro(x).pvalue
            row["shapiro_p"] = sig(p)
            row["looks_normal"] = bool(p > 0.05) if len(x) >= 8 else None
        rows[name] = row
    return {"summary": f"{len(rows)} sample(s).", "groups": rows}


@server.tool("compare_groups", "Compare two or more independent groups with the right test: checks normality and equal "
             "variances, then uses Welch t / Student t / Mann-Whitney (two groups) or Welch ANOVA / ANOVA / Kruskal-"
             "Wallis (more), with post-hoc pairwise tests (Holm-adjusted), effect sizes and CIs. paired=true for "
             "before/after data (equal lengths). test overrides the choice.",
             obj({"groups": GROUPS, "paired": {"type": "boolean"},
                  "test": {"type": "string", "enum": ["auto", "welch", "student", "mannwhitney", "anova", "kruskal"]},
                  "alternative": {"type": "string", "enum": ["two-sided", "less", "greater"]}}, ["groups"]),
             group="tests")
def compare_groups(args: dict) -> dict:
    import numpy as np
    from scipy import stats

    groups = _groups(args["groups"], min_n=2 if not args.get("paired") else 3)
    names = list(groups)
    paired = bool(args.get("paired"))
    alt = str(args.get("alternative") or "two-sided")
    choice = str(args.get("test") or "auto")
    notes = []
    if paired and (len(names) != 2 or len({len(g) for g in groups.values()}) != 1):
        raise ToolFailure("paired=true needs exactly two groups of equal length.")
    small = min(len(g) for g in groups.values())
    if small < 5:
        notes.append(f"Smallest group has n={small}: results are fragile, and assumptions cannot be checked.")
    normal = all(len(g) < 8 or g.std() == 0 or stats.shapiro(g).pvalue > 0.05 for g in groups.values())
    equal_var = stats.levene(*groups.values()).pvalue > 0.05 if len(names) > 1 and small >= 3 else True
    if paired:
        diffs = groups[names[1]] - groups[names[0]]
        normal = len(diffs) < 8 or diffs.std() == 0 or stats.shapiro(diffs).pvalue > 0.05
    if choice == "auto":
        if paired:
            choice = "paired_t" if normal else "wilcoxon"
        elif len(names) == 2:
            choice = "welch" if normal else "mannwhitney"
        else:
            choice = "anova" if normal and equal_var else ("welch_anova" if normal else "kruskal")
    out: dict = {"direction": f"effects are '{names[1]}' minus '{names[0]}'" if len(names) == 2 else "",
                 "normal": normal, "equal_variances": bool(equal_var), "groups": {n: _summary(g) for n, g in groups.items()}}
    if len(names) == 2:
        a, b = groups[names[0]], groups[names[1]]
        if paired:
            diff = b - a
            if choice == "wilcoxon":
                res = stats.wilcoxon(diff, alternative=alt)
                name, stat, p = "Wilcoxon signed-rank", res.statistic, res.pvalue
            else:
                res = stats.ttest_rel(b, a, alternative=alt)
                name, stat, p = "paired t-test", res.statistic, res.pvalue
            lo, hi = _ci_mean(diff)
            d = diff.mean() / diff.std(ddof=1) if diff.std(ddof=1) else float("nan")
            out["effect"] = {"mean_difference": sig(diff.mean()), "ci95": [sig(lo), sig(hi)], "cohens_dz": sig(d)}
        elif choice == "mannwhitney":
            res = stats.mannwhitneyu(b, a, alternative=alt)
            name, stat, p = "Mann-Whitney U", res.statistic, res.pvalue
            out["effect"] = {"rank_biserial": sig(2 * res.statistic / (len(a) * len(b)) - 1),
                             "probability_second_greater": sig(res.statistic / (len(a) * len(b)))}
        else:
            equal = choice == "student"
            res = stats.ttest_ind(b, a, equal_var=equal, alternative=alt)
            name, stat, p = ("Student t-test" if equal else "Welch t-test"), res.statistic, res.pvalue
            diff = b.mean() - a.mean()
            ci = res.confidence_interval(0.95)
            pooled = math.sqrt(((len(a) - 1) * a.var(ddof=1) + (len(b) - 1) * b.var(ddof=1)) / (len(a) + len(b) - 2))
            d = diff / pooled if pooled else float("nan")
            hedges = d * (1 - 3 / (4 * (len(a) + len(b)) - 9))
            out["effect"] = {"mean_difference": sig(diff), "ci95": [sig(ci.low), sig(ci.high)],
                             "cohens_d": sig(d), "hedges_g": sig(hedges)}
            if alt != "two-sided":
                notes.append("The CI belongs to the one-sided test (open on one side).")
        out.update({"test": name, "statistic": sig(stat), "p_value": sig(p, 4)})
        summary = f"{name}: p = {sig(p, 3)}; "
        summary += (f"difference {out['effect'].get('mean_difference')}" if "mean_difference" in out["effect"] else
                    f"rank-biserial {out['effect']['rank_biserial']}")
    else:
        data = list(groups.values())
        if choice == "kruskal":
            res = stats.kruskal(*data)
            name, stat, p = "Kruskal-Wallis", res.statistic, res.pvalue
            n = sum(len(g) for g in data)
            out["effect"] = {"epsilon_squared": sig(res.statistic * (n + 1) / (n ** 2 - 1))}
        elif choice == "welch_anova":
            res = stats.alexandergovern(*data)
            name, stat, p = "Alexander-Govern (Welch-type ANOVA)", res.statistic, res.pvalue
        else:
            res = stats.f_oneway(*data)
            name, stat, p = "one-way ANOVA", res.statistic, res.pvalue
            grand = np.concatenate(data)
            ss_between = sum(len(g) * (g.mean() - grand.mean()) ** 2 for g in data)
            ss_total = ((grand - grand.mean()) ** 2).sum()
            out["effect"] = {"eta_squared": sig(ss_between / ss_total) if ss_total else None}
        out.update({"test": name, "statistic": sig(stat), "p_value": sig(p, 4)})
        post = []
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                a, b = groups[names[i]], groups[names[j]]
                pair = (stats.mannwhitneyu(a, b).pvalue if choice == "kruskal" else stats.ttest_ind(a, b, equal_var=False).pvalue)
                post.append({"a": names[i], "b": names[j], "mean_difference": sig(b.mean() - a.mean()), "p_raw": float(pair)})
        for row, adj in zip(post, _adjust([r["p_raw"] for r in post], "holm")):
            row["p_holm"] = sig(adj, 4)
            row["p_raw"] = sig(row["p_raw"], 4)
        out["post_hoc"] = post
        summary = f"{name}: p = {sig(p, 3)} across {len(names)} groups"
    out["notes"] = notes
    out["summary"] = summary + ("." if not notes else ". " + notes[0])
    return out


def _adjust(p: list[float], method: str) -> list[float]:
    import numpy as np

    p = np.asarray(p, dtype=float)
    m = len(p)
    order = np.argsort(p)
    ranked = p[order]
    if method == "bonferroni":
        adj = np.minimum(ranked * m, 1)
    elif method == "holm":
        adj = np.minimum(np.maximum.accumulate((m - np.arange(m)) * ranked), 1)
    elif method in ("bh", "fdr"):
        adj = np.minimum(np.minimum.accumulate((ranked * m / (np.arange(m) + 1))[::-1])[::-1], 1)
    elif method == "by":
        c = (1 / np.arange(1, m + 1)).sum()
        adj = np.minimum(np.minimum.accumulate((ranked * m * c / (np.arange(m) + 1))[::-1])[::-1], 1)
    else:
        raise ToolFailure("method must be bh, by, holm or bonferroni.")
    out = np.empty(m)
    out[order] = adj
    return out.tolist()


@server.tool("adjust_pvalues", "Correct a list of p-values for multiple testing: Benjamini-Hochberg (bh, default FDR), "
             "Benjamini-Yekutieli (by), Holm, Bonferroni. Returns adjusted values and how many pass alpha.",
             obj({"p_values": VALUES, "method": {"type": "string", "enum": ["bh", "by", "holm", "bonferroni"]},
                  "alpha": {"type": "number"}, "labels": {"type": "array", "items": {"type": "string"}}},
                 ["p_values"]), group="tests")
def adjust_pvalues(args: dict) -> dict:
    p = numbers(args["p_values"], "p_values", limit=1_000_000)
    if any(v < 0 or v > 1 for v in p):
        raise ToolFailure("p-values must lie between 0 and 1.")
    method = str(args.get("method") or "bh").lower()
    alpha = real(args.get("alpha"), "alpha", 0.05)
    adjusted = _adjust(p, method)
    labels = list(args.get("labels") or [])
    keep = [i for i, a in enumerate(adjusted) if a <= alpha]
    rows = [{"label": labels[i] if i < len(labels) else i, "p": sig(p[i], 4), "adjusted": sig(adjusted[i], 4)}
            for i in sorted(range(len(p)), key=lambda k: p[k])[:500]]
    return {"summary": f"{len(keep)} of {len(p)} remain significant at {alpha} ({method}).", "rows": rows,
            "significant_count": len(keep)}


@server.tool("correlate", "Correlation of two variables: Pearson, Spearman or Kendall with 95 % CI (Fisher z for "
             "Pearson), p-value and sample size; warns about outliers driving it.",
             obj({"x": VALUES, "y": VALUES, "method": {"type": "string", "enum": ["pearson", "spearman", "kendall"]}},
                 ["x", "y"]), group="tests")
def correlate(args: dict) -> dict:
    from scipy import stats

    x, y = pairs(args["x"], args["y"], minimum=4)
    method = str(args.get("method") or "pearson")
    res = {"pearson": stats.pearsonr, "spearman": stats.spearmanr, "kendall": stats.kendalltau}.get(method)
    if res is None:
        raise ToolFailure("method must be pearson, spearman or kendall.")
    r, p = res(x, y)
    out = {"method": method, "n": len(x), "r": sig(r), "p_value": sig(p, 4), "r_squared": sig(r * r)}
    if method != "kendall" and abs(r) < 1 and len(x) > 3:
        z, se = math.atanh(r), 1 / math.sqrt(len(x) - 3)
        out["ci95"] = [sig(math.tanh(z - 1.96 * se)), sig(math.tanh(z + 1.96 * se))]
    notes = []
    if method == "pearson":
        rho = stats.spearmanr(x, y)[0]
        if abs(rho - r) > 0.2:
            notes.append(f"Spearman ρ = {rho:.2f} differs from r: outliers or a non-linear trend drive the Pearson value.")
    out["notes"] = notes
    out["summary"] = f"{method} r = {out['r']} (n = {len(x)}, p = {out['p_value']})" + (f". {notes[0]}" if notes else ".")
    return out


@server.tool("regress", "Linear regression y ~ x1 + x2 …: coefficients with SE, t, p and 95 % CI, R², adjusted R², "
             "F-test, residual SD and a plain list of problems (leverage points, non-normal residuals). predict_at "
             "returns predictions with intervals for one predictor.",
             obj({"y": VALUES, "x": {"type": "object", "description": "{predictor name: [values]}, or one list.",
                                      "additionalProperties": VALUES},
                  "predict_at": VALUES}, ["y", "x"]), group="models")
def regress(args: dict) -> dict:
    import numpy as np
    from scipy import stats

    y = numbers(args["y"], "y", minimum=4)
    predictors = args["x"] if isinstance(args["x"], dict) else {"x": args["x"]}
    columns = {name: numbers(values, f"x.{name}", minimum=4) for name, values in predictors.items()}
    if any(len(c) != len(y) for c in columns.values()):
        raise ToolFailure("y and every predictor need the same number of values.")
    n, k = len(y), len(columns)
    if n <= k + 1:
        raise ToolFailure(f"{n} observations are too few for {k} predictor(s).")
    design = np.column_stack([np.ones(n)] + [np.asarray(c) for c in columns.values()])
    y_arr = np.asarray(y)
    beta, _res, rank, _sv = np.linalg.lstsq(design, y_arr, rcond=None)
    if rank < design.shape[1]:
        raise ToolFailure("The predictors are linearly dependent (one is a combination of the others).")
    fitted = design @ beta
    resid = y_arr - fitted
    dof = n - k - 1
    sigma2 = float(resid @ resid) / dof
    cov = sigma2 * np.linalg.inv(design.T @ design)
    se = np.sqrt(np.diag(cov))
    t = beta / se
    p = 2 * stats.t.sf(np.abs(t), dof)
    crit = stats.t.ppf(0.975, dof)
    ss_tot = float(((y_arr - y_arr.mean()) ** 2).sum())
    r2 = 1 - float(resid @ resid) / ss_tot if ss_tot else float("nan")
    adj = 1 - (1 - r2) * (n - 1) / dof
    f_stat = (r2 / k) / ((1 - r2) / dof) if r2 < 1 else float("inf")
    names = ["intercept"] + list(columns)
    rows = [{"term": nm, "coef": sig(b), "se": sig(s), "t": sig(tv), "p": sig(pv, 4),
             "ci95": [sig(b - crit * s), sig(b + crit * s)]} for nm, b, s, tv, pv in zip(names, beta, se, t, p)]
    hat = np.einsum("ij,jk,ik->i", design, np.linalg.inv(design.T @ design), design)
    problems = []
    high = [i for i, h in enumerate(hat) if h > 2 * (k + 1) / n]
    if high:
        problems.append(f"High-leverage observations: {high[:8]}.")
    if n >= 8 and stats.shapiro(resid).pvalue < 0.05:
        problems.append("Residuals are not normal (Shapiro p < 0.05): CIs and p-values are approximate.")
    out = {"n": n, "r_squared": sig(r2), "adjusted_r_squared": sig(adj), "f_statistic": sig(f_stat),
           "f_p_value": sig(stats.f.sf(f_stat, k, dof), 4), "residual_sd": sig(math.sqrt(sigma2)), "terms": rows,
           "problems": problems}
    if args.get("predict_at") and k == 1:
        grid = np.asarray(numbers(args["predict_at"], "predict_at"))
        xm = np.asarray(list(columns.values())[0])
        mean_pred = beta[0] + beta[1] * grid
        sxx = ((xm - xm.mean()) ** 2).sum()
        half_mean = crit * math.sqrt(sigma2) * np.sqrt(1 / n + (grid - xm.mean()) ** 2 / sxx)
        half_new = crit * math.sqrt(sigma2) * np.sqrt(1 + 1 / n + (grid - xm.mean()) ** 2 / sxx)
        out["predictions"] = [{"x": sig(g), "mean": sig(m), "ci95_mean": [sig(m - a), sig(m + a)],
                               "prediction_interval95": [sig(m - b), sig(m + b)]}
                              for g, m, a, b in zip(grid, mean_pred, half_mean, half_new)]
        out["extrapolating"] = [sig(g) for g in grid if g < xm.min() or g > xm.max()]
    out["summary"] = (f"R² = {out['r_squared']} (adj. {out['adjusted_r_squared']}), n = {n}; "
                      + ", ".join(f"{r['term']} = {r['coef']} (p = {r['p']})" for r in rows[:4]) + ".")
    return out


def _four_pl(x, bottom, top, ec50, hill):
    import numpy as np

    return bottom + (top - bottom) / (1 + (np.asarray(x) / ec50) ** (-hill))


_MODELS = {
    "4pl": ("bottom + (top - bottom) / (1 + (x / ec50)^-hill)", ["bottom", "top", "ec50", "hill"], _four_pl),
    "hill": ("vmax * x^n / (k^n + x^n)", ["vmax", "k", "n"],
             lambda x, vmax, k, n: vmax * x ** n / (k ** n + x ** n)),
    "michaelis_menten": ("vmax * x / (km + x)", ["vmax", "km"], lambda x, vmax, km: vmax * x / (km + x)),
    "exponential_decay": ("a * exp(-k * x) + c", ["a", "k", "c"],
                          lambda x, a, k, c: a * __import__("numpy").exp(-k * x) + c),
    "exponential_growth": ("a * exp(k * x)", ["a", "k"], lambda x, a, k: a * __import__("numpy").exp(k * x)),
    "logistic": ("L / (1 + exp(-k * (x - x0)))", ["L", "k", "x0"],
                 lambda x, L, k, x0: L / (1 + __import__("numpy").exp(-k * (x - x0)))),
    "linear": ("a * x + b", ["a", "b"], lambda x, a, b: a * x + b),
    "power": ("a * x^b", ["a", "b"], lambda x, a, b: a * x ** b),
    "gaussian": ("a * exp(-(x - mu)^2 / (2 sigma^2))", ["a", "mu", "sigma"],
                 lambda x, a, mu, sigma: a * __import__("numpy").exp(-(x - mu) ** 2 / (2 * sigma ** 2))),
}


def _starts(model: str, x, y) -> list[float]:
    import numpy as np

    lo, hi = float(np.min(y)), float(np.max(y))
    xs = x[x > 0] if (x > 0).any() else x
    mid = float(np.median(xs))
    slope = (y[-1] - y[0]) / ((x[-1] - x[0]) or 1.0)
    return {"4pl": [lo, hi, mid, 1.0], "hill": [hi, mid, 1.0], "michaelis_menten": [hi, mid],
            "exponential_decay": [hi - lo, 1 / (np.ptp(x) or 1), lo], "exponential_growth": [max(lo, 1e-6), 1 / (np.ptp(x) or 1)],
            "logistic": [hi, 4 / (np.ptp(x) or 1), mid], "linear": [slope, float(y[0])], "power": [max(lo, 1e-6), 1.0],
            "gaussian": [hi, float(x[int(np.argmax(y))]), float(np.std(x)) or 1.0]}[model]


@server.tool("fit_curve", "Fit a nonlinear model to (x, y) data: dose-response (4pl: IC50/EC50, Hill slope, plateaus), "
             "hill, michaelis_menten, exponential_decay/growth, logistic, power, gaussian or linear. Parameters come "
             "with 95 % CIs (from the covariance matrix), R², RMSE and a plot. For IC50 data give concentrations in "
             "one unit; log scale is used for the plot when x spans > 2 decades. replicates: pass repeated x values.",
             obj({"model": {"type": "string", "enum": list(_MODELS)}, "x": VALUES, "y": VALUES,
                  "fix": {"type": "object", "description": "Parameters held constant, e.g. {\"bottom\": 0, \"top\": 100}."},
                  "start": {"type": "object", "description": "Starting values by parameter name."},
                  "x_unit": {"type": "string"}, "y_label": {"type": "string"}, "plot": {"type": "boolean"}},
                 ["model", "x", "y"]), group="models")
def fit_curve(args: dict) -> dict:
    import numpy as np
    from scipy import optimize, stats

    model = str(args["model"]).lower()
    if model not in _MODELS:
        raise ToolFailure(f"model must be one of {', '.join(_MODELS)}.")
    formula, names, func = _MODELS[model]
    x, y = pairs(args["x"], args["y"], minimum=len(names) + 1)
    order = np.argsort(x, kind="stable")
    x, y = np.asarray(x)[order], np.asarray(y)[order]
    if model in ("4pl", "hill", "michaelis_menten", "power") and (x < 0).any():
        raise ToolFailure(f"{model} needs x ≥ 0 (concentrations).")
    if model in ("4pl", "hill", "power") and (x == 0).any():
        raise ToolFailure("x contains 0, which cannot be fitted on a ratio scale. Drop the zero-concentration control "
                          "(or use it as bottom/top) and fit again.")
    fixed = {k: float(v) for k, v in (args.get("fix") or {}).items()}
    bad = [k for k in fixed if k not in names]
    if bad:
        raise ToolFailure(f"Unknown parameter(s) in fix: {', '.join(bad)}. This model has {', '.join(names)}.")
    start = dict(zip(names, _starts(model, x, y)))
    start.update({k: float(v) for k, v in (args.get("start") or {}).items() if k in names})
    free = [n for n in names if n not in fixed]
    if len(x) <= len(free):
        raise ToolFailure(f"{len(x)} points cannot fit {len(free)} free parameters; fix some or add data.")

    def wrapped(xv, *values):
        params = {**fixed, **dict(zip(free, values))}
        return func(xv, *[params[n] for n in names])

    p0 = [start[n] for n in free]
    bounds = ([-np.inf] * len(free), [np.inf] * len(free))
    for i, n in enumerate(free):
        if n in ("ec50", "k", "km", "vmax", "n", "hill", "sigma", "L") and model in ("4pl", "hill", "michaelis_menten", "logistic", "gaussian"):
            bounds[0][i] = 1e-12 if n in ("ec50", "km", "sigma") or (n == "k" and model == "hill") else bounds[0][i]
    try:
        with __import__("warnings").catch_warnings():
            __import__("warnings").simplefilter("ignore")
            popt, pcov = optimize.curve_fit(wrapped, x, y, p0=p0, bounds=bounds, maxfev=20000)
    except (RuntimeError, ValueError) as exc:
        raise ToolFailure(f"The fit did not converge ({exc}). Give start values, fix a plateau, or check the data "
                          "cover the transition.") from exc
    dof = max(len(x) - len(free), 1)
    se = np.sqrt(np.diag(pcov)) if np.all(np.isfinite(pcov)) else np.full(len(free), np.nan)
    crit = stats.t.ppf(0.975, dof)
    fitted = wrapped(x, *popt)
    resid = y - fitted
    ss_res, ss_tot = float((resid ** 2).sum()), float(((y - y.mean()) ** 2).sum())
    r2 = 1 - ss_res / ss_tot if ss_tot else float("nan")
    params = [{"name": n, "value": sig(v), "se": sig(s), "ci95": [sig(v - crit * s), sig(v + crit * s)]}
              for n, v, s in zip(free, popt, se)] + [{"name": n, "value": v, "fixed": True} for n, v in fixed.items()]
    notes = []
    if model == "4pl":
        values = dict(zip(free, popt))
        values.update(fixed)
        if not x.min() < values["ec50"] < x.max():
            notes.append("EC50/IC50 lies outside the measured range: it is an extrapolation.")
        span = abs(values["top"] - values["bottom"])
        if (np.abs(y - values["bottom"]).min() > 0.3 * span) or (np.abs(y - values["top"]).min() > 0.3 * span):
            notes.append("One plateau is not covered by the data, so bottom/top (and EC50) are poorly determined; "
                         "consider fixing them.")
        if values["hill"] < 0 and values["top"] > values["bottom"]:
            notes.append("Negative Hill slope with top > bottom: the curve falls with concentration (inhibition).")
    if np.isnan(se).any():
        notes.append("The covariance could not be estimated (parameters are not identifiable from these data).")
    if len(x) < 2 * len(free) + 1:
        notes.append("Few points per parameter: the CIs are optimistic.")
    out = {"model": model, "formula": formula, "n": len(x), "parameters": params, "r_squared": sig(r2),
           "rmse": sig(math.sqrt(ss_res / len(x))), "notes": notes,
           "residuals": [sig(r) for r in resid][:200]}
    key = next((p for p in params if p["name"] in ("ec50", "km", "k") and "ci95" in p), None)
    out["summary"] = f"{model} fit: " + ", ".join(f"{p['name']} = {p['value']}" for p in params[:4]) + \
        f"; R² = {out['r_squared']}" + (f". {notes[0]}" if notes else ".")
    if args.get("plot", True) is not False:
        fig, ax = new_figure()
        ax.scatter(x, y, s=28, color="#2563eb", zorder=3, label="data")
        log = x.min() > 0 and x.max() / x.min() > 100
        grid = np.geomspace(x.min(), x.max(), 300) if log else np.linspace(x.min(), x.max(), 300)
        ax.plot(grid, wrapped(grid, *popt), color="#dc2626", lw=2, label=f"{model} fit")
        if log:
            ax.set_xscale("log")
        ax.set_xlabel(f"x ({args['x_unit']})" if args.get("x_unit") else "x")
        ax.set_ylabel(str(args.get("y_label") or "y"))
        ax.legend(frameon=False)
        ax.set_title(f"R² = {out['r_squared']}" + (f", {key['name']} = {key['value']}" if key else ""), fontsize=10)
        out["_images"] = [figure_png(fig)]
    return out


@server.tool("survival", "Kaplan-Meier survival curves per group with median survival (95 % CI), a log-rank test, and "
             "a plot. times are follow-up times; events are 1 (event happened) or 0 (censored).",
             obj({"groups": {"type": "object", "description": "{group: {\"times\": [...], \"events\": [...]}}",
                             "additionalProperties": {"type": "object"}}, "plot": {"type": "boolean"}}, ["groups"]),
             group="models")
def survival(args: dict) -> dict:
    import numpy as np
    from scipy import stats

    raw = args["groups"]
    if not isinstance(raw, dict) or not raw:
        raise ToolFailure("groups must be {name: {times: [...], events: [...]}}.")
    data = {}
    for name, item in raw.items():
        times = numbers((item or {}).get("times"), f"{name}.times", minimum=2)
        events = numbers((item or {}).get("events"), f"{name}.events", minimum=2)
        if len(times) != len(events):
            raise ToolFailure(f"{name}: times and events differ in length.")
        if any(t < 0 for t in times) or any(e not in (0, 1) for e in events):
            raise ToolFailure(f"{name}: times must be ≥ 0 and events 0 or 1.")
        data[str(name)] = (np.asarray(times), np.asarray(events, dtype=int))

    def kaplan_meier(t, e):
        steps = [(0.0, 1.0, 0.0)]
        s, var_sum = 1.0, 0.0
        for moment in np.unique(t[e == 1]):
            at_risk, died = int((t >= moment).sum()), int(((t == moment) & (e == 1)).sum())
            s *= 1 - died / at_risk
            var_sum += died / (at_risk * (at_risk - died)) if at_risk > died else 0.0  # Greenwood
            se = s * math.sqrt(var_sum)
            steps.append((float(moment), s, se))
        return steps

    rows, curves = {}, {}
    for name, (t, e) in data.items():
        steps = kaplan_meier(t, e)
        curves[name] = steps
        median = next((m for m, s, _ in steps if s <= 0.5), None)
        low = next((m for m, s, se in steps if s - 1.96 * se <= 0.5), None)   # lower limit of the median
        high = next((m for m, s, se in steps if s + 1.96 * se <= 0.5), None)  # upper limit (None: not reached)
        rows[name] = {"n": len(t), "events": int(e.sum()), "censored": int((e == 0).sum()),
                      "median_survival": sig(median), "median_ci95": [sig(low), sig(high)],
                      "survival_at_end": sig(steps[-1][1]), "follow_up_max": sig(float(t.max()))}
    out = {"groups": rows}
    if len(data) > 1:
        all_t = np.concatenate([d[0] for d in data.values()])
        all_e = np.concatenate([d[1] for d in data.values()])
        label = np.concatenate([[i] * len(d[0]) for i, d in enumerate(data.values())])
        chi, df = 0.0, len(data) - 1
        observed = np.zeros(len(data))
        expected = np.zeros(len(data))
        variance = np.zeros((len(data), len(data)))
        for moment in np.unique(all_t[all_e == 1]):
            at_risk = (all_t >= moment)
            total, died = at_risk.sum(), ((all_t == moment) & (all_e == 1)).sum()
            for i in range(len(data)):
                n_i = (at_risk & (label == i)).sum()
                observed[i] += ((all_t == moment) & (all_e == 1) & (label == i)).sum()
                expected[i] += died * n_i / total
                for j in range(len(data)):
                    n_j = (at_risk & (label == j)).sum()
                    if total > 1:
                        variance[i, j] += died * (n_i / total) * ((i == j) - n_j / total) * (total - died) / (total - 1)
        diff = (observed - expected)[:df]
        cov = variance[:df, :df]
        try:
            chi = float(diff @ np.linalg.solve(cov, diff))
        except np.linalg.LinAlgError:
            chi = float("nan")
        p = float(stats.chi2.sf(chi, df)) if math.isfinite(chi) else None
        out["log_rank"] = {"chi2": sig(chi), "df": df, "p_value": sig(p, 4) if p is not None else None}
    out["summary"] = "; ".join(f"{k}: median {v['median_survival'] if v['median_survival'] is not None else 'not reached'}"
                               for k, v in rows.items()) + (
        f"; log-rank p = {out['log_rank']['p_value']}" if "log_rank" in out else "") + "."
    if args.get("plot", True) is not False:
        fig, ax = new_figure()
        for name, steps in curves.items():
            xs = [s[0] for s in steps]
            ys = [s[1] for s in steps]
            ax.step(xs, ys, where="post", label=f"{name} (n={rows[name]['n']})", lw=2)
            t, e = data[name]
            cens = t[e == 0]
            if len(cens):
                levels = [next(s for m, s, _ in reversed(steps) if m <= c) for c in cens]
                ax.plot(cens, levels, "|", color=ax.lines[-1].get_color(), ms=9)
        ax.set_ylim(0, 1.02)
        ax.set_xlabel("time")
        ax.set_ylabel("survival probability")
        ax.legend(frameon=False)
        out["_images"] = [figure_png(fig)]
    return out


@server.tool("meta_analysis", "Pool effect sizes from several studies: fixed-effect (inverse variance) and random-effects "
             "(DerSimonian-Laird) estimates, 95 % CIs, Cochran's Q, I², τ², plus a forest plot. Give each study as "
             "effect and standard error (se) — or effect with ci_low/ci_high. Use log odds/hazard ratios, not the "
             "ratios themselves.",
             obj({"studies": {"type": "array", "items": {"type": "object"},
                              "description": "[{name, effect, se} or {name, effect, ci_low, ci_high}]"},
                  "plot": {"type": "boolean"}, "log_scale_label": {"type": "string"}}, ["studies"]), group="models")
def meta_analysis(args: dict) -> dict:
    import numpy as np
    from scipy import stats

    studies = args["studies"]
    if not isinstance(studies, list) or len(studies) < 2:
        raise ToolFailure("At least two studies are needed.")
    names, effects, errors = [], [], []
    for i, item in enumerate(studies):
        if not isinstance(item, dict) or "effect" not in item:
            raise ToolFailure(f"Study {i + 1} needs an 'effect'.")
        effect = real(item["effect"], "effect")
        if item.get("se") not in (None, ""):
            se = real(item["se"], "se")
        elif item.get("ci_low") is not None and item.get("ci_high") is not None:
            se = (real(item["ci_high"], "ci_high") - real(item["ci_low"], "ci_low")) / (2 * 1.96)
        else:
            raise ToolFailure(f"Study {i + 1} needs 'se' or 'ci_low' and 'ci_high'.")
        if not se or se <= 0:
            raise ToolFailure(f"Study {i + 1} has a non-positive standard error.")
        names.append(str(item.get("name") or f"study {i + 1}"))
        effects.append(effect)
        errors.append(se)
    y, se = np.asarray(effects), np.asarray(errors)
    w = 1 / se ** 2
    fixed = float((w * y).sum() / w.sum())
    fixed_se = float(1 / math.sqrt(w.sum()))
    q = float((w * (y - fixed) ** 2).sum())
    df = len(y) - 1
    c = float(w.sum() - (w ** 2).sum() / w.sum())
    tau2 = max(0.0, (q - df) / c) if c > 0 else 0.0
    wr = 1 / (se ** 2 + tau2)
    random_effect = float((wr * y).sum() / wr.sum())
    random_se = float(1 / math.sqrt(wr.sum()))
    i2 = max(0.0, (q - df) / q) * 100 if q > 0 else 0.0
    q_p = float(stats.chi2.sf(q, df))
    z = stats.norm.ppf(0.975)

    def row(est, err):
        return {"effect": sig(est), "se": sig(err), "ci95": [sig(est - z * err), sig(est + z * err)],
                "p_value": sig(2 * stats.norm.sf(abs(est / err)), 4)}
    out = {"studies": len(y), "fixed": row(fixed, fixed_se), "random": row(random_effect, random_se),
           "heterogeneity": {"Q": sig(q), "df": df, "Q_p": sig(q_p, 4), "I2_percent": sig(i2, 3), "tau2": sig(tau2)},
           "weights_random_percent": [sig(100 * v / wr.sum(), 3) for v in wr]}
    out["notes"] = (["Substantial heterogeneity (I² > 50 %): prefer the random-effects estimate and look for moderators."]
                    if i2 > 50 else []) + (["With fewer than 5 studies τ² and I² are unreliable."] if len(y) < 5 else [])
    out["summary"] = (f"Random effects {out['random']['effect']} (95 % CI {out['random']['ci95'][0]} to "
                      f"{out['random']['ci95'][1]}), I² = {out['heterogeneity']['I2_percent']} %, Q p = {sig(q_p, 3)}.")
    if args.get("plot", True) is not False:
        fig, ax = new_figure(6.4, 0.45 * (len(y) + 3) + 1)
        rows_y = list(range(len(y), 0, -1))
        ax.errorbar(y, rows_y, xerr=z * se, fmt="s", color="#2563eb", capsize=3, ms=4 + 0)
        ax.errorbar([random_effect], [0], xerr=[z * random_se], fmt="D", color="#dc2626", capsize=4, ms=8)
        ax.axvline(0, color="#888", lw=0.8, ls="--")
        ax.set_yticks(rows_y + [0])
        ax.set_yticklabels(names + ["pooled (random)"])
        ax.set_xlabel(str(args.get("log_scale_label") or "effect (95 % CI)"))
        out["_images"] = [figure_png(fig)]
    return out


@server.tool("power", "Sample size or power for comparing two means (t-test), two proportions or a correlation. Give "
             "any of power / n / effect; the missing one is solved. effect for means is Cohen's d (0.2 small, 0.5 "
             "medium, 0.8 large), for proportions the two rates (p1, p2), for correlations r.",
             obj({"design": {"type": "string", "enum": ["two_means", "two_proportions", "correlation"]},
                  "effect": {"type": "number"}, "n_per_group": {"type": "number"}, "power": {"type": "number"},
                  "alpha": {"type": "number"}, "p1": {"type": "number"}, "p2": {"type": "number"}}, ["design"]),
             group="tests")
def power(args: dict) -> dict:
    from scipy import optimize, stats

    design = str(args["design"])
    alpha = real(args.get("alpha"), "alpha", 0.05)
    target = real(args.get("power"), "power")
    n_given = real(args.get("n_per_group"), "n_per_group")
    if design == "two_proportions":
        p1, p2 = real(args.get("p1"), "p1"), real(args.get("p2"), "p2")
        if p1 is None or p2 is None or not (0 < p1 < 1 and 0 < p2 < 1) or p1 == p2:
            raise ToolFailure("two_proportions needs p1 and p2 strictly between 0 and 1 and different.")
        effect = abs(2 * math.asin(math.sqrt(p1)) - 2 * math.asin(math.sqrt(p2)))
        crit = stats.norm.isf(alpha / 2)

        def power_at(n):
            return float(stats.norm.sf(crit - effect * math.sqrt(n / 2)) + stats.norm.cdf(-crit - effect * math.sqrt(n / 2)))
    elif design == "correlation":
        r = real(args.get("effect"), "effect")
        if r is None or not 0 < abs(r) < 1:
            raise ToolFailure("correlation needs effect = r with 0 < |r| < 1.")
        crit = stats.norm.isf(alpha / 2)

        def power_at(n):
            return float(stats.norm.sf(crit - math.atanh(abs(r)) * math.sqrt(max(n - 3, 0.01))))
    else:
        d = real(args.get("effect"), "effect")
        if d is None or d == 0:
            raise ToolFailure("two_means needs effect = Cohen's d (not 0).")

        def power_at(n):
            n = max(n, 2.01)
            df = 2 * n - 2
            ncp = abs(d) * math.sqrt(n / 2)
            crit = stats.t.isf(alpha / 2, df)
            return float(stats.nct.sf(crit, df, ncp) + stats.nct.cdf(-crit, df, ncp))
    if n_given is not None:
        value = power_at(n_given)
        return {"summary": f"Power {value:.3f} with n = {n_given:g} per group (α = {alpha}).", "power": sig(value, 4)}
    goal = target or 0.8
    if not 0 < goal < 1:
        raise ToolFailure("power must lie between 0 and 1.")
    def safe(n):
        value = power_at(n)
        return 1.0 if math.isnan(value) else value

    high = 4.0
    while safe(high) < goal and high < 1e7:
        high *= 2
    if safe(high) < goal:
        raise ToolFailure("No sample size below 10 million reaches this power: the effect is too small.")
    n = optimize.brentq(lambda v: safe(v) - goal, 2.01, high)
    return {"summary": f"n = {math.ceil(n)} per group for power {goal} at α = {alpha} (exact n {n:.1f}).",
            "n_per_group": math.ceil(n), "total": math.ceil(n) * (2 if design != "correlation" else 1)}


@server.tool("enrichment", "Over-representation test (Fisher's exact / hypergeometric) from counts: how many of the "
             "selected items carry a property compared with the background. Returns odds ratio with CI and p.",
             obj({"in_selected": {"type": "integer"}, "selected": {"type": "integer"},
                  "in_background": {"type": "integer"}, "background": {"type": "integer"}},
                 ["in_selected", "selected", "in_background", "background"]), group="tests")
def enrichment(args: dict) -> dict:
    from scipy import stats

    a, n1 = whole(args["in_selected"], "in_selected", 0, 0, 10 ** 9), whole(args["selected"], "selected", 0, 0, 10 ** 9)
    c, n2 = whole(args["in_background"], "in_background", 0, 0, 10 ** 9), whole(args["background"], "background", 0, 0, 10 ** 9)
    if a > n1 or c > n2 or n1 > n2:
        raise ToolFailure("Counts are inconsistent: in_selected ≤ selected ≤ background and in_background ≤ background.")
    table = [[a, n1 - a], [c - a, n2 - n1 - (c - a)]]
    if min(min(r) for r in table) < 0:
        raise ToolFailure("in_background must include the selected items that carry the property (in_background ≥ in_selected).")
    odds, p = stats.fisher_exact(table, alternative="greater")
    two_sided = stats.fisher_exact(table)[1]
    fold = (a / n1) / (c / n2) if n1 and c else None
    ci = None
    if min(min(r) for r in table) > 0:
        se = math.sqrt(sum(1 / v for r in table for v in r))
        ci = [sig(math.exp(math.log(odds) - 1.96 * se)), sig(math.exp(math.log(odds) + 1.96 * se))]
    return {"summary": f"{a}/{n1} selected vs {c}/{n2} background: fold {sig(fold) if fold else 'n/a'}, "
                       f"one-sided p = {sig(p, 3)}.", "odds_ratio": sig(odds), "odds_ratio_ci95": ci,
            "fold_enrichment": sig(fold) if fold else None, "p_enriched": sig(p, 4), "p_two_sided": sig(two_sided, 4)}


if __name__ == "__main__":
    server.run_stdio()
