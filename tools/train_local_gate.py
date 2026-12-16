"""离线训练本地二筛（local gate）模型。

从插件数据目录读取 ``decisions_*.jsonl``（取实际进入 Jev 判定并带 judge 结果的记录）
与 ``candidate_pool_*.jsonl``（按 ``pool_id`` 关联候选池分数），用调用 Jev 前已有的
本地特征训练逻辑回归分类器，输出 ``local_gate_model.json`` 供 ``local_gate_mode`` 使用。

用法（需 numpy、scipy；用 astrbot 的 python 运行）：
    python tools/train_local_gate.py --data-dir "D:\\...\\plugin_data\\astrbot_plugin_attention_gate" \
        --days 20261210-20261216 --holdout 20261216 --out local_gate_model.json

说明：
- 标签为 ``act``（该条消息最终是否触发了主动回复）；
- 训练前做 z-score 标准化，标准化参数写入模型文件，推理端只用纯 Python 计算；
- 若指定 ``--holdout``，会先在其余日期上训练并打印 holdout 的 keep%/recall 曲线，
  最终落盘的模型仍使用全部数据训练。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from local_gate import (  # noqa: E402
    DEFAULT_THRESHOLD,
    FEATURE_NAMES,
    MODEL_SCHEMA,
    build_features,
    load_model,
    predict_proba,
)

DAY_RE = re.compile(r"decisions_(\d{8})\.jsonl$")


def _available_days(data_dir: Path) -> list[str]:
    return sorted(m.group(1) for p in data_dir.glob("decisions_*.jsonl") if (m := DAY_RE.search(p.name)))


def _load_pool(data_dir: Path, day: str) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    path = data_dir / f"candidate_pool_{day}.jsonl"
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        pool_id = str(row.get("pool_id") or "")
        choice = row.get("guarded_choice") or {}
        merged = 1
        for item in row.get("ranked") or []:
            if str(item.get("message_id")) == str(choice.get("message_id")):
                merged = int(item.get("merged_count") or 1)
                break
        out[pool_id] = {
            "score": float(choice.get("score") or 0.0),
            "signals": list(choice.get("signals") or []),
            "merged_count": merged,
        }
    return out


def _load_dataset(data_dir: Path, days: list[str], bot_names: list[str]) -> tuple[np.ndarray, np.ndarray, list[str]]:
    rows: list[tuple[str, list[float], bool]] = []
    for day in days:
        pool = _load_pool(data_dir, day)
        path = data_dir / f"decisions_{day}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not str(record.get("reason") or "").startswith(("semantic:", "jev_error")):
                continue
            judge = record.get("judge") or {}
            pool_info = pool.get(str(record.get("pool_id") or ""))
            features = build_features(
                content=record.get("content"),
                prefilter_reason=record.get("prefilter"),
                signals=record.get("signals") or {},
                pool=pool_info,
                idle=judge.get("idle") or {},
                bot_names=bot_names,
            )
            rows.append((day, features, bool(record.get("act"))))
    X = np.array([r[1] for r in rows], dtype=float)
    y = np.array([1.0 if r[2] else 0.0 for r in rows])
    return X, y, [r[0] for r in rows]


def _fit(X: np.ndarray, y: np.ndarray, l2: float = 1.0) -> dict[str, object]:
    mu = X.mean(axis=0)
    sd = X.std(axis=0)
    sd[sd < 1e-9] = 1.0
    Z = (X - mu) / sd

    def loss(params: np.ndarray) -> float:
        w, b = params[:-1], params[-1]
        z = Z @ w + b
        return float((np.logaddexp(0, z) - y * z).mean() + 0.5 * l2 * (w @ w) / len(y))

    def grad(params: np.ndarray) -> np.ndarray:
        w, b = params[:-1], params[-1]
        p = 1.0 / (1.0 + np.exp(-(Z @ w + b)))
        g = (p - y) / len(y)
        return np.append(Z.T @ g + l2 * w / len(y), g.sum())

    result = minimize(loss, np.zeros(Z.shape[1] + 1), jac=grad, method="L-BFGS-B")
    return {"w": result.x[:-1].tolist(), "b": float(result.x[-1]), "mu": mu.tolist(), "sd": sd.tolist()}


def _auc(y: np.ndarray, p: np.ndarray) -> float:
    order = np.argsort(p)
    ys = y[order]
    pos = ys.sum()
    neg = len(ys) - pos
    if pos == 0 or neg == 0:
        return float("nan")
    ranks = np.empty(len(p))
    ranks[order] = np.arange(1, len(p) + 1)
    return float((ranks[y == 1].sum() - pos * (pos + 1) / 2) / (pos * neg))


def _curve(y: np.ndarray, p: np.ndarray) -> dict[str, float]:
    order = np.argsort(-p)
    ys = y[order]
    total = max(ys.sum(), 1.0)
    out: dict[str, float] = {}
    for keep in (0.95, 0.90, 0.85, 0.80, 0.75, 0.70):
        k = max(1, int(round(len(ys) * keep)))
        out[f"keep{int(keep * 100)}"] = round(float(ys[:k].sum() / total), 3)
    return out


def _threshold_for_recall(y: np.ndarray, p: np.ndarray, target_recall: float) -> dict[str, float] | None:
    best: tuple[float, float, float] | None = None  # (keep, threshold, recall)
    for threshold in sorted({round(float(v), 4) for v in p}):
        keep = p >= threshold
        recall = float(y[keep].sum() / max(y.sum(), 1.0))
        if recall >= target_recall and (best is None or keep.mean() < best[0]):
            best = (float(keep.mean()), float(threshold), recall)
    if best is None:
        return None
    return {"keep": round(best[0], 3), "threshold": best[1], "recall": round(best[2], 3)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Train local gate logistic regression model")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--days", default="", help="e.g. 20261210-20261216 or comma list; default all")
    parser.add_argument("--holdout", default="", help="comma list of days held out for evaluation")
    parser.add_argument("--out", default="local_gate_model.json")
    parser.add_argument("--l2", type=float, default=1.0)
    parser.add_argument("--bot-name", action="append", default=[])
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    all_days = _available_days(data_dir)
    if args.days:
        if "-" in args.days and "," not in args.days:
            start, end = args.days.split("-", 1)
            days = [d for d in all_days if start <= d <= end]
        else:
            days = [d.strip() for d in args.days.split(",") if d.strip()]
    else:
        days = all_days
    if not days:
        print("no decision files found", file=sys.stderr)
        return 1
    bot_names = args.bot_name or []
    X, y, row_days = _load_dataset(data_dir, days, bot_names)
    if len(y) == 0:
        print("dataset empty", file=sys.stderr)
        return 1
    print(f"dataset: n={len(y)} act={int(y.sum())} days={days[0]}..{days[-1]} features={X.shape[1]}")

    metrics: dict[str, object] = {}
    holdout = {d.strip() for d in args.holdout.split(",") if d.strip()}
    if holdout:
        eval_mask = np.array([d in holdout for d in row_days])
        train_mask = ~eval_mask
        if train_mask.sum() and eval_mask.sum():
            model_eval = _fit(X[train_mask], y[train_mask], l2=args.l2)
            p = np.array(
                [
                    predict_proba(model_eval, [float(v) for v in row])
                    for row in X[eval_mask]
                ]
            )
            y_eval = y[eval_mask]
            metrics = {
                "holdout_days": sorted(holdout),
                "n": int(eval_mask.sum()),
                "act": int(y_eval.sum()),
                "auc": round(_auc(y_eval, p), 3),
                "curve": _curve(y_eval, p),
                "threshold_for_recall": {
                    str(target): _threshold_for_recall(y_eval, p, target)
                    for target in (0.98, 0.97, 0.95, 0.90)
                },
            }
            print("holdout metrics:", json.dumps(metrics, ensure_ascii=False))

    model = _fit(X, y, l2=args.l2)
    payload = {
        "schema": MODEL_SCHEMA,
        "trained_on": f"{days[0]}-{days[-1]}",
        "n": int(len(y)),
        "act": int(y.sum()),
        "l2": args.l2,
        "threshold_hint": DEFAULT_THRESHOLD,
        "features": list(FEATURE_NAMES),
        "w": [round(v, 6) for v in model["w"]],
        "b": round(float(model["b"]), 6),
        "mu": [round(v, 6) for v in model["mu"]],
        "sd": [round(v, 6) for v in model["sd"]],
        "metrics": metrics,
    }
    out_path = Path(args.out)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    # 用推理端同一实现自检一遍
    loaded = load_model(out_path)
    if loaded is None:
        print("model self-check failed", file=sys.stderr)
        return 1
    proba = predict_proba(loaded, [float(v) for v in X[0]])
    print(f"wrote {out_path} | self-check p={proba:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
