"""Индикаторы без внешних зависимостей, кроме pandas/numpy.

Сглаживание Уайлдера (alpha = 1/period), как в классических терминальных
реализациях RSI и ADX, чтобы значения совпадали с привычными.
"""
import numpy as np
import pandas as pd


def compute_rsi(close, period=14):
    """RSI по Уайлдеру. Возвращает Series той же длины."""
    delta = close.diff()
    up = delta.clip(lower=0.0)
    down = (-delta).clip(lower=0.0)
    roll_up = up.ewm(alpha=1.0 / period, adjust=False).mean()
    roll_down = down.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = roll_up / roll_down.replace(0.0, np.nan)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    return rsi.where(roll_down > 0, 100.0).where(roll_up > 0, 0.0).fillna(50.0)


def compute_adx(high, low, close, period=14):
    """ADX с направленными индикаторами.

    Возвращает DataFrame с колонками adx, plus_di, minus_di.
    """
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    plus_dm = pd.Series(plus_dm, index=high.index)
    minus_dm = pd.Series(minus_dm, index=high.index)

    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)

    alpha = 1.0 / period
    atr = tr.ewm(alpha=alpha, adjust=False).mean().replace(0.0, np.nan)
    plus_di = 100.0 * plus_dm.ewm(alpha=alpha, adjust=False).mean() / atr
    minus_di = 100.0 * minus_dm.ewm(alpha=alpha, adjust=False).mean() / atr

    denom = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / denom
    adx = dx.ewm(alpha=alpha, adjust=False).mean()

    return pd.DataFrame({
        "adx": adx.fillna(0.0),
        "plus_di": plus_di.fillna(0.0),
        "minus_di": minus_di.fillna(0.0),
    })


def compute_bollinger(close, period=20, k=2.0):
    """Полосы Боллинджера: bb_mid, bb_upper, bb_lower."""
    mid = close.rolling(period).mean()
    sd = close.rolling(period).std(ddof=0)
    return pd.DataFrame({
        "bb_mid": mid,
        "bb_upper": mid + k * sd,
        "bb_lower": mid - k * sd,
    })
