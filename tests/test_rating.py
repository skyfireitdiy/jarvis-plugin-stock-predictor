# -*- coding: utf-8 -*-
"""买入/卖出评级（rating）功能单元测试。
覆盖 compute_rating：
  - 5 档评级边界
  - 加权合成（advice 45% + locks 30% + chan 25%）
  - 对称性（sell_score = 100 − buy_score）
  - 缺失来源降级（rating_quality=partial / insufficient）
  - 过热否决（overheat=true 买入评级降一档，不改分数）
  - 背驰只在 chan 分量计一次分（底背驰 +10 / 顶背驰 −10），divergence_veto 仅记录方向、不再降档
  - get_snapshot 集成（rating 键 + data_quality['rating']）
"""
import os
import sys

import pandas as pd

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PLUGIN_DIR)

from plugin import api  # noqa: E402


def make_advice(score, quality="ok"):
    """构造 advice_signals 返回 dict。"""
    return {
        "direction": "bullish" if score >= 30 else ("bearish" if score <= -30 else "neutral"),
        "direction_score": float(score),
        "signal_quality": quality,
    }


def make_chan(trend="up", position="above", divergence=None, segment="up", quality="ok"):
    """构造 chan（compute_chan 返回）dict，用于评级 chan 分量测试。

    position: above/inside/below —— 用 centers[-1] 的 zd/zg 与最后一笔 end_price 比较体现。
    """
    zd, zg = 10.0, 11.0
    end_price = {"above": 12.0, "inside": 10.5, "below": 9.0}.get(position, 12.0)
    bis = [
        {"start_idx": 0, "end_idx": 5, "direction": "up",
         "start_price": 9.0, "end_price": 11.0, "high": 11.0, "low": 9.0},
        {"start_idx": 5, "end_idx": 10, "direction": "down",
         "start_price": 11.0, "end_price": 10.0, "high": 11.0, "low": 10.0},
        {"start_idx": 10, "end_idx": 15, "direction": trend,
         "start_price": 10.0, "end_price": end_price,
         "high": max(10.0, end_price), "low": min(10.0, end_price)},
    ]
    return {
        "fractals": [],
        "bi": bis,
        "segments": [{"start_idx": 0, "end_idx": 15, "direction": segment,
                      "start_price": 9.0, "end_price": end_price, "bi_count": 3}],
        "centers": [{"start_idx": 0, "end_idx": 10, "zg": zg, "zd": zd, "bi_count": 3}],
        "divergence": {"type": divergence, "ratio": 0.6 if divergence else None,
                       "prev_area": 1.0 if divergence else None,
                       "curr_area": 0.6 if divergence else None},
        "trend": trend,
        "quality": quality,
    }


def make_locks(locked=0, unlocked=0, neutral=0, unknown=0, overheat=False, quality="ok"):
    """构造 three_locks 返回 dict。"""
    states = (
        ["locked"] * locked + ["unlocked"] * unlocked +
        ["neutral"] * neutral + ["unknown"] * unknown
    )
    states = (states + ["unknown"] * 4)[:4]
    return {
        "trend_lock": states[0],
        "fund_lock": states[1],
        "activity_lock": states[2],
        "chip_lock": states[3],
        "locked_count": locked,
        "resonance": "partial",
        "overheat": overheat,
        "quality": quality,
    }


# ---------------------------------------------------------------------------
# 1. 档位边界
# ---------------------------------------------------------------------------
class TestLevels:
    def test_level_boundaries(self):
        """5 档评级边界：≥70 strong_buy / ≥55 buy / ≥45 neutral / ≥30 sell / <30 strong_sell。"""
        assert api._rating_level(70) == "strong_buy"
        assert api._rating_level(69.99) == "buy"
        assert api._rating_level(55) == "buy"
        assert api._rating_level(54.99) == "neutral"
        assert api._rating_level(45) == "neutral"
        assert api._rating_level(44.99) == "sell"
        assert api._rating_level(30) == "sell"
        assert api._rating_level(29.99) == "strong_sell"
        assert api._rating_level(0) == "strong_sell"

    def test_downgrade(self):
        """降一档：strong_buy→buy→neutral→sell→strong_sell。"""
        assert api._rating_downgrade("strong_buy") == "buy"
        assert api._rating_downgrade("buy") == "neutral"
        assert api._rating_downgrade("neutral") == "sell"
        assert api._rating_downgrade("sell") == "strong_sell"
        assert api._rating_downgrade("strong_sell") == "strong_sell"


