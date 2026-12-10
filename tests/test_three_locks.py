# -*- coding: utf-8 -*-
"""三把锁（three_locks）功能单元测试。

覆盖 compute_three_locks：
  - 三锁全亮 / 全灭 / 部分亮
  - 资金流缺失时资金锁 unknown（quality=partial）
  - 数据不足（空 kline）→ insufficient
  - 趋势锁多头/空头判定
"""
import os
import sys

import numpy as np
import pandas as pd

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PLUGIN_DIR)

from plugin import api  # noqa: E402


def make_kline(n=80, close=10.0, vol=1_000_000, turnover=5.0, direction=1):
    """构造 n 日趋势日K DataFrame（含指标列）。direction=1 上升，-1 下降。

    最后一日成交量放大到 2 倍，使 vol_ratio 明显偏离 1，便于测试活跃度锁。
    """
    dates = pd.bdate_range(end="2026-11-06", periods=n)
    if direction >= 0:
        closes = np.linspace(close * 0.8, close, n)
    else:
        closes = np.linspace(close * 1.2, close, n)
    volumes = np.full(n, float(vol))
    volumes[-1] = float(vol) * 2  # 末日放量
    df = pd.DataFrame({
        "date": dates.strftime("%Y-%m-%d"),
        "open": closes * 0.99,
        "high": closes * 1.02,
        "low": closes * 0.98,
        "close": closes,
        "volume": volumes,
        "amount": volumes * closes,
        "turnover": turnover,
    })
    return api._calc_indicators(df)


def latest_indicators(df):
    last = df.iloc[-1].to_dict()
    return last


def make_fund_flow(vals):
    """构造主力资金流 DataFrame（正=净流入）。"""
    return pd.DataFrame({"主力净流入-净额": vals})


# ---------------------------------------------------------------------------
# 1. 三锁共振
# ---------------------------------------------------------------------------
class TestResonance:
    def test_all_locked(self):
        """上升趋势 + 放量高换手 + 主力持续净流入 → 三锁全亮。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ff = make_fund_flow([1e7, 2e7, 3e7])
        r = api.compute_three_locks("600519", df, latest_indicators(df), ff)
        assert r["trend_lock"] == "locked"
        assert r["fund_lock"] == "locked"
        assert r["activity_lock"] == "locked"
        assert r["locked_count"] == 3
        assert r["resonance"] == "all_locked"
        assert r["quality"] == "ok"

    def test_all_unlocked(self):
        """下降趋势 + 缩量低换手 + 主力持续净流出 → 三锁全灭。"""
        df = make_kline(direction=-1, vol=500_000, turnover=0.5)
        # 末日改为缩量（覆盖 make_kline 的末日放量），使 vol_ratio < 0.8
        df.loc[df.index[-1], "volume"] = 100_000
        df = api._calc_indicators(df)
        ff = make_fund_flow([-1e7, -2e7, -3e7])
        r = api.compute_three_locks("600519", df, latest_indicators(df), ff)
        assert r["trend_lock"] == "unlocked"
        assert r["fund_lock"] == "unlocked"
        assert r["activity_lock"] == "unlocked"
        assert r["locked_count"] == 0
        assert r["resonance"] == "all_unlocked"
        assert r["quality"] == "ok"

    def test_partial(self):
        """趋势锁亮、资金锁灭、活跃度锁亮 → partial，locked_count=2。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ff = make_fund_flow([-1e7, -2e7, -3e7])
        r = api.compute_three_locks("600519", df, latest_indicators(df), ff)
        assert r["trend_lock"] == "locked"
        assert r["fund_lock"] == "unlocked"
        assert r["activity_lock"] == "locked"
        assert r["locked_count"] == 2
        assert r["resonance"] == "partial"


# ---------------------------------------------------------------------------
# 2. 数据缺失语义
# ---------------------------------------------------------------------------
class TestMissingData:
    def test_fund_missing_unknown(self):
        """资金流缺失 → 资金锁 unknown，quality=partial。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        r = api.compute_three_locks("600519", df, latest_indicators(df), None)
        assert r["fund_lock"] == "unknown"
        assert r["quality"] == "partial"
        assert r["resonance"] == "partial"

    def test_empty_kline_insufficient(self):
        """空 kline → insufficient，全 unknown。"""
        r = api.compute_three_locks("600519", pd.DataFrame(), {}, None)
        assert r["resonance"] == "insufficient"
        assert r["quality"] == "insufficient"
        assert r["locked_count"] == 0

    def test_none_kline_insufficient(self):
        r = api.compute_three_locks("600519", None, {}, None)
        assert r["quality"] == "insufficient"


# ---------------------------------------------------------------------------
# 3. 趋势锁方向判定
# ---------------------------------------------------------------------------
class TestTrendLock:
    def test_bullish_alignment(self):
        df = make_kline(direction=1)
        r = api.compute_three_locks("600519", df, latest_indicators(df), None)
        assert r["trend_lock"] == "locked"

    def test_bearish_alignment(self):
        df = make_kline(direction=-1)
        r = api.compute_three_locks("600519", df, latest_indicators(df), None)
        assert r["trend_lock"] == "unlocked"
