# -*- coding: utf-8 -*-
"""缠论（chan）功能单元测试。
覆盖 compute_chan：
  - 分型识别（顶/底）
  - 笔构造（顶底交替 + 最小间隔）
  - 线段（同向笔连续 ≥3）
  - 中枢（连续 3 笔重叠区间）
  - 背驰（底背驰：创新低 + MACD 柱面积缩小）
  - 数据不足 → insufficient；空 DataFrame 不抛异常
"""
import os
import sys

import numpy as np
import pandas as pd

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PLUGIN_DIR)

from plugin import api  # noqa: E402


def make_wave_kline(n=120, amp=1.5, slope=0.01, period=6.0):
    """构造正弦波日K（可产生多个分型/笔）。"""
    dates = pd.bdate_range(end="2026-11-06", periods=n)
    t = np.arange(n)
    closes = 10 + amp * np.sin(t / period) + slope * t
    df = pd.DataFrame({
        "date": dates.strftime("%Y-%m-%d"),
        "open": closes * 0.995,
        "high": closes * 1.02,
        "low": closes * 0.98,
        "close": closes,
        "volume": 1e6,
        "amount": 1e6 * closes,
        "turnover": 3.0,
    })
    return api._calc_indicators(df)


def make_divergence_kline(n=120):
    """构造底背驰：两段下跌，第二段创新低但振幅（MACD 力度）明显缩小。"""
    dates = pd.bdate_range(end="2026-11-06", periods=n)
    t = np.arange(n)
    amp = np.where(t < 60, 2.0, 0.5)
    closes = 10 - 0.02 * t + amp * np.sin(t / 6.0)
    df = pd.DataFrame({
        "date": dates.strftime("%Y-%m-%d"),
        "open": closes * 0.995,
        "high": closes * 1.02,
        "low": closes * 0.98,
        "close": closes,
        "volume": 1e6,
        "amount": 1e6 * closes,
        "turnover": 3.0,
    })
    return api._calc_indicators(df)


# ---------------------------------------------------------------------------
# 1. 分型
# ---------------------------------------------------------------------------
class TestFractals:
    def test_top_and_bottom_detected(self):
        """明显的顶/底分型能被识别。"""
        highs = [10, 11, 12, 11, 10, 9, 8, 9, 10]
        lows = [9, 10, 11, 10, 9, 8, 7, 8, 9]
        fr = api._chan_fractals(highs, lows)
        types = [f["type"] for f in fr]
        assert "top" in types
        assert "bottom" in types

    def test_flat_top_not_fractal(self):
        """平顶（相邻两根高点相同）不构成顶分型（严格不等）。"""
        highs = [10, 12, 12, 11]
        lows = [9, 11, 11, 10]
        fr = api._chan_fractals(highs, lows)
        assert all(f["type"] != "top" for f in fr)


# ---------------------------------------------------------------------------
# 2. 笔
# ---------------------------------------------------------------------------
class TestBi:
    def test_bi_alternates(self):
        """笔方向应顶底交替。"""
        df = make_wave_kline()
        r = api.compute_chan("600519", df)
        dirs = [b["direction"] for b in r["bi"]]
        for i in range(1, len(dirs)):
            assert dirs[i] != dirs[i - 1]

    def test_bi_min_gap(self):
        """笔的起止分型中心索引差应 ≥ _CHAN_BI_MIN_GAP。"""
        df = make_wave_kline()
        r = api.compute_chan("600519", df)
        for b in r["bi"]:
            assert b["end_idx"] - b["start_idx"] >= api._CHAN_BI_MIN_GAP

    def test_bi_has_prices(self):
        """笔应带 high/low/start_price/end_price。"""
        df = make_wave_kline()
        r = api.compute_chan("600519", df)
        assert len(r["bi"]) > 0
        for b in r["bi"]:
            assert b["high"] >= b["low"]
            assert b["start_price"] is not None
            assert b["end_price"] is not None