# ---------------------------------------------------------------------------
# 2. 加权合成
# ---------------------------------------------------------------------------
class TestComposite:
    def test_full_bullish(self):
        """advice=+100（归一 100）+ 四锁全亮（归一 100）+ 缠论满多（归一 95）→ buy_score=98.75。"""
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4),
                               make_chan(trend="up", position="above", segment="up",
                                         divergence="bottom"))
        assert r["buy_score"] == 98.75
        assert r["sell_score"] == 1.25
        assert r["buy_rating"] == "strong_buy"
        assert r["sell_rating"] == "strong_sell"
        assert r["rating_quality"] == "ok"

    def test_full_bearish(self):
        """advice=−100（归一 0）+ 四锁全灭（归一 0）+ 缠论满空（归一 5）→ buy_score=1.25。"""
        r = api.compute_rating("600519", make_advice(-100), make_locks(unlocked=4),
                               make_chan(trend="down", position="below", segment="down",
                                         divergence="top"))
        assert r["buy_score"] == 1.25
        assert r["sell_score"] == 98.75
        assert r["buy_rating"] == "strong_sell"
        assert r["sell_rating"] == "strong_buy"

    def test_weighted_formula(self):
        """buy_score = 0.45×advice归一 + 0.30×locks归一 + 0.25×chan归一。"""
        # advice=+20 → 归一 60；locks: 2 locked 2 unlocked → raw 0 → 归一 50；
        # chan：基准 0 + trend up 15 + 中枢内 0 + 无背驰 + segment up 10 = 25 → 归一 75
        r = api.compute_rating("600519", make_advice(20), make_locks(locked=2, unlocked=2),
                               make_chan(trend="up", position="inside", segment="up"))
        expected = 0.45 * 60 + 0.30 * 50 + 0.25 * 75
        assert abs(r["buy_score"] - expected) < 0.01

    def test_symmetry(self):
        """sell_score = 100 − buy_score。"""
        r = api.compute_rating("600519", make_advice(40), make_locks(locked=3, neutral=1),
                               make_chan())
        assert abs(r["sell_score"] - (100.0 - r["buy_score"])) < 0.01


# ---------------------------------------------------------------------------
# 3. 缺失降级
# ---------------------------------------------------------------------------
class TestMissing:
    def test_advice_missing(self):
        """advice 缺失 → 只用 locks，rating_quality=partial。"""
        r = api.compute_rating("600519", None, make_locks(locked=4))
        assert r["buy_score"] == 100.0
        assert r["rating_quality"] == "partial"

    def test_locks_missing(self):
        """locks 缺失 → 只用 advice，rating_quality=partial。"""
        r = api.compute_rating("600519", make_advice(100), None)
        assert r["buy_score"] == 100.0
        assert r["rating_quality"] == "partial"

    def test_both_missing(self):
        """两个来源都缺失 → rating_quality=insufficient，分数为 null。"""
        r = api.compute_rating("600519", None, None)
        assert r["rating_quality"] == "insufficient"
        assert r["buy_score"] is None
        assert r["sell_score"] is None
        assert r["buy_rating"] is None

    def test_advice_insufficient_quality(self):
        """advice signal_quality=insufficient → 不参与加权。"""
        r = api.compute_rating("600519", make_advice(100, quality="insufficient"),
                               make_locks(locked=4))
        assert r["rating_quality"] == "partial"
        assert r["buy_score"] == 100.0  # 仅 locks 分量


