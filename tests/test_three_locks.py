# -*- coding: utf-8 -*-
"""三把锁（three_locks）功能单元测试。

覆盖 compute_three_locks：
  - 四锁共振：全亮 / 全灭 / 部分亮
  - 资金流缺失时资金锁 unknown（quality=partial）
  - 数据不足（空 kline）→ insufficient
  - 趋势锁多头/空头判定
  - 过热否决（趋势开 + RSI/乖离过热 → overheat）
  - 活跃度锁相对换手自适应（大盘股低换手仍可开）
  - 资金锁力度（fund_strength 占比）
  - 筹码锁（获利盘 + CYQK）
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

    最后一日成交量放大到 2 倍，使 vol_ratio 明显偏离 1。
    """
    dates = pd.bdate_range(end="2026-11-06", periods=n)
    if direction >= 0:
        closes = np.linspace(close * 0.8, close, n)
    else:
        closes = np.linspace(close * 1.2, close, n)
    volumes = np.full(n, float(vol))
    volumes[-1] = float(vol) * 2  # 末日放量
    turnovers = np.full(n, float(turnover))
    turnovers[-1] = float(turnover) * 2  # 末日换手放大，使相对换手 > 1.2
    df = pd.DataFrame({
        "date": dates.strftime("%Y-%m-%d"),
        "open": closes * 0.99,
        "high": closes * 1.02,
        "low": closes * 0.98,
        "close": closes,
        "volume": volumes,
        "amount": volumes * closes,
        "turnover": turnovers,
    })
    return api._calc_indicators(df)


def latest_indicators(df, **extra):
    """取最新一日指标 dict，可注入额外字段（如 profit_ratio/cyqk）。"""
    last = df.iloc[-1].to_dict()
    last.update(extra)
    return last


def make_fund_flow(vals):
    """构造主力资金流 DataFrame（正=净流入）。"""
    return pd.DataFrame({"主力净流入-净额": vals})


# ---------------------------------------------------------------------------
# 1. 四锁共振
# ---------------------------------------------------------------------------
class TestResonance:
    def test_all_locked(self):
        """上升趋势 + 放量 + 主力净流入 + 获利盘占优 → 四锁全亮。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ind = latest_indicators(df, profit_ratio=0.7, cyqk=0.02)
        ff = make_fund_flow([1e7, 2e7, 3e7])
        r = api.compute_three_locks("600519", df, ind, ff)
        assert r["trend_lock"] == "locked"
        assert r["fund_lock"] == "locked"
        assert r["activity_lock"] == "locked"
        assert r["chip_lock"] == "locked"
        assert r["locked_count"] == 4
        assert r["resonance"] == "all_locked"
        assert r["quality"] == "ok"

    def test_all_unlocked(self):
        """下降趋势 + 缩量 + 主力净流出 + 获利盘低且流失 → 四锁全灭。"""
        df = make_kline(direction=-1, vol=500_000, turnover=0.5)
        # 末日缩量
        df.loc[df.index[-1], "volume"] = 100_000
        df = api._calc_indicators(df)
        ind = latest_indicators(df, profit_ratio=0.2, cyqk=-0.02)
        ff = make_fund_flow([-1e7, -2e7, -3e7])
        r = api.compute_three_locks("600519", df, ind, ff)
        assert r["trend_lock"] == "unlocked"
        assert r["fund_lock"] == "unlocked"
        assert r["activity_lock"] == "unlocked"
        assert r["chip_lock"] == "unlocked"
        assert r["locked_count"] == 0
        assert r["resonance"] == "all_unlocked"

    def test_partial(self):
        """趋势亮、资金灭、活跃亮、筹码亮 → partial，locked_count=3。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ind = latest_indicators(df, profit_ratio=0.7, cyqk=0.02)
        ff = make_fund_flow([-1e7, -2e7, -3e7])
        r = api.compute_three_locks("600519", df, ind, ff)
        assert r["trend_lock"] == "locked"
        assert r["fund_lock"] == "unlocked"
        assert r["activity_lock"] == "locked"
        assert r["chip_lock"] == "locked"
        assert r["locked_count"] == 3
        assert r["resonance"] == "partial"


# ---------------------------------------------------------------------------
# 2. 数据缺失语义
# ---------------------------------------------------------------------------
class TestMissingData:
    def test_fund_missing_unknown(self):
        """资金流缺失 → 资金锁 unknown，quality=partial。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ind = latest_indicators(df, profit_ratio=0.7, cyqk=0.02)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["fund_lock"] == "unknown"
        assert r["quality"] == "partial"

    def test_chip_missing_unknown(self):
        """获利盘缺失 → 筹码锁 unknown。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ind = latest_indicators(df)  # 无 profit_ratio
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["chip_lock"] == "unknown"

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


# ---------------------------------------------------------------------------
# 4. 过热否决
# ---------------------------------------------------------------------------
class TestOverheat:
    def test_overheat_by_rsi(self):
        """趋势锁开但 RSI14>80 → overheat=True。"""
        df = make_kline(direction=1)
        ind = latest_indicators(df, rsi14=85.0)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["trend_lock"] == "locked"
        assert r["overheat"] is True

    def test_overheat_by_bias(self):
        """趋势锁开且乖离率>15% → overheat=True（构造高乖离）。"""
        df = make_kline(direction=1)
        # 人为抬高末日收盘价制造大乖离
        df.loc[df.index[-1], "close"] = df.iloc[-1]["ma20"] * 1.20
        ind = latest_indicators(df, rsi14=50.0)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["overheat"] is True

    def test_no_overheat(self):
        """趋势锁开但 RSI 正常、乖离小 → overheat=False。"""
        df = make_kline(direction=1)
        ind = latest_indicators(df, rsi14=55.0)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["trend_lock"] == "locked"
        assert r["overheat"] is False


