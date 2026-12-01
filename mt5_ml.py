"""Быстрая проверка, даёт ли LightGBM полезный сигнал на M15-котировках MT5.

Walk-forward: train / validation / test идут строго по времени, без shuffle.
Метка: направление цены через 8 баров с порогом, покрывающим спред.
"""
import warnings
import numpy as np
import pandas as pd
import lightgbm as lgb
import MetaTrader5 as mt5
from mt5_scan import frame, indicators, trend_state

warnings.filterwarnings("ignore")


def build_features(symbol, count=6000, horizon=8, threshold=0.00015):
    df = frame(symbol, mt5.TIMEFRAME_M15, count)
    if df is None:
        return None
    ind = indicators(df)
    x = pd.DataFrame(index=df.index)
    c = df["close"]
    for n in (1, 3, 6, 12, 24):
        x[f"ret{n}"] = c.pct_change(n)
    x["ema20_dist"] = c / ind["ema20"] - 1
    x["ema50_dist"] = c / ind["ema50"] - 1
    x["ema_cross"] = ind["ema20"] / ind["ema50"] - 1
    x["rsi"] = ind["rsi"] / 100
    x["adx"] = ind["adx"] / 100
    x["di_diff"] = (ind["plus_di"] - ind["minus_di"]) / 100
    x["atr_rel"] = ind["atr"] / c
    x["bb_pos"] = (c - ind["bb_low"]) / (ind["bb_up"] - ind["bb_low"]).replace(0, np.nan)
    x["hour"] = np.sin(2 * np.pi * df["time"].dt.hour / 24)
    fwd = c.shift(-horizon) / c - 1
    y = np.where(fwd > threshold, 1, np.where(fwd < -threshold, 0, -1))
    valid = x.notna().all(axis=1) & ind["rsi"].notna() & (y >= 0)
    return x.loc[valid], pd.Series(y[valid.values], index=x.index[valid]), df.loc[valid]


def run(symbol, threshold):
    data = build_features(symbol, threshold=threshold)
    if data is None:
        print(symbol, "нет данных")
        return
    X, y, df = data
    n = len(X)
    n_train, n_val = int(n * 0.6), int(n * 0.8)
    Xt, yt = X.iloc[:n_train], y.iloc[:n_train]
    Xv, yv = X.iloc[n_train:n_val], y.iloc[n_train:n_val]
    Xs, ys = X.iloc[n_val:], y.iloc[n_val:]
    model = lgb.LGBMClassifier(n_estimators=150, learning_rate=0.04, num_leaves=15,
                               min_child_samples=60, subsample=0.85, colsample_bytree=0.8,
                               reg_lambda=1.0, verbosity=-1, random_state=42)
    model.fit(Xt, yt, eval_set=[(Xv, yv)], eval_metric="binary_logloss",
              callbacks=[lgb.early_stopping(30, verbose=False)])
    pred = model.predict(Xs)
    acc = (pred == ys.values).mean()
    base = max(ys.mean(), 1 - ys.mean())
    up_rate = ys.mean()
    precision_up = ((pred == 1) & (ys.values == 1)).sum() / max((pred == 1).sum(), 1)
    print(f"{symbol}: episodes={n} test={len(ys)} best_iter={model.best_iteration_} "
          f"accuracy={acc:.3f} baseline={base:.3f} up_share={up_rate:.3f} "
          f"precision_up={precision_up:.3f}")
    imp = sorted(zip(X.columns, model.feature_importances_), key=lambda z: -z[1])[:6]
    print("  top features:", imp)
    last_x = X.iloc[[-1]]
    prob = model.predict_proba(last_x)[0]
    print(f"  last bar probability(up)={prob[list(model.classes_).index(1)]:.3f} "
          f"prediction={model.predict(last_x)[0]}")


if not mt5.initialize():
    raise SystemExit("MT5 init failed")
for sym, th in (("USDCAD", 0.00015), ("USDCHF", 0.00015)):
    run(sym, th)
mt5.shutdown()