# ---------------------------------------------------------------------------
# 4. 过热否决
# ---------------------------------------------------------------------------
class TestOverheat:
    def test_overheat_downgrades_buy_rating(self):
        """overheat=true → 买入评级降一档，分数不变。"""
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4, overheat=True),
                               make_chan(trend="up", position="above", segment="up",
                                         divergence="bottom"))
        assert r["buy_score"] == 98.75
        assert r["buy_rating"] == "buy"  # strong_buy 降一档
        assert r["overheat"] is True

    def test_no_overheat_keeps_rating(self):
        """overheat=false → 评级不变。"""
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4, overheat=False),
                               make_chan(trend="up", position="above", segment="up",
                                         divergence="bottom"))
        assert r["buy_rating"] == "strong_buy"


# ---------------------------------------------------------------------------
# 5. get_snapshot 集成
# ---------------------------------------------------------------------------
class TestSnapshotIntegration:
    def test_snapshot_has_rating(self, monkeypatch):
        """get_snapshot 返回含 rating 键，data_quality 有 rating 键。"""
        import numpy as np

        dates = pd.bdate_range(end="2026-11-06", periods=80)
        t = np.arange(80)
        closes = 10 + 1.5 * np.sin(t / 6.0) + 0.01 * t
        df = pd.DataFrame({
            "date": dates.strftime("%Y-%m-%d"),
            "open": closes * 0.995, "high": closes * 1.02,
            "low": closes * 0.98, "close": closes,
            "volume": 1e6, "amount": 1e6 * closes, "turnover": 3.0,
        })
        monkeypatch.setattr(api, "get_kline", lambda symbol, days=120: df)
        monkeypatch.setattr(api, "get_cyq", lambda symbol: pd.DataFrame())
        monkeypatch.setattr(api, "_get_stock_name", lambda symbol: "测试股")

        snap = api.get_snapshot("600519", days=80, sections=["kline"])
        assert "rating" in snap
        assert snap["rating"] is not None
        assert "buy_score" in snap["rating"]
        assert "sell_score" in snap["rating"]
        assert "buy_rating" in snap["rating"]
        assert "sell_rating" in snap["rating"]
        assert "rating_quality" in snap["rating"]
        assert "rating" in snap["data_quality"]

    def test_snapshot_rating_none_when_no_kline(self, monkeypatch):
        """无 kline 时 rating 仍存在但 quality=insufficient。"""
        monkeypatch.setattr(api, "get_kline", lambda symbol, days=120: pd.DataFrame())
        monkeypatch.setattr(api, "get_cyq", lambda symbol: pd.DataFrame())
        monkeypatch.setattr(api, "_get_stock_name", lambda symbol: "测试股")

        snap = api.get_snapshot("600519", days=80, sections=["kline"])
        assert snap["rating"] is not None
        assert snap["rating"]["rating_quality"] == "insufficient"
        assert snap["data_quality"].get("rating") == "insufficient"