# ---------------------------------------------------------------------------
# 5. 活跃度锁相对换手自适应
# ---------------------------------------------------------------------------
class TestActivityAdaptive:
    def test_low_absolute_turnover_can_lock(self):
        """大盘股绝对换手低（2%），但相对 5 日均换手放大 → 活跃度锁可开。"""
        # 前段换手 1%，末日换手 2%（相对放大 2 倍）
        df = make_kline(vol=2_000_000, turnover=1.0)
        df.loc[df.index[-1], "turnover"] = 2.0
        df = api._calc_indicators(df)
        ind = latest_indicators(df)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["activity_lock"] == "locked"

    def test_relative_shrink_unlock(self):
        """换手相对 5 日均值萎缩 → 活跃度锁关。"""
        df = make_kline(vol=500_000, turnover=5.0)
        df.loc[df.index[-1], "turnover"] = 1.0  # 相对萎缩
        df.loc[df.index[-1], "volume"] = 100_000
        df = api._calc_indicators(df)
        ind = latest_indicators(df)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["activity_lock"] == "unlocked"


# ---------------------------------------------------------------------------
# 6. 资金锁力度
# ---------------------------------------------------------------------------
class TestFundStrength:
    def test_fund_strength_pct(self):
        """资金锁计算 fund_strength（净流入/成交额占比）。"""
        df = make_kline(vol=2_000_000, turnover=5.0)
        ind = latest_indicators(df, profit_ratio=0.7, cyqk=0.02)
        ff = make_fund_flow([1e7, 2e7, 3e7])
        r = api.compute_three_locks("600519", df, ind, ff)
        assert r["fund_strength"] is not None
        assert r["fund_strength"] > 0

    def test_fund_strength_none_when_missing(self):
        df = make_kline()
        r = api.compute_three_locks("600519", df, latest_indicators(df), None)
        assert r["fund_strength"] is None


# ---------------------------------------------------------------------------
# 7. 筹码锁
# ---------------------------------------------------------------------------
class TestChipLock:
    def test_chip_locked(self):
        """获利盘>0.5 且 CYQK≥0 → 筹码锁开。"""
        df = make_kline()
        ind = latest_indicators(df, profit_ratio=0.65, cyqk=0.01)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["chip_lock"] == "locked"

    def test_chip_unlocked(self):
        """获利盘<0.3 且 CYQK≤0 → 筹码锁关。"""
        df = make_kline()
        ind = latest_indicators(df, profit_ratio=0.2, cyqk=-0.01)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["chip_lock"] == "unlocked"

    def test_chip_unknown(self):
        """获利盘缺失 → 筹码锁 unknown。"""
        df = make_kline()
        r = api.compute_three_locks("600519", df, latest_indicators(df), None)
        assert r["chip_lock"] == "unknown"


# ---------------------------------------------------------------------------
# 8. neutral（数据齐全但指标中性，区别于 unknown 数据缺失）
# ---------------------------------------------------------------------------
class TestNeutral:
    def test_fund_direction_mixed_neutral(self):
        """近3日合计为正但最近一日为负（方向不一致）→ 资金锁 neutral，不是 unknown。"""
        df = make_kline()
        ind = latest_indicators(df, profit_ratio=0.65, cyqk=0.01)
        ff = make_fund_flow([1e7, 2e7, -1e6])
        r = api.compute_three_locks("600519", df, ind, ff)
        assert r["fund_lock"] == "neutral"
        assert r["chip_lock"] == "locked"
        assert r["quality"] == "ok"

    def test_activity_middle_band_neutral(self):
        """量比落在关阈值与开阈值之间 → 活跃度锁 neutral，不是 unknown。"""
        df = make_kline(vol=1_000_000, turnover=5.0)
        ind = latest_indicators(df, vol_ratio=1.0, turnover=5.0, turnover_ma5=5.0)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["activity_lock"] == "neutral"

    def test_chip_middle_band_neutral(self):
        """获利盘处于 0.3~0.5 之间 → 筹码锁 neutral，不是 unknown。"""
        df = make_kline()
        ind = latest_indicators(df, profit_ratio=0.4, cyqk=0.0)
        r = api.compute_three_locks("600519", df, ind, None)
        assert r["chip_lock"] == "neutral"

    def test_neutral_does_not_degrade_quality(self):
        """存在 neutral 但无 unknown 时，quality 应为 ok。"""
        df = make_kline()
        ind = latest_indicators(df, vol_ratio=1.0, turnover=5.0, turnover_ma5=5.0,
                                profit_ratio=0.4, cyqk=0.0)
        ff = make_fund_flow([1e7, 2e7, -1e6])
        r = api.compute_three_locks("600519", df, ind, ff)
        assert "unknown" not in (r["trend_lock"], r["fund_lock"],
                                 r["activity_lock"], r["chip_lock"])
        assert r["quality"] == "ok"