# ---------------------------------------------------------------------------
# 3. 中枢
# ---------------------------------------------------------------------------
class TestCenters:
    def test_center_has_valid_range(self):
        """中枢区间应满足 zd < zg。"""
        df = make_wave_kline()
        r = api.compute_chan("600519", df)
        for c in r["centers"]:
            assert c["zd"] < c["zg"]
            assert c["bi_count"] >= 3

    def test_center_needs_three_bi(self):
        """不足 3 笔时无中枢。"""
        bis = [
            {"start_idx": 0, "end_idx": 5, "direction": "up",
             "start_price": 10, "end_price": 12, "high": 12, "low": 10},
            {"start_idx": 5, "end_idx": 10, "direction": "down",
             "start_price": 12, "end_price": 11, "high": 12, "low": 11},
        ]
        assert api._chan_centers(bis) == []


# ---------------------------------------------------------------------------
# 4. 背驰
# ---------------------------------------------------------------------------
class TestDivergence:
    def test_bottom_divergence(self):
        """底背驰：创新低 + MACD 柱面积缩小 → type=bottom。"""
        df = make_divergence_kline()
        r = api.compute_chan("600519", df)
        assert r["divergence"]["type"] == "bottom"
        assert r["divergence"]["ratio"] is not None
        assert r["divergence"]["ratio"] < api._CHAN_DIVERGENCE_RATIO

    def test_no_divergence_returns_none(self):
        """无背驰时 type=None。"""
        df = make_wave_kline()
        r = api.compute_chan("600519", df)
        assert r["divergence"]["type"] is None


# ---------------------------------------------------------------------------
# 5. 数据不足 / 异常语义
# ---------------------------------------------------------------------------
class TestQuality:
    def test_empty_df_insufficient(self):
        """空 DataFrame → insufficient，不抛异常。"""
        r = api.compute_chan("600519", pd.DataFrame())
        assert r["quality"] == "insufficient"
        assert r["bi"] == []
        assert r["centers"] == []

    def test_none_df_insufficient(self):
        """None → insufficient。"""
        r = api.compute_chan("600519", None)
        assert r["quality"] == "insufficient"

    def test_short_df_insufficient(self):
        """K 线不足 _CHAN_MIN_BARS → insufficient。"""
        df = make_wave_kline(n=10)
        r = api.compute_chan("600519", df)
        assert r["quality"] == "insufficient"

    def test_normal_df_quality_ok(self):
        """正常数据 → quality=ok。"""
        df = make_wave_kline()
        r = api.compute_chan("600519", df)
        assert r["quality"] == "ok"
        assert r["trend"] in ("up", "down")


# ---------------------------------------------------------------------------
# 6. 线段
# ---------------------------------------------------------------------------
class TestSegments:
    def test_segment_requires_three_same_direction(self):
        """同向笔连续 ≥3 才构成线段。"""
        bis = [
            {"start_idx": 0, "end_idx": 5, "direction": "up",
             "start_price": 10, "end_price": 12, "high": 12, "low": 10},
            {"start_idx": 5, "end_idx": 10, "direction": "up",
             "start_price": 12, "end_price": 14, "high": 14, "low": 12},
            {"start_idx": 10, "end_idx": 15, "direction": "up",
             "start_price": 14, "end_price": 16, "high": 16, "low": 14},
        ]
        segs = api._chan_segments(bis)
        assert len(segs) == 1
        assert segs[0]["bi_count"] == 3
        assert segs[0]["direction"] == "up"

    def test_segment_none_when_alternating(self):
        """笔方向交替时不构成线段。"""
        bis = [
            {"start_idx": 0, "end_idx": 5, "direction": "up",
             "start_price": 10, "end_price": 12, "high": 12, "low": 10},
            {"start_idx": 5, "end_idx": 10, "direction": "down",
             "start_price": 12, "end_price": 11, "high": 12, "low": 11},
        ]
        assert api._chan_segments(bis) == []