# ---------------------------------------------------------------------------
# 6. 缠论（chan）分量
# ---------------------------------------------------------------------------
class TestChanComponent:
    def test_chan_score_neutral(self):
        """无趋势/无中枢/无背驰/无线段 → 原始 0 → 归一 50。"""
        ch = {"quality": "ok", "bi": [{"end_price": 10.0}], "trend": None,
              "centers": [], "segments": [], "divergence": {}}
        comp = api._chan_rating_score(ch)
        assert comp["score"] == 0.0
        assert comp["normalized"] == 50.0

    def test_chan_score_bullish_stack(self):
        """趋势 up +15、中枢上方 +10、底背驰 +10、线段 up +10 → 原始 45 → 归一 95。"""
        comp = api._chan_rating_score(
            make_chan(trend="up", position="above", segment="up", divergence="bottom"))
        assert comp["score"] == 45.0
        assert comp["normalized"] == 95.0
        assert comp["position"] == "above"
        assert comp["divergence"] == "bottom"

    def test_chan_score_bearish_stack(self):
        """趋势 down −15、中枢下方 −10、顶背驰 −10、线段 down −10 → 原始 −45 → 归一 5。"""
        comp = api._chan_rating_score(
            make_chan(trend="down", position="below", segment="down", divergence="top"))
        assert comp["score"] == -45.0
        assert comp["normalized"] == 5.0

    def test_chan_score_insufficient_returns_none(self):
        """quality=insufficient 或无笔 → 返回 None（不参与加权）。"""
        assert api._chan_rating_score({"quality": "insufficient", "bi": []}) is None
        assert api._chan_rating_score({"quality": "ok", "bi": []}) is None
        assert api._chan_rating_score(None) is None

    def test_chan_weight_in_composite(self):
        """buy_score = 0.45×advice + 0.30×locks + 0.25×chan。"""
        r = api.compute_rating("600519", make_advice(0), make_locks(locked=2, unlocked=2),
                               make_chan(trend="up", position="inside", segment="up"))
        # advice 归一 50；locks 归一 50；chan 原始 25 → 归一 75
        expected = 0.45 * 50 + 0.30 * 50 + 0.25 * 75
        assert abs(r["buy_score"] - expected) < 0.01
        assert r["components"]["chan"]["normalized"] == 75.0

    def test_chan_missing_degrades_to_partial(self):
        """缺 chan → 只用 advice+locks，rating_quality=partial。"""
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4), None)
        assert r["rating_quality"] == "partial"
        assert r["buy_score"] == 100.0
        assert r["components"]["chan"]["normalized"] is None

    def test_chan_only_available(self):
        """只有 chan 可用 → 仍可出分，rating_quality=partial。"""
        r = api.compute_rating("600519", None, None,
                               make_chan(trend="up", position="above", segment="up",
                                         divergence="bottom"))
        assert r["rating_quality"] == "partial"
        assert r["buy_score"] == 95.0

    def test_three_sources_ok(self):
        """三个来源都可用 → rating_quality=ok。"""
        r = api.compute_rating("600519", make_advice(0), make_locks(locked=2, unlocked=2),
                               make_chan())
        assert r["rating_quality"] == "ok"


# ---------------------------------------------------------------------------
# 7. 背驰：只计分（±10 计入 chan 分量），不再额外降档
# ---------------------------------------------------------------------------
class TestDivergenceVeto:
    def test_top_divergence_scores_only(self):
        """顶背驰 → 只通过 chan 分量 −10 分体现，不再额外降档；divergence_veto 仅记录方向。"""
        # 顶背驰 −10 已计入 chan 分量：chan = 0+15+10−10+10 = 25 → 归一 75
        # buy_score = 0.45×100 + 0.30×100 + 0.25×75 = 93.75 → strong_buy（不降档）
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4),
                               make_chan(trend="up", position="above", segment="up",
                                         divergence="top"))
        assert r["divergence_veto"] == "top"
        assert r["buy_score"] == 93.75
        assert r["buy_rating"] == "strong_buy"
    def test_bottom_divergence_scores_only(self):
        """底背驰 → 只通过 chan 分量 +10 分体现，不再额外降档。"""
        # 底背驰 +10 已计入 chan 分量：chan = 0−15−10+10−10 = −25 → 归一 25
        # buy_score = 0.45×0 + 0.30×0 + 0.25×25 = 6.25 → sell_score = 93.75
        r = api.compute_rating("600519", make_advice(-100), make_locks(unlocked=4),
                               make_chan(trend="down", position="below", segment="down",
                                         divergence="bottom"))
        assert r["divergence_veto"] == "bottom"
        assert r["sell_score"] == 93.75
        assert r["sell_rating"] == "strong_buy"  # 卖出评级满分档（不降档）
    def test_no_divergence_no_veto(self):
        """无背驰 → divergence_veto=None。"""
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4),
                               make_chan(trend="up", position="above", segment="up"))
        assert r["divergence_veto"] is None
        assert r["buy_rating"] == "strong_buy"
    def test_overheat_and_divergence_stack(self):
        """过热 + 顶背驰 → 只有过热降一档，背驰不再叠加降档。"""
        r = api.compute_rating("600519", make_advice(100), make_locks(locked=4, overheat=True),
                               make_chan(trend="up", position="above", segment="up",
                                         divergence="top"))
        assert r["buy_rating"] == "buy"  # strong_buy → buy（仅过热一档）
