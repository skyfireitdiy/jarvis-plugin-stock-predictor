# -*- coding: utf-8 -*-
"""
stock-predictor 插件数据层（运行于 gateway，供 Agent 工具与前端调用）。

设计原则：**本模块只负责"取数据"与"算指标"，不做任何主观判断。**
所有打分、权重、方向判定、涨跌幅区间、置信度均由 Agent（大模型）基于
本模块提供的原始数据自行分析得出。理由：
  1. 大模型能理解语义（新闻、题材、盘口异动），规则引擎只能做关键词计数；
  2. 分析口径可随市场环境调整，无需改代码；
  3. 避免"规则结论"束缚 Agent 的判断。

职责：
  1. A股数据接入（akshare 多源：东财主源 + 新浪/腾讯备用源，含缓存/重试/降级）
  2. 技术指标计算（MA/MACD/RSI/BOLL/量比/换手/ATR）——纯数学计算，不含判断
  3. 盘中实时快照（新浪分时主源 + 腾讯逐笔备用）
  4. get_snapshot() 汇总全部原始数据，一次性交给 Agent
  5. get_snapshot_json() 同上但纯 JSON 化，供前端侧边栏展示

安全边界：本文件属于插件私有功能，不直接暴露给 Agent；
仅 PUBLIC_FUNCTIONS 白名单内的函数可被 gateway 前端代理调用。
"""
import time
import math
import threading
import datetime as dt
from functools import wraps

import numpy as np
import pandas as pd

try:
    import akshare as ak
except Exception:  # pragma: no cover
    ak = None
try:
    import requests as _requests
except Exception:  # pragma: no cover
    _requests = None

# ---------------------------------------------------------------------------
# 常量与配置
# ---------------------------------------------------------------------------
DISCLAIMER = (
    "⚠️ 以上数据仅为公开行情信息的客观汇总，不构成任何投资建议。"
    "股市有风险，入市需谨慎，据此操作盈亏自负。"
)

# 缓存 TTL（秒）
CACHE_TTL = {
    "kline": 30 * 60,       # K线 30 分钟
    "fund_flow": 20 * 60,   # 主力资金 20 分钟
    "index": 20 * 60,       # 大盘指数 20 分钟
    "news": 10 * 60,        # 新闻 10 分钟
    "zt_pool": 15 * 60,     # 涨停池 15 分钟
    "margin": 60 * 60,      # 两融 1 小时
    "unlock": 60 * 60,      # 解禁 1 小时
    "north": 30 * 60,       # 北向 30 分钟
    "intraday": 45,         # 盘中分时 45 秒（1 分钟数据更新粒度，45s 内重复请求无意义）
}

_cache = {}
_cache_lock = threading.Lock()

# 注：同花顺全市场资金流快照(stock_fund_flow_individual)内部需翻 100+ 页爬全市场
# 5000+ 行，实测约 60s+，且会抢占网络拖慢其它请求，故不纳入自动降级路径。
# 东财资金流失败时直接返回空，由 Agent 自行判断"资金数据缺失"。
# 全市场类数据模块级缓存（北向/两融/涨停池/指数/解禁），避免批量场景逐只重复请求
_margin_cache = {"data": None, "ts": 0}
_north_cache = {"data": None, "ts": 0}
_zt_cache = {"data": None, "ts": 0}
_index_cache = {"data": None, "ts": 0}
_unlock_cache = {"data": None, "ts": 0}
_kline_cache = {"data": {}}  # code -> {"df": DataFrame, "ts": float}
_intraday_cache = {"data": {}, "ts": {}}  # code -> snapshot dict, TTL 45s（仅盘中缓存）
_news_cache = {"data": {}, "ts": {}}  # code -> DataFrame, TTL 5min
_name_cache = {"data": {}, "ts": {}}  # code -> 股票名称(str)，TTL 24h（名称几乎不变）

# 单只股票快照构建锁：get_snapshot 是同步阻塞函数（约 10s），而 gateway 的
# function-call 端点直接在当前事件循环里同步执行它。若前端同时发起两次快照请求
# （如连点两只自选股），第二个请求会阻塞整个网关事件循环，表现为"网关卡死"。
# 这里用锁把并发快照串行化，后来者立即返回 busy，避免长时间占用事件循环。
_snapshot_lock = threading.Lock()

# 快照分块与依赖关系（供 get_snapshot 按需取数，避免只取一个维度却拉全部数据）
SNAPSHOT_SECTIONS = (
    "kline", "intraday", "fund_flow", "index", "zt_pool",
    "news", "margin", "north_flow", "unlock", "cyq",
)
# 各分块依赖的其它分块（如资金面需要北向资金；筹码分布依赖日K）
SECTION_DEPS = {
    "fund": ("fund_flow", "north_flow"),
    "cyq": ("kline", "cyq"),
    "chips": ("kline", "cyq"),
}


# ---------------------------------------------------------------------------
# 工具函数：缓存 / 重试 / 归一化
# ---------------------------------------------------------------------------
def cached(key_type, key_extra=""):
    """带 TTL 的内存缓存装饰器。"""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            extra = key_extra
            if not extra and len(args) > 1:
                extra = str(args[1])
            cache_key = f"{key_type}:{extra}"
            now = time.time()
            with _cache_lock:
                hit = _cache.get(cache_key)
                if hit and now - hit[0] < CACHE_TTL.get(key_type, 300):
                    return hit[1]
            result = fn(*args, **kwargs)
            if result is not None and not (hasattr(result, "empty") and result.empty):
                with _cache_lock:
                    _cache[cache_key] = (now, result)
            return result
        return wrapper
    return deco


def with_retry(times=3, delay=1.5):
    """简单重试装饰器，捕获异常后重试。"""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            last = None
            for i in range(times):
                try:
                    return fn(*args, **kwargs)
                except Exception as e:  # noqa: BLE001
                    last = e
                    if i < times - 1:
                        time.sleep(delay)
            raise last
        return wrapper
    return deco


def _parse_money(s):
    """解析中文金额字符串为数值（元），支持 '2.02亿' / '8887.50万' / '1234'。"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    t = str(s).strip().replace(",", "")
    try:
        if t.endswith("亿"):
            return float(t[:-1]) * 1e8
        if t.endswith("万"):
            return float(t[:-1]) * 1e4
        return float(t)
    except Exception:  # noqa: BLE001
        return None


def norm_symbol(symbol):
    """把 '600519' / 'sh600519' / '600519.SH' 归一化为纯 6 位代码。"""
    s = str(symbol).strip().upper()
    for suf in (".SH", ".SZ", ".BJ"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    for pre in ("SH", "SZ", "BJ"):
        if s.startswith(pre):
            s = s[len(pre):]
    return s.zfill(6)


def exchange_prefix(symbol):
    """返回新浪源所需的交易所前缀，如 600519 -> sh600519。"""
    s = norm_symbol(symbol)
    if s.startswith(("6", "9")):
        return "sh" + s
    if s.startswith(("4", "8")):
        return "bj" + s
    return "sz" + s


def _get_stock_name(symbol):
    """获取 A 股股票名称（新浪 hq.sinajs.cn 单只实时行情，极轻量 0.02s）。

    返回格式：var hq_str_sh600519="贵州茅台,1363.000,..."，首字段即名称。
    带模块级缓存（名称几乎不变，TTL 24h）。失败返回 None，不抛异常。
    """
    code = norm_symbol(symbol)
    now = time.time()
    if code in _name_cache["data"] and now - _name_cache["ts"].get(code, 0) < 24 * 3600:
        return _name_cache["data"][code]
    if _requests is None:
        return None
    try:
        r = _requests.get(
            "https://hq.sinajs.cn/list=" + exchange_prefix(code),
            headers={
                "Referer": "https://finance.sina.com.cn",
                "User-Agent": "Mozilla/5.0",
            },
            timeout=5,
        )
        if r.status_code == 200:
            # 形如 var hq_str_sh600519="贵州茅台,1363.000,...";
            text = r.text
            start = text.find('"')
            end = text.rfind('"')
            if start != -1 and end > start:
                fields = text[start + 1 : end].split(",")
                name = fields[0].strip() if fields else ""
                if name:
                    _name_cache["data"][code] = name
                    _name_cache["ts"][code] = now
                    return name
    except Exception:  # noqa: BLE001
        pass
    return None


def _safe_float(v, ndigits=None):
    """把任意值安全转为 float，NaN/None/异常返回 None。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, ndigits) if ndigits is not None else f


# ---------------------------------------------------------------------------
# 交易时段判定
# ---------------------------------------------------------------------------
def is_trading_session(now=None):
    """判断当前是否 A 股盘中，返回 (是否盘中, session_state)。

    session_state 枚举：
      pre_open    开盘前（< 09:30）
      trading     连续竞价（09:30-11:30, 13:00-15:00）
      lunch_break 午间休市（11:30-13:00）—— 仍视为盘中，数据是当天的
      closed      收盘后（>= 15:00）或周末
      no_data     数据校验失败（节假日/停牌），由 get_intraday 兜底设置

    注意：本函数只做本地时钟判定，无法识别法定节假日；
    节假日由 get_intraday 的分时数据末行日期校验兜底。
    """
    if now is None:
        now = dt.datetime.now()
    # 周末
    if now.weekday() >= 5:
        return False, "closed"
    t = now.time()
    t_0930 = dt.time(9, 30)
    t_1130 = dt.time(11, 30)
    t_1300 = dt.time(13, 0)
    t_1500 = dt.time(15, 0)
    if t < t_0930:
        return False, "pre_open"
    if t < t_1130:
        return True, "trading"
    if t < t_1300:
        return True, "lunch_break"
    if t < t_1500:
        return True, "trading"
    return False, "closed"


def _calc_trade_minutes(now=None):
    """计算当前已交易分钟数（午休不计，上限 240）。"""
    if now is None:
        now = dt.datetime.now()
    t = now.time()
    minutes = 0
    # 上午 09:30-11:30
    if t > dt.time(9, 30):
        end_am = min(t, dt.time(11, 30))
        minutes += max(0, int((dt.datetime.combine(dt.date.today(), end_am)
                               - dt.datetime.combine(dt.date.today(), dt.time(9, 30))).total_seconds() // 60))
    # 下午 13:00-15:00
    if t > dt.time(13, 0):
        end_pm = min(t, dt.time(15, 0))
        minutes += max(0, int((dt.datetime.combine(dt.date.today(), end_pm)
                               - dt.datetime.combine(dt.date.today(), dt.time(13, 0))).total_seconds() // 60))
    return min(240, minutes)


# ---------------------------------------------------------------------------
# 盘中实时数据层
# ---------------------------------------------------------------------------
def _intraday_unavailable(code, session_state, reason):
    """构造 available=False 的盘中快照。"""
    return {
        "available": False,
        "reason": reason,
        "symbol": code,
        "session_state": session_state,
        "trade_date": None,
        "updated_at": None,
        "source": None,
        "partial": False,
        "prev_close": None,
        "price": None,
        "chg_pct": None,
        "open": None,
        "high": None,
        "low": None,
        "vwap": None,
        "chg_vs_open": None,
        "chg_vs_vwap": None,
        "pos_in_range": None,
        "vol_ratio_intraday": None,
        "mom30": None,
        "trade_minutes": 0,
        "amplitude": None,
    }


def _get_prev_close_and_volma5(code, trade_date=None):
    """从日K取昨收与 5 日均量。

    注意：不同数据源行为不一致——新浪日K盘中通常不含当日，但东财日K盘中
    可能已含当日（当日为未完成K线）。因此**不能假设末行即昨收**，必须按
    trade_date 显式排除当日，否则 prev_close 会被取成现价，导致 chg_pct≈0。
    """
    prev_close, vol_ma5 = None, None
    try:
        k = get_kline(code, 30)
        if k is not None and not k.empty:
            kk = k.copy()
            if "date" in kk.columns:
                kk["_d"] = pd.to_datetime(kk["date"], errors="coerce").dt.date
                if trade_date is not None:
                    kk = kk[kk["_d"] < trade_date]
                elif len(kk) >= 2:
                    # 未指定交易日时，若末行日期 >= 今天，视为当日未完成K线并剔除
                    kk = kk[kk["_d"] < dt.date.today()]
            if not kk.empty:
                prev_close = _safe_float(kk["close"].iloc[-1])
                if len(kk) >= 5:
                    vol_ma5 = _safe_float(kk["volume"].tail(5).mean())
    except Exception:  # noqa: BLE001
        pass
    return prev_close, vol_ma5


def _intraday_from_minute(code, df):
    """由新浪分时 DataFrame 计算完整盘中快照。"""
    today = dt.date.today()
    df = df.copy()
    df["day"] = pd.to_datetime(df["day"], errors="coerce")
    df = df.dropna(subset=["day"])
    if df.empty:
        return None
    trade_date = df["day"].dt.date.max()
    if trade_date != today:
        return None  # 非交易日/停牌，交由调用方处理
    cur = df[df["day"].dt.date == trade_date].copy()
    if cur.empty:
        return None
    # 注意：新浪分时的 volume/amount 列是**字符串**，必须先转数值，
    # 否则 sum() 会做字符串拼接，导致 VWAP / 盘中量比出现荒谬值（如量比 131）。
    for c in ("open", "high", "low", "close", "volume", "amount"):
        if c in cur.columns:
            cur[c] = pd.to_numeric(cur[c], errors="coerce")
    cur = cur.dropna(subset=["close"])
    if cur.empty:
        return None

    prev_close, vol_ma5 = _get_prev_close_and_volma5(code, trade_date)
    price = _safe_float(cur["close"].iloc[-1])
    openp = _safe_float(cur["open"].iloc[0])
    high = _safe_float(cur["high"].max())
    low = _safe_float(cur["low"].min())
    vol_sum = _safe_float(cur["volume"].sum())
    amt_sum = _safe_float(cur["amount"].sum())
    vwap = (amt_sum / vol_sum) if (vol_sum and vol_sum > 0 and amt_sum) else None

    chg_pct = ((price / prev_close - 1) * 100) if (price and prev_close) else None
    chg_vs_open = ((price / openp - 1) * 100) if (price and openp) else None
    chg_vs_vwap = ((price / vwap - 1) * 100) if (price and vwap) else None
    if high is not None and low is not None and price is not None:
        pos_in_range = 50.0 if high == low else (price - low) / (high - low) * 100
    else:
        pos_in_range = None
    amplitude = ((high - low) / prev_close * 100) if (high is not None and low is not None and prev_close) else None

    trade_minutes = _calc_trade_minutes()
    vol_ratio_intraday = None
    if vol_sum and vol_ma5 and vol_ma5 > 0 and trade_minutes > 0:
        vol_ratio_intraday = vol_sum / (vol_ma5 * trade_minutes / 240.0)

    mom30 = None
    if len(cur) >= 31:
        p30 = _safe_float(cur["close"].iloc[-31])
        if p30 and price:
            mom30 = (price / p30 - 1) * 100

    _, session_state = is_trading_session()
    return {
        "available": True,
        "reason": None,
        "symbol": code,
        "session_state": session_state,
        "trade_date": str(trade_date),
        "updated_at": cur["day"].iloc[-1].strftime("%H:%M:%S"),
        "source": "sina_minute",
        "partial": False,
        "prev_close": _safe_float(prev_close, 2),
        "price": _safe_float(price, 2),
        "chg_pct": _safe_float(chg_pct, 2),
        "open": _safe_float(openp, 2),
        "high": _safe_float(high, 2),
        "low": _safe_float(low, 2),
        "vwap": _safe_float(vwap, 3),
        "chg_vs_open": _safe_float(chg_vs_open, 2),
        "chg_vs_vwap": _safe_float(chg_vs_vwap, 2),
        "pos_in_range": _safe_float(pos_in_range, 1),
        "vol_ratio_intraday": _safe_float(vol_ratio_intraday, 2),
        "mom30": _safe_float(mom30, 2),
        "trade_minutes": trade_minutes,
        "amplitude": _safe_float(amplitude, 2),
    }


def _intraday_from_tick(code, df):
    """由腾讯逐笔 DataFrame 计算精简盘中快照（仅最新价，其余字段 None）。"""
    today = dt.date.today()
    if df is None or df.empty:
        return None
    # 腾讯逐笔列：成交时间/成交价格/价格变动/成交量/成交额/性质
    price_col = "成交价格" if "成交价格" in df.columns else None
    if price_col is None:
        return None
    price = _safe_float(pd.to_numeric(df[price_col], errors="coerce").dropna().iloc[-1]) \
        if pd.to_numeric(df[price_col], errors="coerce").notna().any() else None
    if price is None:
        return None
    updated_at = None
    if "成交时间" in df.columns:
        t = str(df["成交时间"].iloc[-1]).strip()
        updated_at = t if ":" in t else None
    prev_close, _ = _get_prev_close_and_volma5(code)
    chg_pct = ((price / prev_close - 1) * 100) if (price and prev_close) else None
    _, session_state = is_trading_session()
    return {
        "available": True,
        "reason": None,
        "symbol": code,
        "session_state": session_state,
        "trade_date": str(today),
        "updated_at": updated_at,
        "source": "tencent_tick",
        "partial": True,
        "prev_close": _safe_float(prev_close, 2),
        "price": _safe_float(price, 2),
        "chg_pct": _safe_float(chg_pct, 2),
        "open": None,
        "high": None,
        "low": None,
        "vwap": None,
        "chg_vs_open": None,
        "chg_vs_vwap": None,
        "pos_in_range": None,
        "vol_ratio_intraday": None,
        "mom30": None,
        "trade_minutes": _calc_trade_minutes(),
        "amplitude": None,
    }


def get_intraday(symbol):
    """盘中实时快照（主源新浪分时，降级腾讯逐笔）。

    非盘中（pre_open/closed）直接返回 available=False，不请求不缓存。
    盘中数据缓存 45s（1 分钟数据更新粒度，45s 内重复请求无意义）。
    """
    code = norm_symbol(symbol)
    in_session, session_state = is_trading_session()
    if not in_session:
        return _intraday_unavailable(code, session_state, "非交易时段")

    # 缓存命中
    now_ts = time.time()
    cached = _intraday_cache["data"].get(code)
    if cached is not None and now_ts - _intraday_cache["ts"].get(code, 0) < CACHE_TTL["intraday"]:
        return cached

    if ak is None:
        return _intraday_unavailable(code, "no_data", "akshare 不可用")

    prefixed = exchange_prefix(code)

    # 主源：新浪分时
    try:
        df = with_retry(1, 0.5)(ak.stock_zh_a_minute)(
            symbol=prefixed, period="1", adjust=""
        )
        snap = _intraday_from_minute(code, df) if df is not None and not df.empty else None
        if snap is not None:
            _intraday_cache["data"][code] = snap
            _intraday_cache["ts"][code] = now_ts
            return snap
        # 数据末行不是今天 → 非交易日/停牌
        return _intraday_unavailable(code, "no_data", "非交易日或停牌")
    except Exception:  # noqa: BLE001
        pass

    # 降级：腾讯逐笔（仅最新价）
    try:
        df = with_retry(1, 0.5)(ak.stock_zh_a_tick_tx_js)(symbol=prefixed)
        snap = _intraday_from_tick(code, df)
        if snap is not None:
            _intraday_cache["data"][code] = snap
            _intraday_cache["ts"][code] = now_ts
            return snap
    except Exception:  # noqa: BLE001
        pass

    return _intraday_unavailable(code, "no_data", "盘中数据源均不可用")


# ---------------------------------------------------------------------------
# 数据接入层（多源降级）
# ---------------------------------------------------------------------------
def get_kline(symbol, days=120):
    """获取日K线。优先东财源(stock_zh_a_hist)，失败降级新浪源(stock_zh_a_daily)。

    统一列：date, open, high, low, close, volume, amount, turnover
    带模块级缓存，同一次运行内对同一代码只拉一次。
    """
    if ak is None:
        return pd.DataFrame()
    code = norm_symbol(symbol)
    now = time.time()
    if _kline_cache["data"].get(code) is not None and now - _kline_cache["data"][code]["ts"] < CACHE_TTL["kline"]:
        return _kline_cache["data"][code]["df"].tail(days).reset_index(drop=True)
    end = dt.date.today()
    start = end - dt.timedelta(days=int(days * 1.7) + 30)
    s, e = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")

    # 东财主源（当前东财常限流，重试1次快速失败，直接降级新浪）
    try:
        df = with_retry(1, 0.5)(ak.stock_zh_a_hist)(
            symbol=code, period="daily", start_date=s, end_date=e, adjust="qfq"
        )
        if df is not None and not df.empty:
            df = df.rename(columns={
                "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
                "最低": "low", "成交量": "volume", "成交额": "amount",
                "换手率": "turnover",
            })
            df = df[["date", "open", "close", "high", "low", "volume", "amount", "turnover"]]
            df["turnover"] = pd.to_numeric(df["turnover"], errors="coerce")
            # 东财源"成交量"单位为"手"（1手=100股），统一转为"股"，
            # 与新浪源口径一致，保证 CYC=成交额/成交量 的成本均线数值正确。
            df["volume"] = pd.to_numeric(df["volume"], errors="coerce") * 100
            _kline_cache["data"][code] = {"df": df, "ts": now}
            return df.tail(days).reset_index(drop=True)
    except Exception:  # noqa: BLE001
        pass

    # 新浪备用源
    try:
        df = with_retry(1, 0.5)(ak.stock_zh_a_daily)(
            symbol=exchange_prefix(code), start_date=s, end_date=e, adjust="qfq"
        )
        if df is not None and not df.empty:
            df = df.reset_index(drop=True)
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            # 新浪源 turnover 为小数（0.0031=0.31%），统一转成与东财一致的百分数口径
            if "turnover" not in df.columns:
                df["turnover"] = np.nan
            else:
                df["turnover"] = pd.to_numeric(df["turnover"], errors="coerce") * 100
            _kline_cache["data"][code] = {"df": df, "ts": now}
            return df.tail(days).reset_index(drop=True)
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


def get_kline_json(symbol, days=120):
    """K线数据（JSON 版，供前端图表绘制）。

    get_kline 返回 pandas DataFrame，无法经 function-call 端点 JSON 序列化
    （后端只对 dict 返回值做处理），故此处转为纯 dict 结构。
    成功返回 records 数组，date 统一为 "YYYY-MM-DD" 字符串。
    """
    code = norm_symbol(symbol)
    df = get_kline(code, days)
    if df is None or df.empty:
        return {
            "success": False,
            "error": f"无法获取股票 {code} 的K线数据（数据源均不可用或代码无效）",
        }
    records = []
    for _, row in df.iterrows():
        records.append({
            "date": str(row.get("date", ""))[:10],
            "open": round(float(row.get("open")), 2) if pd.notna(row.get("open")) else None,
            "close": round(float(row.get("close")), 2) if pd.notna(row.get("close")) else None,
            "high": round(float(row.get("high")), 2) if pd.notna(row.get("high")) else None,
            "low": round(float(row.get("low")), 2) if pd.notna(row.get("low")) else None,
            "volume": int(row.get("volume")) if pd.notna(row.get("volume")) else None,
            "amount": round(float(row.get("amount")), 0) if pd.notna(row.get("amount")) else None,
            "turnover": round(float(row.get("turnover")), 2) if pd.notna(row.get("turnover")) else None,
        })
    return {"success": True, "symbol": code, "days": len(records), "kline": records}


def get_fund_flow(symbol, days=10):
    """主力资金流向。东财源(stock_individual_fund_flow)，失败返回空。

    东财源返回历史趋势（含主力净流入净占比）；失败时资金维度中性处理。
    注：曾尝试降级同花顺全市场快照，但该接口需翻 100+ 页爬全市场（约 60s+），
    不适合做自动降级源，故东财失败直接返回空。
    """
    if ak is None:
        return pd.DataFrame()
    code = norm_symbol(symbol)
    market = "sh" if code.startswith(("6", "9")) else "sz"

    # 东财主源（历史趋势，快速重试1次）
    try:
        df = with_retry(1, 0.5)(ak.stock_individual_fund_flow)(stock=code, market=market)
        if df is not None and not df.empty:
            return df.tail(days).reset_index(drop=True)
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


def get_index_kline(symbol="sh000001", days=60):
    """大盘指数日K（默认上证指数）。模块级缓存避免 daily_report 逐只重复请求。"""
    if ak is None:
        return pd.DataFrame()
    now = time.time()
    if _index_cache["data"] is not None and now - _index_cache["ts"] < CACHE_TTL["kline"]:
        return _index_cache["data"].tail(days).reset_index(drop=True)
    try:
        df = with_retry(2, 1.0)(ak.stock_zh_index_daily)(symbol=symbol)
        if df is not None and not df.empty:
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            _index_cache["data"] = df
            _index_cache["ts"] = now
            return df.tail(days).reset_index(drop=True)
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


def get_zt_pool(date=""):
    """涨停股池（当日涨停家数/强度），失败返回空。模块级缓存避免重复请求。"""
    if ak is None:
        return pd.DataFrame()
    if not date:
        date = dt.date.today().strftime("%Y%m%d")
    now = time.time()
    if _zt_cache["data"] is not None and now - _zt_cache["ts"] < CACHE_TTL["zt_pool"]:
        return _zt_cache["data"]
    try:
        df = with_retry(2, 1.0)(ak.stock_zt_pool_em)(date=date)
        if df is not None and not df.empty:
            _zt_cache["data"] = df
            _zt_cache["ts"] = now
        return df if df is not None else pd.DataFrame()
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


_news_cache = {"data": {}, "ts": {}}  # code -> DataFrame, TTL 5min，避免同代码重复拉取


def get_news(symbol, limit=10):
    """个股新闻（标题+内容+来源+时间），失败返回空。模块级缓存避免重复请求。"""
    if ak is None:
        return pd.DataFrame()
    code = norm_symbol(symbol)
    now = time.time()
    if code in _news_cache["data"] and now - _news_cache["ts"].get(code, 0) < 5 * 60:
        return _news_cache["data"][code]
    try:
        df = with_retry(2, 1.0)(ak.stock_news_em)(symbol=code)
        if df is not None and not df.empty:
            df = df.head(limit)
            _news_cache["data"][code] = df
            _news_cache["ts"][code] = now
            return df
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


def get_margin():
    """两市融资融券余额（沪市口径），失败返回空。模块级缓存避免重复请求。"""
    if ak is None:
        return pd.DataFrame()
    now = time.time()
    if _margin_cache["data"] is not None and now - _margin_cache["ts"] < CACHE_TTL["margin"]:
        return _margin_cache["data"]
    try:
        df = with_retry(2, 1.0)(ak.macro_china_market_margin_sh)()
        df = df.tail(10).reset_index(drop=True)
        _margin_cache["data"] = df
        _margin_cache["ts"] = now
        return df
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def get_north_flow():
    """北向资金汇总，失败返回空。模块级缓存避免重复请求。"""
    if ak is None:
        return pd.DataFrame()
    now = time.time()
    if _north_cache["data"] is not None and now - _north_cache["ts"] < CACHE_TTL["north"]:
        return _north_cache["data"]
    try:
        df = with_retry(2, 1.0)(ak.stock_hsgt_fund_flow_summary_em)()
        _north_cache["data"] = df
        _north_cache["ts"] = now
        return df
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


_unlock_cache = {"data": None, "ts": 0}


def get_unlock(symbol):
    """限售解禁明细（未来60天），失败返回空。底层为全市场明细，模块级缓存避免重复拉取。"""
    if ak is None:
        return pd.DataFrame()
    now = time.time()
    if _unlock_cache["data"] is not None and now - _unlock_cache["ts"] < CACHE_TTL["unlock"]:
        df = _unlock_cache["data"]
        code = norm_symbol(symbol)
        return df[df["股票代码"].astype(str).str.zfill(6) == code] if df is not None and not df.empty else pd.DataFrame()
    try:
        start = dt.date.today().strftime("%Y%m%d")
        end = (dt.date.today() + dt.timedelta(days=60)).strftime("%Y%m%d")
        df = with_retry(2, 1.0)(ak.stock_restricted_release_detail_em)(
            start_date=start, end_date=end
        )
        if df is not None and not df.empty:
            _unlock_cache["data"] = df
            _unlock_cache["ts"] = now
            code = norm_symbol(symbol)
            return df[df["股票代码"].astype(str).str.zfill(6) == code]
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


# ---------------------------------------------------------------------------
# 技术指标计算（纯数学，不含任何判断）
# ---------------------------------------------------------------------------
def _calc_indicators(df):
    """在日K基础上追加技术指标列。"""
    if df is None or df.empty:
        return df
    out = df.copy()
    for c in ("open", "close", "high", "low", "volume", "amount"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce")
    for n in (5, 10, 20, 60):
        out[f"ma{n}"] = out["close"].rolling(n).mean()
    # 涨跌幅（百分数口径，相对前一交易日收盘）
    out["chg_pct"] = (out["close"] / out["close"].shift(1) - 1) * 100
    # MACD
    ema12 = out["close"].ewm(span=12, adjust=False).mean()
    ema26 = out["close"].ewm(span=26, adjust=False).mean()
    out["dif"] = ema12 - ema26
    out["dea"] = out["dif"].ewm(span=9, adjust=False).mean()
    out["macd"] = (out["dif"] - out["dea"]) * 2
    # RSI(14)
    delta = out["close"].diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / (loss.replace(0, np.nan))
    out["rsi14"] = 100 - 100 / (1 + rs)
    # BOLL(20, 2)
    out["boll_mid"] = out["close"].rolling(20).mean()
    out["boll_std"] = out["close"].rolling(20).std()
    out["boll_up"] = out["boll_mid"] + 2 * out["boll_std"]
    out["boll_low"] = out["boll_mid"] - 2 * out["boll_std"]
    # 量比（当日量 / 前5日均量）
    out["vol_ma5"] = out["volume"].rolling(5).mean()
    out["vol_ratio"] = out["volume"] / out["vol_ma5"].shift(1)
    if "turnover" not in out.columns:
        out["turnover"] = np.nan
    else:
        out["turnover"] = pd.to_numeric(out["turnover"], errors="coerce")
    # 换手率（百分数口径）：5日均换手，判断活跃度
    out["turnover_ma5"] = out["turnover"].rolling(5).mean()
    return out


def _last_row(df):
    """取最后一行的技术指标快照。"""
    if df is None or df.empty:
        return pd.Series(dtype=float)
    return df.iloc[-1]


def _compute_atr(df, n=14):
    """平均真实波幅，用于估计次日涨跌幅区间。"""
    if df is None or len(df) < 3:
        return 1.5
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    atr = tr.rolling(n).mean().iloc[-1]
    return float(atr) if not pd.isna(atr) and atr > 0 else 1.5


# ---------------------------------------------------------------------------
# 筹码分布（CYQ）与 CY* 成本/筹码类指标
# ---------------------------------------------------------------------------
# 说明：CYC/CYS/CYF/CYR/CYD/CYDD/CYMR/CYQK/CYQKR 等指标源自指南针/同花顺的
# "成本-筹码"理论体系，均建立在 CYQ（筹码分布/获利盘）之上。本模块只做
# 纯数学计算，不做任何判断与预测。口径说明：
#   CYC(N)  = 近 N 日成交额之和 / 近 N 日成交量之和（成交量加权成本均线）
#   CYS(N)  = (收盘价 - CYC(N)) / CYC(N) * 100，即价格对成本均线的乖离
#   CYR     = 13 日成本均线当日较昨日的升降幅度（%）
#   CYF     = 市场能量（0-100 人气指标），用获利盘比例与换手率加权近似
#   CYD     = 收盘获利盘 / 每股成交量（承接因子）
#   CYDD    = 收盘获利盘 / 换手率（动态承接因子）
#   CYMR    = (今获利盘 - 昨获利盘) / (今换手 - 昨换手)（筹码承接率）
#   CYQK    = 收盘获利盘 - 开盘获利盘（博弈K线长度，开盘获利盘用昨收近似）
#   CYQKR   = CYQK 的 N 日均值（博弈趋势）
# 获利盘比例（0~1）来自 akshare stock_cyq_em 的"获利比例"列。
_cyq_cache = {"data": {}, "ts": {}}  # code -> DataFrame, TTL 30min

# 筹码分布本地计算参数（腾讯日K源降级时使用）
_CYQ_DECAY = 0.98      # 历史筹码衰减因子（模拟换手衰减，主流软件常用 0.98~1.0）
_CYQ_STEP = 0.05       # 价格网格步长（元）
_CYQ_TX_DAYS = 120     # 腾讯日K回溯天数


def _tx_symbol(symbol):
    """把 6 位代码转为腾讯接口所需的带交易所前缀形式，如 301110 -> sz301110。"""
    code = norm_symbol(symbol)
    if code.startswith(("6", "9")):
        return "sh" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sz" + code


def _fetch_kline_tx(symbol, days=_CYQ_TX_DAYS):
    """从腾讯接口拉取日K（前复权）。

    返回 list[dict]，每项 {date, open, close, high, low, volume}，按日期升序；
    失败返回 []，不抛异常。volume 单位为"手"（腾讯口径，1手=100股），
    筹码分布只用相对比例，单位不影响结果。
    """
    if _requests is None:
        return []
    code = norm_symbol(symbol)
    tx = _tx_symbol(code)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx},day,,,{days},qfq"
    try:
        r = _requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://gu.qq.com/",
            },
            timeout=10,
        )
        if r.status_code != 200:
            return []
        data = r.json()
        node = (data.get("data") or {}).get(tx) or {}
        kl = node.get("qfqday") or node.get("day") or []
        bars = []
        for row in kl:
            try:
                # 字段顺序：[date, open, close, high, low, volume]
                bars.append({
                    "date": str(row[0]),
                    "open": float(row[1]),
                    "close": float(row[2]),
                    "high": float(row[3]),
                    "low": float(row[4]),
                    "volume": float(row[5]),
                })
            except Exception:  # noqa: BLE001
                continue
        bars = [b for b in bars if b["close"] > 0 and b["volume"] > 0]
        return bars
    except Exception:  # noqa: BLE001
        return []


def _calc_cyq_local(bars, decay=_CYQ_DECAY, step=_CYQ_STEP):
    """基于历史日K本地计算筹码分布（三角分布 + 历史衰减）。

    返回与 akshare stock_cyq_em 相同结构的 DataFrame（按日期升序，每根K线一行）：
      日期 / 获利比例(0~1) / 平均成本 / 90成本-低 / 90成本-高 / 90集中度 /
      70成本-低 / 70成本-高 / 70集中度
    数据不足（<2 根K线）返回空 DataFrame。
    """
    cols = [
        "日期", "获利比例", "平均成本",
        "90成本-低", "90成本-高", "90集中度",
        "70成本-低", "70成本-高", "70集中度",
    ]
    if not bars or len(bars) < 2:
        return pd.DataFrame(columns=cols)
    all_lo = min(b["low"] for b in bars)
    all_hi = max(b["high"] for b in bars)
    if all_hi <= all_lo:
        return pd.DataFrame(columns=cols)
    # 价格网格
    prices = []
    p = all_lo
    while p <= all_hi + 1e-9:
        prices.append(round(p, 2))
        p += step
    if not prices:
        return pd.DataFrame(columns=cols)
    n = len(prices)

    def _distribute(lo, hi, vol):
        """三角分布：把当日成交量按三角形权重分配到 [lo, hi] 网格点，峰值在 (lo+hi)/2。"""
        if hi <= lo or vol <= 0:
            return None
        mid = (lo + hi) / 2
        weights = {}
        for pr in prices:
            if pr < lo or pr > hi:
                continue
            if pr <= mid:
                w = (pr - lo) / (mid - lo) if mid > lo else 1.0
            else:
                w = (hi - pr) / (hi - mid) if hi > mid else 1.0
            if w > 0:
                weights[pr] = w
        s = sum(weights.values())
        if s <= 0:
            return None
        return {pr: v / s * vol for pr, v in weights.items()}

    # 逐日累计（含历史衰减）
    chip = {pr: 0.0 for pr in prices}
    for b in bars:
        for pr in chip:
            chip[pr] *= decay
        dist = _distribute(b["low"], b["high"], b["volume"])
        if dist:
            for pr, v in dist.items():
                chip[pr] += v

    total = sum(chip.values())
    if total <= 0:
        return pd.DataFrame(columns=cols)

    def _cost_range(pct):
        """返回累计筹码占比落在 [(1-pct)/2, (1+pct)/2] 的价格区间与集中度。"""
        lo = hi = None
        acc = 0.0
        for pr in prices:
            acc += chip[pr]
            if lo is None and acc >= total * (1 - pct) / 2:
                lo = pr
            if acc >= total * (1 + pct) / 2:
                hi = pr
                break
        if hi is None:
            hi = prices[-1]
        conc = (hi - lo) / (hi + lo) if (lo is not None and hi + lo > 0) else 0.0
        return lo, hi, conc

    lo90, hi90, conc90 = _cost_range(0.90)
    lo70, hi70, conc70 = _cost_range(0.70)

    rows = []
    for b in bars:
        close = b["close"]
        profit = sum(v for pr, v in chip.items() if pr <= close) / total
        avg = sum(pr * v for pr, v in chip.items()) / total
        rows.append({
            "日期": b["date"],
            "获利比例": round(profit, 4),
            "平均成本": round(avg, 2),
            "90成本-低": round(lo90, 2), "90成本-高": round(hi90, 2), "90集中度": round(conc90, 4),
            "70成本-低": round(lo70, 2), "70成本-高": round(hi70, 2), "70集中度": round(conc70, 4),
        })
    df = pd.DataFrame(rows, columns=cols)
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
    return df


def get_cyq(symbol):
    """获取 A 股筹码分布（CYQ）原始数据。

    主路径：东财源（akshare stock_cyq_em）。
    降级路径：东财源失败（接口异常/限流/被屏蔽）时，改用腾讯日K源本地计算
    （三角分布 + 历史衰减），保证筹码类指标（CYQ/CY*）在数据源受限时仍可用。

    返回列：日期 / 获利比例(0~1) / 平均成本 / 90成本-低 / 90成本-高 / 90集中度 /
            70成本-低 / 70成本-高 / 70集中度。
    DataFrame 的 attrs["source"] 标注数据源：eastmoney / tencent_local。
    带模块级缓存（TTL 30min），主路径与降级路径均失败时返回空 DataFrame，不抛异常。
    """
    code = norm_symbol(symbol)
    now = time.time()
    if code in _cyq_cache["data"] and now - _cyq_cache["ts"].get(code, 0) < 30 * 60:
        return _cyq_cache["data"][code]

    # 主路径：东财源
    df = pd.DataFrame()
    source = None
    if ak is not None:
        try:
            df = with_retry(1, 0.5)(ak.stock_cyq_em)(symbol=code, adjust="")
            if df is not None and not df.empty:
                df = df.copy()
                # 统一日期列为字符串，数值列转 float
                if "日期" in df.columns:
                    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                for c in df.columns:
                    if c != "日期":
                        df[c] = pd.to_numeric(df[c], errors="coerce")
                source = "eastmoney"
            else:
                df = pd.DataFrame()
        except Exception:  # noqa: BLE001
            df = pd.DataFrame()

    # 降级路径：东财失败 → 腾讯日K源本地计算
    if df.empty:
        try:
            bars = _fetch_kline_tx(code)
            if bars:
                df = _calc_cyq_local(bars)
                if not df.empty:
                    source = "tencent_local"
        except Exception:  # noqa: BLE001
            df = pd.DataFrame()

    if not df.empty and source:
        df.attrs["source"] = source
        _cyq_cache["data"][code] = df
        _cyq_cache["ts"][code] = now
    return df


def _calc_cy_indicators(df, cyq_df):
    """在日K基础上追加 CY* 成本/筹码类指标列（纯数学，不含判断）。

    df: 已含 open/close/high/low/volume/amount/turnover 的日K DataFrame
    cyq_df: akshare stock_cyq_em 返回的筹码分布 DataFrame（按日期升序）
    返回：df 的副本，追加 cyc5/cyc13/cyc34/cyc_inf/cys13/cyr/cyf/cyd/cydd/
          cymr/cyqk/cyqkr 列（无数据处为 NaN）。
    """
    if df is None or df.empty:
        return df
    out = df.copy()
    for c in ("open", "close", "high", "low", "volume", "amount"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce")
    if "turnover" not in out.columns:
        out["turnover"] = np.nan
    else:
        out["turnover"] = pd.to_numeric(out["turnover"], errors="coerce")

    # --- CYC 成本均线（成交量加权）：CYC(N) = Σ成交额 / Σ成交量 ---
    amt = out["amount"].fillna(0)
    vol = out["volume"].fillna(0)
    for n in (5, 13, 34):
        amt_sum = amt.rolling(n).sum()
        vol_sum = vol.rolling(n).sum()
        out[f"cyc{n}"] = (amt_sum / vol_sum.replace(0, np.nan)).round(2)
    # CYC∞：全部样本的累计成交额/累计成交量
    out["cyc_inf"] = (amt.cumsum() / vol.cumsum().replace(0, np.nan)).round(2)

    # --- CYS13 短线盈亏（价格对 13 日成本均线乖离，%）---
    out["cys13"] = ((out["close"] - out["cyc13"]) / out["cyc13"].replace(0, np.nan) * 100).round(2)

    # --- CYR 市场强弱：13 日成本均线当日较昨日升降幅度（%）---
    out["cyr"] = (out["cyc13"] / out["cyc13"].shift(1) - 1).replace([np.inf, -np.inf], np.nan) * 100
    out["cyr"] = out["cyr"].round(3)

    # --- 获利盘比例：按日期对齐 cyq_df 的"获利比例"列 ---
    profit = pd.Series(np.nan, index=out.index)
    if cyq_df is not None and not cyq_df.empty and "日期" in cyq_df.columns and "获利比例" in cyq_df.columns:
        cyq_map = {}
        for _, r in cyq_df.iterrows():
            d = str(r.get("日期", ""))[:10]
            if d:
                cyq_map[d] = r.get("获利比例")
        if "date" in out.columns:
            out_dates = pd.to_datetime(out["date"], errors="coerce").dt.strftime("%Y-%m-%d")
            profit = out_dates.map(lambda d: cyq_map.get(str(d), np.nan))
    out["profit_ratio"] = pd.to_numeric(profit, errors="coerce")

    # --- CYF 市场能量（0-100）：获利盘比例与换手率的加权人气近似 ---
    # 参考指南针"市场能量"思想：多头能量与成交量/换手相关，数值 0-100。
    # 这里用 获利盘比例*100 与换手率的加权平滑近似（无神经网络，纯数据近似）。
    pr = out["profit_ratio"].clip(lower=0, upper=1)
    tr_ratio = (out["turnover"] / 100.0).clip(lower=0, upper=1)
    # 当日能量：获利盘越高、换手越活跃 → 能量越高
    cyf_raw = (pr * 0.7 + tr_ratio * 0.3) * 100
    out["cyf"] = cyf_raw.ewm(span=5, adjust=False).mean().round(1)

    # --- CYD 承接因子：收盘获利盘 / 每股成交量 ---
    # 每股成交量 = 成交量 / 流通股本（近似用 成交量 归一化，避免量纲差异）。
    # 为可比较，用 获利盘比例 / (成交量 / 1e6) 的比值，量纲统一为 比例/百万股。
    per_vol = (out["volume"] / 1e6).replace(0, np.nan)
    out["cyd"] = (out["profit_ratio"] / per_vol).round(6)

    # --- CYDD 动态承接因子：收盘获利盘 / 换手率（%）---
    out["cydd"] = (out["profit_ratio"] / out["turnover"].replace(0, np.nan) * 100).round(4)

    # --- CYMR 筹码承接率：(今获利盘 - 昨获利盘) / (今换手 - 昨换手) ---
    d_profit = out["profit_ratio"].diff()
    d_turn = out["turnover"].diff()
    out["cymr"] = (d_profit / d_turn.replace(0, np.nan) * 100).round(6)

    # --- CYQK 博弈K线长度：收盘获利盘 - 开盘获利盘（开盘用昨收近似）---
    # 精确口径需开盘价对应的获利盘（需筹码分布直方图），此处用"当日获利盘相对
    # 前一日获利盘的变化"近似博弈K线长度，反映当日筹码获利状态的变化方向。
    out["cyqk"] = (out["profit_ratio"].diff() * 100).round(4)

    # --- CYQKR 博弈趋势：CYQK 的 5 日均值 ---
    out["cyqkr"] = out["cyqk"].rolling(5).mean().round(4)

    return out


# ---------------------------------------------------------------------------
# 可量化操作建议（advice_signals）——规则化方向信号 + 量化参考值
# ---------------------------------------------------------------------------
# 说明：本函数基于现有客观指标（MA/MACD/RSI/BOLL/量比/换手/CY* 成本筹码类）
# 按**客观规则**计算方向信号（bullish/bearish/neutral）与量化参考值（入场/
# 止损/目标价/仓位档位/时间窗口），供 Agent 据此生成操作建议。
# 保持"纯数据"定位：只输出规则化信号与参考值，**不输出买卖结论**。
# 规则口径见 NLSpec .jarvis/.df/specs/quantified-advice.md 规则表。
# 任一指标缺失时，依赖该指标的信号字段置 null，不伪造；signal_quality 如实标注。
# 纯内存计算（基于已拉取的 kline/indicators），不新增网络请求。
_ADVICE_TIMEFRAMES = ["T+1", "T+5", "T+20"]


def compute_advice_signals(symbol, kline_df, indicators, cyq_df=None):
    """基于现有客观指标计算规则化方向信号与量化参考值（纯内存，可单测）。

    参数：
      symbol:    股票代码（str）
      kline_df:  已含指标列（ma/macd/rsi/boll/vol_ratio/turnover/cyqk）的日K DataFrame
      indicators:最新一日指标 dict（含 atr14）
      cyq_df:    筹码分布 DataFrame（可空；获利盘相关信号已由 cyqk 列承载）

    返回 dict（字段缺失时为 null）：
      direction / direction_score / entry_ref / stop_loss / targets{t1,t5,t20} /
      position / position_ratio / timeframe / rules_hit / signal_quality

    错误语义：不抛异常；输入数据不足时返回 signal_quality=insufficient。
    """
    empty = {
        "direction": None,
        "direction_score": 0.0,
        "entry_ref": None,
        "stop_loss": None,
        "targets": None,
        "position": None,
        "position_ratio": None,
        "timeframe": list(_ADVICE_TIMEFRAMES),
        "rules_hit": [],
        "signal_quality": "insufficient",
    }
    if kline_df is None or not isinstance(kline_df, pd.DataFrame) or kline_df.empty:
        return empty
    last = kline_df.iloc[-1]
    close = _safe_float(last.get("close"))
    if close is None:
        return empty

    rules_hit = []
    score = 0
    missing = []

    # --- MA 多空排列：close > MA5 > MA10 > MA20（多头） / 反向（空头） ---
    ma5, ma10, ma20 = (_safe_float(last.get(f"ma{n}")) for n in (5, 10, 20))
    if None in (ma5, ma10, ma20):
        missing.append("ma")
    elif close > ma5 > ma10 > ma20:
        rules_hit.append("ma_bullish")
        score += 20
    elif close < ma5 < ma10 < ma20:
        rules_hit.append("ma_bearish")
        score -= 20

    # --- MACD 金叉/死叉：DIF 上穿/下穿 DEA（用最后两行判断穿越） ---
    if len(kline_df) >= 2:
        prev = kline_df.iloc[-2]
        dif0, dea0 = _safe_float(prev.get("dif")), _safe_float(prev.get("dea"))
        dif1, dea1 = _safe_float(last.get("dif")), _safe_float(last.get("dea"))
        if None in (dif0, dea0, dif1, dea1):
            missing.append("macd")
        elif dif0 <= dea0 and dif1 > dea1:
            rules_hit.append("macd_golden_cross")
            score += 15
        elif dif0 >= dea0 and dif1 < dea1:
            rules_hit.append("macd_dead_cross")
            score -= 15

    # --- RSI14：超卖 <30（偏多）/ 超买 >70（偏空） ---
    rsi = _safe_float(last.get("rsi14"))
    if rsi is None:
        missing.append("rsi")
    elif rsi < 30:
        rules_hit.append("rsi_oversold")
        score += 10
    elif rsi > 70:
        rules_hit.append("rsi_overbought")
        score -= 10

    # --- BOLL：收盘价突破上轨（偏多）/ 跌破下轨（偏空） ---
    boll_up = _safe_float(last.get("boll_up"))
    boll_low = _safe_float(last.get("boll_low"))
    if boll_up is None or boll_low is None:
        missing.append("boll")
    else:
        if close > boll_up:
            rules_hit.append("boll_break_up")
            score += 10
        elif close < boll_low:
            rules_hit.append("boll_break_down")
            score -= 10

    # --- 量比/换手：量比>1.5 且换手>5%（放量活跃，偏多）/ 量比<0.7（缩量，偏空） ---
    vol_ratio = _safe_float(last.get("vol_ratio"))
    turnover = _safe_float(last.get("turnover"))
    if vol_ratio is None or turnover is None:
        missing.append("vol")
    else:
        if vol_ratio > 1.5 and turnover > 5:
            rules_hit.append("vol_expand")
            score += 10
        elif vol_ratio < 0.7:
            rules_hit.append("vol_shrink")
            score -= 5

    # --- CY* 筹码：获利盘比例上升（CYQK>0，偏多）/ 下降（CYQK<0，偏空） ---
    cyqk = _safe_float(last.get("cyqk"))
    if cyqk is None:
        missing.append("cy")
    elif cyqk > 0:
        rules_hit.append("cy_profit_up")
        score += 10
    elif cyqk < 0:
        rules_hit.append("cy_profit_down")
        score -= 10

    # --- 方向映射：score≥+30 bullish / ≤−30 bearish / 其余 neutral ---
    score = max(-100, min(100, score))
    if score >= 30:
        direction = "bullish"
    elif score <= -30:
        direction = "bearish"
    else:
        direction = "neutral"

    # --- 仓位映射：bullish→half(0.5)，score≥+50→heavy(0.7)，neutral→light(0.3)，bearish→null ---
    if direction == "bullish":
        if score >= 50:
            position, position_ratio = "heavy", 0.7
        else:
            position, position_ratio = "half", 0.5
    elif direction == "neutral":
        position, position_ratio = "light", 0.3
    else:
        position, position_ratio = None, None

    # --- 量化参考值 ---
    # 入场参考价 = 现价（最新收盘价）
    entry_ref = close
    # 止损价 = 入场价×(1−2*ATR/入场价) 与关键支撑（BOLL下轨/MA20）取更保守者（更低者）
    # 目标价 = T+N 基于 ATR 推算：T+1=入场+1*ATR，T+5=入场+2*ATR，T+20=入场+3*ATR
    atr = _safe_float((indicators or {}).get("atr14"))
    stop_loss = None
    targets = None
    if atr is not None and atr > 0:
        atr_stop = entry_ref - 2 * atr
        support = None
        if boll_low is not None:
            support = boll_low
        if ma20 is not None:
            support = ma20 if support is None else min(support, ma20)
        conservative = atr_stop if support is None else min(atr_stop, support)
        stop_loss = round(conservative, 2)
        targets = {
            "t1": round(entry_ref + 1 * atr, 2),
            "t5": round(entry_ref + 2 * atr, 2),
            "t20": round(entry_ref + 3 * atr, 2),
        }
    else:
        missing.append("atr")

    signal_quality = "partial" if missing else "ok"
    return {
        "direction": direction,
        "direction_score": float(score),
        "entry_ref": entry_ref,
        "stop_loss": stop_loss,
        "targets": targets,
        "position": position,
        "position_ratio": position_ratio,
        "timeframe": list(_ADVICE_TIMEFRAMES),
        "rules_hit": rules_hit,
        "signal_quality": signal_quality,
    }


# ---------------------------------------------------------------------------
# 三把锁（three_locks）—— 趋势锁 / 资金锁 / 活跃度锁 三维共振信号
# ---------------------------------------------------------------------------
# 说明：指南针软件的「三把锁」是付费私有指标，官方未公开源码；公开资料
# （叩富网/360问答/理想论坛）一致描述其为"趋势 + 资金 + 活跃度"三维共振：
# 三把锁全亮视为参考买点、全灭视为参考卖点。本函数按**公开可复现的逻辑**
# 用现有客观指标做规则化复刻，**不是官方算法**，只输出每把锁的开/关状态与
# 共振计数，供 Agent 参考，不输出买卖指令。
#
# 三把锁口径（均可从现有 kline/indicators/fund_flow 得到，纯内存计算）：
#   趋势锁（trend）  ：收盘站上 MA20，且 MA5>MA20>MA60（多头排列）→ locked；
#                      收盘跌破 MA20 且 MA5<MA20<MA60（空头）→ unlocked。
#   资金锁（fund）   ：近 N 日主力净流入合计与最近一日同为正 → locked、同为负 → unlocked；
#                      力度 = 近 N 日净流入合计 / 近 N 日成交额合计（占成交额比例）。
#   活跃度锁（act）  ：量比 > 1.2 且 换手相对 5 日均换手放大（turnover/turnover_ma5 > 1.2）→ locked；
#                      量比 < 0.8 或 换手相对萎缩（turnover/turnover_ma5 < 0.8）→ unlocked。
#                      （相对换手口径，避免绝对换手阈值对大盘股系统性失灵）
#   筹码锁（chip）   ：获利盘比例 > 0.5 且 CYQK(获利盘变化) ≥ 0 → locked（获利盘占优且不流失）；
#                      获利盘比例 < 0.3 且 CYQK ≤ 0 → unlocked。
#   过热否决（overheat）：趋势锁开，但 RSI14 > 80 或 乖离率 (close-MA20)/MA20 > 阈值 → 标记过热，
#                      提示共振买点风险偏高（不改变锁状态，仅加标记）。
# 每把锁状态：locked（开）/ unlocked（关）/ unknown（数据缺失，不臆断）。
# 共振：四把全 locked → "all_locked"；四把全 unlocked → "all_unlocked"；其余 → "partial"。
#       任一 unknown 且无明确反向 → 仍按已知锁计数并标注。
_THREE_LOCK_FUND_DAYS = 3
_THREE_LOCK_OVERHEAT_RSI = 80.0     # RSI 过热阈值
_THREE_LOCK_OVERHEAT_BIAS = 15.0    # 乖离率（%）过热阈值
_THREE_LOCK_ACT_EXPAND = 1.2        # 相对换手放大倍数
_THREE_LOCK_ACT_SHRINK = 0.8        # 相对换手萎缩倍数


def _lock_state(cond_lock, cond_unlock):
    """把 (开锁条件, 关锁条件) 映射为 locked/unlocked/neutral。

    数据缺失的情况由调用方直接置 unknown，不进入本函数——避免把「指标中性」
    与「数据缺失」混为一谈。
    """
    if cond_lock:
        return "locked"
    if cond_unlock:
        return "unlocked"
    return "neutral"


def compute_three_locks(symbol, kline_df, indicators, fund_flow_df=None):
    """计算「三把锁」多维共振状态（纯内存，可单测）。

    参数：
      symbol:        股票代码（str）
      kline_df:      已含指标列（ma5/ma20/ma60/vol_ratio/turnover/turnover_ma5/
                     rsi14/cyqk/profit_ratio/amount）的日K DataFrame
      indicators:    最新一日指标 dict（可空，缺失时从 kline_df 末行兜底）
      fund_flow_df:  个股主力资金流 DataFrame（akshare 原列名，可空）

    返回 dict（字段缺失时为 null）：
      trend_lock / fund_lock / activity_lock / chip_lock :
          "locked"（明确开）/ "unlocked"（明确关）
          / "neutral"（数据齐全但指标中性，不构成开或关）
          / "unknown"（数据缺失）
      locked_count : 0~4（已知为 locked 的锁数）
      resonance    : "all_locked"/"all_unlocked"/"partial"/"insufficient"
      overheat     : True/False/None（趋势锁开但 RSI/乖离过热时 True，数据不足 None）
      fund_strength: 近 N 日主力净流入占成交额比例（%，可空）
      details      : 每把锁的关键数值依据（便于 Agent 解释）
      quality      : "ok"/"partial"/"insufficient"

    错误语义：不抛异常；日K不足时返回 resonance=insufficient。
    """
    empty = {
        "trend_lock": "unknown",
        "fund_lock": "unknown",
        "activity_lock": "unknown",
        "chip_lock": "unknown",
        "locked_count": 0,
        "resonance": "insufficient",
        "overheat": None,
        "fund_strength": None,
        "details": {},
        "quality": "insufficient",
    }
    if kline_df is None or not isinstance(kline_df, pd.DataFrame) or kline_df.empty:
        return empty

    last = kline_df.iloc[-1]
    ind = indicators or {}

    def _pick(key):
        v = _safe_float(ind.get(key))
        return v if v is not None else _safe_float(last.get(key))

    close = _pick("close")
    ma5, ma20, ma60 = _pick("ma5"), _pick("ma20"), _pick("ma60")
    vol_ratio, turnover = _pick("vol_ratio"), _pick("turnover")
    turnover_ma5 = _pick("turnover_ma5")
    rsi = _pick("rsi14")
    cyqk = _pick("cyqk")
    profit_ratio = _pick("profit_ratio")

    details = {}

    # --- 趋势锁：站上 MA20 且多头排列 / 跌破 MA20 且空头排列 ---
    if None in (close, ma5, ma20, ma60):
        trend_lock = "unknown"
    else:
        trend_lock = _lock_state(
            close > ma20 and ma5 > ma20 > ma60,
            close < ma20 and ma5 < ma20 < ma60,
        )
    details["trend"] = {
        "close": _safe_float(close, 2), "ma5": _safe_float(ma5, 2),
        "ma20": _safe_float(ma20, 2), "ma60": _safe_float(ma60, 2),
    }

    # --- 过热否决：趋势锁开但 RSI 或乖离率过热 → overheat=True（不改变锁状态） ---
    bias = None
    if close is not None and ma20 not in (None, 0):
        bias = (close - ma20) / ma20 * 100
    if trend_lock != "locked":
        overheat = False
    elif rsi is None and bias is None:
        overheat = None
    else:
        hot = (rsi is not None and rsi > _THREE_LOCK_OVERHEAT_RSI) or \
              (bias is not None and bias > _THREE_LOCK_OVERHEAT_BIAS)
        overheat = bool(hot)
    details["overheat"] = {
        "rsi14": _safe_float(rsi, 2),
        "bias_pct": _safe_float(bias, 2),
    }

    # --- 资金锁：近 N 日主力净流入合计与最近一日方向同向；力度=净流入/成交额 ---
    main_vals = []
    if fund_flow_df is not None and isinstance(fund_flow_df, pd.DataFrame) \
            and not fund_flow_df.empty and "主力净流入-净额" in fund_flow_df.columns:
        series = pd.to_numeric(fund_flow_df["主力净流入-净额"], errors="coerce").dropna()
        main_vals = [float(v) for v in series.tail(_THREE_LOCK_FUND_DAYS)]
    # 近 N 日成交额合计（用于力度占比），从 kline_df 取
    amt_sum = None
    if "amount" in kline_df.columns:
        amt_series = pd.to_numeric(kline_df["amount"], errors="coerce").dropna()
        if not amt_series.empty:
            amt_sum = float(amt_series.tail(_THREE_LOCK_FUND_DAYS).sum())
    fund_strength = None
    if not main_vals:
        fund_lock = "unknown"
        details["fund"] = {"days": 0, "sum": None, "last": None, "strength_pct": None}
    else:
        s = sum(main_vals)
        last_v = main_vals[-1]
        fund_lock = _lock_state(s > 0 and last_v > 0, s < 0 and last_v < 0)
        if amt_sum not in (None, 0):
            fund_strength = round(s / amt_sum * 100, 2)
        details["fund"] = {
            "days": len(main_vals),
            "sum": _safe_float(s, 0),
            "last": _safe_float(last_v, 0),
            "strength_pct": fund_strength,
        }

    # --- 活跃度锁：量比放量 + 换手相对 5 日均换手放大（相对口径，适配不同市值） ---
    turnover_rel = None
    if turnover is not None and turnover_ma5 not in (None, 0):
        turnover_rel = turnover / turnover_ma5
    if vol_ratio is None:
        activity_lock = "unknown"
    else:
        cond_lock = vol_ratio > _THREE_LOCK_ACT_EXPAND and \
            (turnover_rel is None or turnover_rel > _THREE_LOCK_ACT_EXPAND)
        cond_unlock = vol_ratio < _THREE_LOCK_ACT_SHRINK or \
            (turnover_rel is not None and turnover_rel < _THREE_LOCK_ACT_SHRINK)
        activity_lock = _lock_state(cond_lock, cond_unlock)
    details["activity"] = {
        "vol_ratio": _safe_float(vol_ratio, 2),
        "turnover": _safe_float(turnover, 2),
        "turnover_rel": _safe_float(turnover_rel, 2),
    }

    # --- 筹码锁：获利盘占优且不流失 → locked；获利盘低且流失 → unlocked ---
    if profit_ratio is None:
        chip_lock = "unknown"
    else:
        cond_lock = profit_ratio > 0.5 and (cyqk is None or cyqk >= 0)
        cond_unlock = profit_ratio < 0.3 and (cyqk is None or cyqk <= 0)
        chip_lock = _lock_state(cond_lock, cond_unlock)
    details["chip"] = {
        "profit_ratio": _safe_float(profit_ratio, 3),
        "cyqk": _safe_float(cyqk, 3),
    }

    states = [trend_lock, fund_lock, activity_lock, chip_lock]
    locked_count = sum(1 for s in states if s == "locked")
    if all(s == "locked" for s in states):
        resonance = "all_locked"
    elif all(s == "unlocked" for s in states):
        resonance = "all_unlocked"
    else:
        resonance = "partial"

    # quality 只反映「数据缺失」：neutral（指标中性）不算缺失，仍视为 ok
    if all(s == "unknown" for s in states):
        quality = "insufficient"
    elif any(s == "unknown" for s in states):
        quality = "partial"
    else:
        quality = "ok"

    return {
        "trend_lock": trend_lock,
        "fund_lock": fund_lock,
        "activity_lock": activity_lock,
        "chip_lock": chip_lock,
        "locked_count": locked_count,
        "resonance": resonance,
        "overheat": overheat,
        "fund_strength": fund_strength,
        "details": details,
        "quality": quality,
    }


# ---------------------------------------------------------------------------
# 缠论（chan）—— 分型 / 笔 / 线段 / 中枢 / 背驰（规则化复刻，纯内存计算）
# ---------------------------------------------------------------------------
# 说明：缠论为技术分析流派（缠中说禅），本模块按公开通行规则做**规则化复刻**，
# 只输出结构化的客观结构（分型/笔/线段/中枢/背驰），**不输出买卖结论**。
# 口径（简化版，公开通行规则）：
#   分型（fractal）：连续 3 根 K 线，中间那根的高点最高且低点最高 → 顶分型；
#                   中间那根的低点最低且高点最低 → 底分型。
#   笔（bi）      ：顶分型与底分型交替出现，且两者之间至少间隔 1 根独立 K 线
#                   （即分型中心索引差 ≥ 4，含包含关系处理后的简化口径）。
#   线段（segment）：至少 3 笔且首尾同向，简化口径为「同向笔连续 ≥3 笔」。
#   中枢（center） ：连续 3 笔的重叠区间 [max(低点), min(高点)]，且区间有效（低<高）。
#   背驰（divergence）：同向两笔（或两段）创新高/新低，但 MACD 柱面积（力度）
#                   明显缩小 → 顶背驰/底背驰。
# 数据不足时返回 quality=insufficient，不抛异常、不臆断。
_CHAN_MIN_BARS = 20            # 少于该根数视为数据不足
_CHAN_BI_MIN_GAP = 4           # 笔的最小分型中心间隔（含包含关系处理后的简化口径）
_CHAN_DIVERGENCE_RATIO = 0.8   # 背驰判定：后段力度 / 前段力度 < 该比例
_CHAN_MAX_POINTS = 30          # 输出时最多保留的笔/分型数量（控制体积）


def _chan_fractals(highs, lows):
    """识别分型（顶/底）。返回 list[dict]：{idx, type, price, date}。
    顶分型：中间 K 线高点最高且低点最高；底分型：中间 K 线低点最低且高点最低。
    """
    out = []
    n = len(highs)
    for i in range(1, n - 1):
        h0, h1, h2 = highs[i - 1], highs[i], highs[i + 1]
        l0, l1, l2 = lows[i - 1], lows[i], lows[i + 1]
        if None in (h0, h1, h2, l0, l1, l2):
            continue
        if h1 > h0 and h1 > h2 and l1 > l0 and l1 > l2:
            out.append({"idx": i, "type": "top", "price": h1})
        elif l1 < l0 and l1 < l2 and h1 < h0 and h1 < h2:
            out.append({"idx": i, "type": "bottom", "price": l1})
    return out


def _chan_bi(fractals):
    """由分型序列构造笔（顶底交替 + 最小间隔约束）。返回 list[dict]：
    {start_idx, end_idx, direction, start_price, end_price, high, low}。
    """
    bis = []
    if not fractals:
        return bis
    # 先做「同类型分型取更极端者」的合并：连续同类型只保留更极端的那个
    merged = []
    for f in fractals:
        if merged and merged[-1]["type"] == f["type"]:
            if f["type"] == "top" and f["price"] > merged[-1]["price"]:
                merged[-1] = f
            elif f["type"] == "bottom" and f["price"] < merged[-1]["price"]:
                merged[-1] = f
        else:
            merged.append(f)
    # 再按最小间隔筛选，构造交替的笔
    anchor = merged[0]
    for f in merged[1:]:
        if f["type"] == anchor["type"]:
            # 同类型：取更极端者作为新的起点
            if (f["type"] == "top" and f["price"] > anchor["price"]) or \
               (f["type"] == "bottom" and f["price"] < anchor["price"]):
                anchor = f
            continue
        if f["idx"] - anchor["idx"] < _CHAN_BI_MIN_GAP:
            continue
        direction = "up" if anchor["type"] == "bottom" else "down"
        bis.append({
            "start_idx": anchor["idx"],
            "end_idx": f["idx"],
            "direction": direction,
            "start_price": anchor["price"],
            "end_price": f["price"],
            "high": max(anchor["price"], f["price"]),
            "low": min(anchor["price"], f["price"]),
        })
        anchor = f
    return bis


def _chan_segments(bis):
    """由笔构造线段（简化口径：同向笔连续 ≥3 笔构成一段）。返回 list[dict]：
    {start_idx, end_idx, direction, start_price, end_price, bi_count}。
    """
    segs = []
    if not bis:
        return segs
    i = 0
    n = len(bis)
    while i < n:
        direction = bis[i]["direction"]
        j = i
        while j + 1 < n and bis[j + 1]["direction"] == direction:
            j += 1
        count = j - i + 1
        if count >= 3:
            segs.append({
                "start_idx": bis[i]["start_idx"],
                "end_idx": bis[j]["end_idx"],
                "direction": direction,
                "start_price": bis[i]["start_price"],
                "end_price": bis[j]["end_price"],
                "bi_count": count,
            })
        i = j + 1
    return segs


def _chan_centers(bis):
    """由连续 3 笔的重叠区间构造中枢。返回 list[dict]：
    {start_idx, end_idx, zg, zd, bi_count}（zg=区间上沿, zd=区间下沿）。
    """
    centers = []
    if len(bis) < 3:
        return centers
    i = 0
    n = len(bis)
    while i + 2 < n:
        trio = bis[i:i + 3]
        zg = min(b["high"] for b in trio)
        zd = max(b["low"] for b in trio)
        if zd < zg:
            # 向后延伸：后续笔仍与区间有重叠则并入同一中枢
            j = i + 2
            while j + 1 < n and bis[j + 1]["high"] >= zd and bis[j + 1]["low"] <= zg:
                j += 1
            centers.append({
                "start_idx": trio[0]["start_idx"],
                "end_idx": bis[j]["end_idx"],
                "zg": round(float(zg), 4),
                "zd": round(float(zd), 4),
                "bi_count": j - i + 1,
            })
            i = j + 1
        else:
            i += 1
    return centers


def _chan_divergence(bis, macd_hist):
    """背驰判定：同向相邻两笔创新高/新低但 MACD 柱面积缩小 → 顶/底背驰。
    返回 dict：{type: "top"/"bottom"/None, ratio, prev_area, curr_area}。
    """
    empty = {"type": None, "ratio": None, "prev_area": None, "curr_area": None}
    if len(bis) < 3 or macd_hist is None:
        return empty

    def _area(b):
        seg = macd_hist[b["start_idx"]:b["end_idx"] + 1]
        if seg is None or len(seg) == 0:
            return None
        vals = [abs(float(v)) for v in seg if v is not None and not math.isnan(float(v))]
        return sum(vals) if vals else None

    # 取最后两笔同向的笔（中间隔一笔反向）
    last = bis[-1]
    prev_same = None
    for k in range(len(bis) - 2, -1, -1):
        if bis[k]["direction"] == last["direction"]:
            prev_same = bis[k]
            break
    if prev_same is None:
        return empty
    a_prev, a_curr = _area(prev_same), _area(last)
    if not a_prev or not a_curr or a_prev <= 0:
        return empty
    ratio = round(a_curr / a_prev, 4)
    if last["direction"] == "up" and last["high"] > prev_same["high"] and ratio < _CHAN_DIVERGENCE_RATIO:
        return {"type": "top", "ratio": ratio, "prev_area": round(a_prev, 4), "curr_area": round(a_curr, 4)}
    if last["direction"] == "down" and last["low"] < prev_same["low"] and ratio < _CHAN_DIVERGENCE_RATIO:
        return {"type": "bottom", "ratio": ratio, "prev_area": round(a_prev, 4), "curr_area": round(a_curr, 4)}
    return empty


def compute_chan(symbol, kline_df, indicators=None):
    """计算缠论结构（分型/笔/线段/中枢/背驰），纯内存、可单测。
    参数：
      symbol:     股票代码（str）
      kline_df:   日K DataFrame（含 date/open/high/low/close，可含 macd 列）
      indicators: 最新一日指标 dict（可空）
    返回 dict（字段缺失时为 null）：
      fractals / bi / segments / centers / divergence / trend / quality
    错误语义：不抛异常；数据不足时 quality=insufficient。
    """
    empty = {
        "fractals": [],
        "bi": [],
        "segments": [],
        "centers": [],
        "divergence": {"type": None, "ratio": None, "prev_area": None, "curr_area": None},
        "trend": None,
        "quality": "insufficient",
    }
    if kline_df is None or not isinstance(kline_df, pd.DataFrame) or kline_df.empty:
        return empty
    if len(kline_df) < _CHAN_MIN_BARS:
        return empty
    if not all(c in kline_df.columns for c in ("high", "low")):
        return empty
    highs = [_safe_float(v) for v in kline_df["high"].tolist()]
    lows = [_safe_float(v) for v in kline_df["low"].tolist()]
    dates = None
    if "date" in kline_df.columns:
        dates = [str(v)[:10] for v in kline_df["date"].tolist()]
    fractals = _chan_fractals(highs, lows)
    for f in fractals:
        f["date"] = dates[f["idx"]] if dates and f["idx"] < len(dates) else None
    bis = _chan_bi(fractals)
    for b in bis:
        b["start_date"] = dates[b["start_idx"]] if dates and b["start_idx"] < len(dates) else None
        b["end_date"] = dates[b["end_idx"]] if dates and b["end_idx"] < len(dates) else None
    segments = _chan_segments(bis)
    centers = _chan_centers(bis)
    macd_hist = None
    if "macd" in kline_df.columns:
        macd_hist = [_safe_float(v) for v in kline_df["macd"].tolist()]
    divergence = _chan_divergence(bis, macd_hist)
    # 趋势方向：最后一笔方向 + 是否处于中枢内
    trend = None
    if bis:
        trend = "up" if bis[-1]["direction"] == "up" else "down"
    # 数据充分度：分型/笔不足视为 partial
    if not bis:
        quality = "partial"
    elif len(bis) < 3:
        quality = "partial"
    else:
        quality = "ok"
    return {
        "fractals": fractals[-_CHAN_MAX_POINTS:],
        "bi": bis[-_CHAN_MAX_POINTS:],
        "segments": segments[-_CHAN_MAX_POINTS:],
        "centers": centers[-_CHAN_MAX_POINTS:],
        "divergence": divergence,
        "trend": trend,
        "quality": quality,
    }


# ---------------------------------------------------------------------------
# 买入/卖出评级（rating）—— 集中所有买入信号评分，聚合为统一评级
# ---------------------------------------------------------------------------
# 说明：把插件现有的两块规则化信号（advice_signals 方向得分 + three_locks 四锁共振）
# 聚合为统一的 0~100 评分与 5 档评级，供 Agent 与前端直接引用。
# 口径（三个分量，全部指标都为这两个决策服务）：
#   advice 分量：direction_score（−100~+100）线性映射到 0~100（(score+100)/2）
#   locks  分量：四锁得分 = (locked_count − unlocked_count) / 4 × 100，映射到 0~100
#   chan   分量：缠论结构得分（见 _chan_rating_score），映射到 0~100
#   buy_score = 0.45 × advice + 0.30 × locks + 0.25 × chan
#               （缺失来源不参与加权，按可用权重重归一）
#   sell_score = 100 − buy_score（对称取反）
#   5 档评级：≥70 强 / ≥55 偏强 / ≥45 中性 / ≥30 偏弱 / <30 弱
#   过热否决：three_locks.overheat=true 时买入评级降一档（不改变分数）
#   背驰：±10 分计入 chan 分量；divergence_veto 仅记录方向（top/bottom），不再额外降档
#   rating_quality：ok / partial / insufficient（来源缺失时降级，不伪造）
# 保持"纯数据"定位：只输出评级与评分，**不输出买卖结论**。
_RATING_W_ADVICE = 0.45
_RATING_W_LOCKS = 0.30
_RATING_W_CHAN = 0.25
_RATING_LEVELS = (
    (70, "strong_buy"),
    (55, "buy"),
    (45, "neutral"),
    (30, "sell"),
    (0, "strong_sell"),
)
_RATING_LEVEL_ORDER = ["strong_sell", "sell", "neutral", "buy", "strong_buy"]


def _rating_level(score):
    """把 0~100 的分数映射为 5 档评级。"""
    for threshold, name in _RATING_LEVELS:
        if score >= threshold:
            return name
    return "strong_sell"


def _rating_downgrade(level):
    """评级降一档（用于过热否决）。"""
    try:
        i = _RATING_LEVEL_ORDER.index(level)
    except ValueError:
        return level
    return _RATING_LEVEL_ORDER[max(0, i - 1)]


def _chan_rating_score(chan):
    """把缠论结构（compute_chan 返回）折算为 0~100 的买入倾向分（纯内存，可单测）。

    口径（规则化近似，非官方算法）：
      基准 0 分（归一后 = 50，即中性）
      + 趋势方向：最后一笔 up → +15，down → −15
      + 中枢位置：收盘价在最近中枢上方 → +10，下方 → −10，中枢内 → 0
      + 背驰：底背驰 → +10，顶背驰 → −10（只计分，不再额外降档）
      + 线段方向：最后一段 up → +10，down → −10
    返回 dict：{score, normalized, trend, position, divergence, segment, quality}
      score 为 −50~+50 的原始分，normalized 为 0~100 归一值。
    数据不足（quality=insufficient 或无法识别结构）时返回 None（不参与加权）。
    """
    if not isinstance(chan, dict):
        return None
    if (chan.get("quality") or "insufficient") == "insufficient":
        return None
    bis = chan.get("bi") or []
    if not bis:
        return None
    score = 0.0
    trend = chan.get("trend")
    if trend == "up":
        score += 15.0
    elif trend == "down":
        score -= 15.0
    # 中枢位置：用最后一笔的结束价（= 最新价近似）与最近中枢上下沿比较
    position = None
    centers = chan.get("centers") or []
    if centers:
        c = centers[-1]
        zd, zg = _safe_float(c.get("zd")), _safe_float(c.get("zg"))
        last_price = _safe_float(bis[-1].get("end_price"))
        if zd is not None and zg is not None and last_price is not None:
            if last_price > zg:
                position = "above"
                score += 10.0
            elif last_price < zd:
                position = "below"
                score -= 10.0
            else:
                position = "inside"
    # 背驰：底背驰偏多、顶背驰偏空（±10 分，唯一计分处；compute_rating 不再额外降档）
    div = chan.get("divergence") or {}
    div_type = div.get("type")
    if div_type == "bottom":
        score += 10.0
    elif div_type == "top":
        score -= 10.0
    # 线段方向
    seg_dir = None
    segs = chan.get("segments") or []
    if segs:
        seg_dir = segs[-1].get("direction")
        if seg_dir == "up":
            score += 10.0
        elif seg_dir == "down":
            score -= 10.0
    score = max(-50.0, min(50.0, score))
    # 归一：score 的 −50~+50 线性映射到 0~100（score=0 → 50）
    normalized = max(0.0, min(100.0, score + 50.0))
    return {
        "score": round(score, 2),
        "normalized": round(normalized, 2),
        "trend": trend,
        "position": position,
        "divergence": div_type,
        "segment": seg_dir,
        "quality": chan.get("quality"),
    }


def compute_rating(symbol, advice_signals=None, three_locks=None, chan=None):
    """把现有信号聚合为买入/卖出评级（纯内存，可单测）。
    参数：
      symbol:         股票代码（str）
      advice_signals: compute_advice_signals 的返回 dict（可空）
      three_locks:    compute_three_locks 的返回 dict（可空）
      chan:           compute_chan 的返回 dict（可空）
    返回 dict（字段缺失时为 null）：
      buy_score / sell_score / buy_rating / sell_rating /
      overheat / divergence_veto / components / rating_quality
    错误语义：不抛异常；三个来源都不可用时 rating_quality=insufficient。
    """
    empty = {
        "buy_score": None,
        "sell_score": None,
        "buy_rating": None,
        "sell_rating": None,
        "overheat": None,
        "divergence_veto": None,
        "components": {},
        "rating_quality": "insufficient",
    }
    adv = advice_signals if isinstance(advice_signals, dict) else None
    tl = three_locks if isinstance(three_locks, dict) else None
    ch = chan if isinstance(chan, dict) else None
    components = {}
    weighted = []  # [(weight, value_0_100)]
    # --- advice 分量 ---
    adv_score = _safe_float(adv.get("direction_score")) if adv else None
    adv_ok = adv_score is not None and (adv.get("signal_quality") or "insufficient") != "insufficient"
    if adv_ok:
        adv_norm = max(0.0, min(100.0, (adv_score + 100.0) / 2.0))
        components["advice"] = {
            "direction_score": round(adv_score, 2),
            "normalized": round(adv_norm, 2),
            "quality": adv.get("signal_quality"),
        }
        weighted.append((_RATING_W_ADVICE, adv_norm))
    else:
        components["advice"] = {"direction_score": None, "normalized": None,
                                "quality": (adv or {}).get("signal_quality")}
    # --- locks 分量 ---
    locks_ok = False
    lock_norm = None
    if tl and (tl.get("quality") or "insufficient") != "insufficient":
        states = [tl.get(k) for k in ("trend_lock", "fund_lock", "activity_lock", "chip_lock")]
        known = [s for s in states if s in ("locked", "unlocked", "neutral")]
        if known:
            locked = sum(1 for s in known if s == "locked")
            unlocked = sum(1 for s in known if s == "unlocked")
            raw = (locked - unlocked) / 4.0 * 100.0
            lock_norm = max(0.0, min(100.0, (raw + 100.0) / 2.0))
            locks_ok = True
            components["locks"] = {
                "locked_count": locked,
                "unlocked_count": unlocked,
                "known_count": len(known),
                "raw_score": round(raw, 2),
                "normalized": round(lock_norm, 2),
                "quality": tl.get("quality"),
            }
    if not locks_ok:
        components["locks"] = {"locked_count": None, "unlocked_count": None,
                               "known_count": None, "raw_score": None,
                               "normalized": None,
                               "quality": (tl or {}).get("quality")}
    if locks_ok:
        weighted.append((_RATING_W_LOCKS, lock_norm))
    # --- chan 分量（缠论结构：趋势/中枢位置/背驰/线段方向） ---
    chan_comp = _chan_rating_score(ch)
    if chan_comp is not None:
        components["chan"] = chan_comp
        weighted.append((_RATING_W_CHAN, chan_comp["normalized"]))
    else:
        components["chan"] = {
            "score": None, "normalized": None, "trend": None, "position": None,
            "divergence": None, "segment": None,
            "quality": (ch or {}).get("quality"),
        }
    # --- 加权合成（缺失来源不参与，权重重归一）---
    if not weighted:
        empty["components"] = components
        return empty
    total_w = sum(w for w, _ in weighted)
    buy_score = sum(w * v for w, v in weighted) / total_w
    buy_score = round(max(0.0, min(100.0, buy_score)), 2)
    sell_score = round(100.0 - buy_score, 2)
    buy_rating = _rating_level(buy_score)
    sell_rating = _rating_level(sell_score)
    # --- 过热否决：买入评级降一档 ---
    overheat = tl.get("overheat") if tl else None
    if overheat is True:
        buy_rating = _rating_downgrade(buy_rating)
    # --- 背驰：只做记录，不再额外降档 ---
    # 背驰的 ±10 分已计入 chan 分量（见 _chan_rating_score），若再降一档等于同一信号计两次；
    # 与 overheat 的「只降档不计分」不同，这里选择「只计分不降档」。divergence_veto 字段保留
    # 以维持向后兼容，取值仍为 top/bottom（表示方向），不再影响评级档位。
    div_type = (ch.get("divergence") or {}).get("type") if ch else None
    divergence_veto = div_type if div_type in ("top", "bottom") else None
    # --- 数据充分度：三个来源齐全 ok，缺任一 partial（都不参与时已提前返回 insufficient）---
    rating_quality = "ok" if len(weighted) == 3 else "partial"
    return {
        "buy_score": buy_score,
        "sell_score": sell_score,
        "buy_rating": buy_rating,
        "sell_rating": sell_rating,
        "overheat": overheat,
        "divergence_veto": divergence_veto,
        "components": components,
        "rating_quality": rating_quality,
    }


# ---------------------------------------------------------------------------
# 数据汇总层：get_snapshot —— 一次取齐 Agent 分析所需的全部原始数据
# ---------------------------------------------------------------------------
def _df_to_records(df, limit=None, date_col=None):
    """DataFrame -> list[dict]，日期列统一转字符串，NaN 转 None，便于 JSON 序列化。"""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return []
    d = df.copy()
    if limit:
        d = d.tail(limit)
    out = []
    for _, row in d.iterrows():
        item = {}
        for k, v in row.items():
            key = str(k)
            if isinstance(v, (pd.Timestamp, dt.datetime, dt.date)):
                item[key] = str(v)[:19]
            elif v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
                item[key] = None
            elif isinstance(v, (np.integer,)):
                item[key] = int(v)
            elif isinstance(v, (np.floating,)):
                fv = float(v)
                item[key] = None if (math.isnan(fv) or math.isinf(fv)) else round(fv, 4)
            elif isinstance(v, (np.bool_,)):
                item[key] = bool(v)
            else:
                item[key] = v
        out.append(item)
    return out


def _clean(obj):
    """递归清洗：numpy 类型转原生、NaN/Inf 转 None。"""
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (pd.Timestamp, dt.datetime, dt.date)):
        return str(obj)[:19]
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        f = float(obj)
        return None if (math.isnan(f) or math.isinf(f)) else round(f, 4)
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else round(obj, 4)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, pd.DataFrame):
        return _df_to_records(obj)
    return obj


def _resolve_sections(sections):
    """把 sections 参数归一化为分块名元组；None/空 表示全部。"""
    if not sections:
        return SNAPSHOT_SECTIONS
    if isinstance(sections, str):
        sections = [s.strip() for s in sections.replace("，", ",").split(",")]
    wanted = []
    for s in sections:
        name = str(s or "").strip()
        if not name:
            continue
        for sec in SECTION_DEPS.get(name, (name,)):
            if sec in SNAPSHOT_SECTIONS and sec not in wanted:
                wanted.append(sec)
    return tuple(wanted)


def get_snapshot(symbol, days=120, sections=None):
    """
    汇总单只股票的全部原始数据，供 Agent 做多维度分析。

    sections: 可选，只取部分数据块（如 ["kline"] / ["fund"]），用于减少耗时与
    网络请求；不传则取全部。未取的分块在返回结构中为 None（data_quality 无对应键）。

    返回结构（各字段失败时为 None / [] / {}，不抛异常）：
    {
      "symbol", "code", "name", "updated_at", "session_state", "is_intraday",
      "disclaimer",
      "intraday": {...} | None,        # 盘中实时快照（非盘中为 None）
      "kline": [ {date,open,high,low,close,volume,turnover,...}, ... ],  # 最近 days 日
      "indicators": {...},             # 最新一日技术指标（纯计算值）
      "fund_flow": {...} | None,       # 个股主力资金流
      "index": {...} | None,           # 大盘指数行情
      "zt_pool": {...} | None,         # 涨停池统计
      "news": [ {title,time,...} ],    # 近期新闻
      "margin": {...} | None,          # 两融余额
      "north_flow": {...} | None,      # 北向资金
      "unlock": {...} | None,          # 解禁信息
      "data_quality": {字段: "ok"/"empty"/"error"}   # 各数据源可用性，供 Agent 判断可信度
    }
    """
    code = norm_symbol(symbol)
    secs = _resolve_sections(sections)
    quality = {}
    now = dt.datetime.now()
    is_intraday, session_state = is_trading_session(now)

    snap = {
        "symbol": code,
        "code": code,
        "name": None,
        "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "session_state": session_state,
        "is_intraday": is_intraday,
        "disclaimer": DISCLAIMER,
    }
    snap["name"] = _get_stock_name(code)

    # 1) 日K + 技术指标（含 CY* 成本/筹码指标）
    df = None
    cyq_df = None
    ind_df = None
    if "kline" in secs:
        try:
            df = get_kline(code, days=days)
            quality["kline"] = "ok" if (df is not None and not df.empty) else "empty"
        except Exception:
            quality["kline"] = "error"
    # 筹码分布（CYQ）——供 CY* 指标计算与独立展示；仅当需要 kline 或 cyq 时拉取
    if "cyq" in secs and df is not None and not df.empty:
        try:
            cyq_df = get_cyq(code)
            quality["cyq"] = "ok" if (cyq_df is not None and not cyq_df.empty) else "empty"
        except Exception:
            quality["cyq"] = "error"
    if "kline" not in secs:
        snap["kline"] = None
        snap["indicators"] = None
        snap["advice_signals"] = None
        snap["chan"] = None
    elif df is not None and not df.empty:
        try:
            ind_df = _calc_indicators(df)
            # CY* 成本/筹码指标（依赖日K + 筹码分布获利盘）
            ind_df = _calc_cy_indicators(ind_df, cyq_df)
            # kline 带上指标列，Agent 可自行判断形态（如 MA 多头排列、MACD 金叉位置）
            snap["kline"] = _df_to_records(ind_df, limit=days)
            last = _last_row(ind_df)
            latest = {}
            for k, v in last.items():
                if isinstance(k, str):
                    latest[k] = v
            latest["atr14"] = _compute_atr(ind_df, 14)
            snap["indicators"] = _clean(latest)
            quality["indicators"] = "ok"
            # 可量化操作建议（规则化方向信号 + 量化参考值，纯内存计算）
            advice = compute_advice_signals(code, ind_df, latest, cyq_df)
            snap["advice_signals"] = _clean(advice)
            quality["advice_signals"] = advice.get("signal_quality", "insufficient")
            # 缠论结构（分型/笔/线段/中枢/背驰，纯内存计算）
            chan = compute_chan(code, ind_df, latest)
            snap["chan"] = _clean(chan)
            quality["chan"] = chan.get("quality", "insufficient")
        except Exception:
            snap["kline"] = _df_to_records(df, limit=days)
            snap["indicators"] = None
            snap["advice_signals"] = None
            snap["chan"] = None
            quality["indicators"] = "error"
            quality["advice_signals"] = "error"
            quality["chan"] = "error"
    else:
        snap["kline"] = []
        snap["indicators"] = None
        snap["advice_signals"] = None
        snap["chan"] = None
        quality.setdefault("indicators", "empty")
        quality["advice_signals"] = "insufficient"
        quality["chan"] = "insufficient"

    # 1b) 筹码分布（CYQ）独立数据块
    if "cyq" not in secs:
        snap["cyq"] = None
        snap["cyq_source"] = None
    elif cyq_df is not None and not cyq_df.empty:
        snap["cyq"] = _df_to_records(cyq_df, limit=30)
        # 透传数据源（DataFrame attrs 经 _df_to_records 后丢失，单独存字段）
        snap["cyq_source"] = getattr(cyq_df, "attrs", {}).get("source", "eastmoney")
        quality.setdefault("cyq", "ok")
    else:
        snap["cyq"] = None
        snap["cyq_source"] = None
        quality.setdefault("cyq", "empty")

    # 2) 盘中快照
    if "intraday" in secs:
        try:
            intra = get_intraday(code)
            if intra and intra.get("available"):
                snap["intraday"] = _clean(intra)
                quality["intraday"] = "ok"
            else:
                snap["intraday"] = None
                quality["intraday"] = "not_available"
        except Exception:
            snap["intraday"] = None
            quality["intraday"] = "error"
    else:
        snap["intraday"] = None

    # 3) 个股资金流（近10日主力/超大单/大单/中单/小单净流入）
    ff = None
    if "fund_flow" in secs:
        time.sleep(0.4)  # 数据源间隔，降低东财限流概率
        try:
            ff = get_fund_flow(code)
            snap["fund_flow"] = _df_to_records(ff, limit=10) if ff is not None and not ff.empty else None
            quality["fund_flow"] = "ok" if snap["fund_flow"] else "empty"
        except Exception:
            snap["fund_flow"] = None
            quality["fund_flow"] = "error"
    else:
        snap["fund_flow"] = None

    # 3b) 三把锁（趋势/资金/活跃度 三维共振，纯内存计算；资金流缺失时资金锁置 unknown）
    if "kline" in secs and ind_df is not None:
        try:
            tl = compute_three_locks(code, ind_df, latest, ff)
            snap["three_locks"] = _clean(tl)
            quality["three_locks"] = tl.get("quality", "insufficient")
        except Exception:
            snap["three_locks"] = None
            quality["three_locks"] = "error"
    else:
        snap["three_locks"] = None
        quality["three_locks"] = "insufficient"

    # 3c) 买入/卖出评级（聚合 advice_signals + three_locks + chan，纯内存计算）
    try:
        rating = compute_rating(code, snap.get("advice_signals"),
                                snap.get("three_locks"), snap.get("chan"))
        snap["rating"] = _clean(rating)
        quality["rating"] = rating.get("rating_quality", "insufficient")
    except Exception:
        snap["rating"] = None
        quality["rating"] = "error"

    # 4) 大盘指数（上证近60日，供 Agent 判断大盘环境）
    if "index" in secs:
        time.sleep(0.4)
        try:
            idx = get_index_kline()
            snap["index"] = _df_to_records(idx, limit=60) if idx is not None and not idx.empty else None
            quality["index"] = "ok" if snap["index"] else "empty"
        except Exception:
            snap["index"] = None
            quality["index"] = "error"
    else:
        snap["index"] = None

    # 5) 涨停池（市场情绪面：涨停家数/连板高度/封板资金/所属行业）
    if "zt_pool" not in secs:
        snap["zt_pool"] = None
    else:
        time.sleep(0.4)
        try:
            zt = get_zt_pool()
            zt_recs = _df_to_records(zt, limit=200) if zt is not None and not zt.empty else []
            if zt_recs:
                # 统计摘要 + 明细，Agent 无需自行聚合
                industries = {}
                for r in zt_recs:
                    ind = r.get("所属行业") or "未知"
                    industries[ind] = industries.get(ind, 0) + 1
                boards = [r.get("连板数") for r in zt_recs if isinstance(r.get("连板数"), (int, float))]
                snap["zt_pool"] = {
                    "count": len(zt_recs),
                    "max_board": max(boards) if boards else None,
                    "industry_rank": sorted(
                        [{"industry": k, "count": v} for k, v in industries.items()],
                        key=lambda x: -x["count"],
                    )[:10],
                    "list": zt_recs,
                }
                quality["zt_pool"] = "ok"
            else:
                snap["zt_pool"] = None
                quality["zt_pool"] = "empty"
        except Exception:
            snap["zt_pool"] = None
            quality["zt_pool"] = "error"

    # 6) 新闻（消息面原始文本，交由 Agent 做语义理解）
    if "news" in secs:
        try:
            news = get_news(code)
            snap["news"] = _df_to_records(news, limit=20) if news is not None else []
            quality["news"] = "ok" if snap["news"] else "empty"
        except Exception:
            snap["news"] = []
            quality["news"] = "error"
    else:
        snap["news"] = None

    # 7) 两融（全市场口径，非个股）
    if "margin" in secs:
        try:
            mg = get_margin()
            snap["margin"] = _df_to_records(mg, limit=10) if mg is not None and not mg.empty else None
            quality["margin"] = "ok" if snap["margin"] else "empty"
        except Exception:
            snap["margin"] = None
            quality["margin"] = "error"
    else:
        snap["margin"] = None

    # 8) 北向资金
    if "north_flow" in secs:
        time.sleep(0.4)
        try:
            nf = get_north_flow()
            snap["north_flow"] = _df_to_records(nf, limit=10) if nf is not None and not nf.empty else None
            quality["north_flow"] = "ok" if snap["north_flow"] else "empty"
        except Exception:
            snap["north_flow"] = None
            quality["north_flow"] = "error"
    else:
        snap["north_flow"] = None

    # 9) 解禁（未来60天，该股无解禁时为空列表）
    if "unlock" in secs:
        time.sleep(0.4)
        try:
            ul = get_unlock(code)
            snap["unlock"] = _df_to_records(ul, limit=20) if ul is not None and not ul.empty else []
            quality["unlock"] = "ok" if snap["unlock"] else "none"
        except Exception:
            snap["unlock"] = []
            quality["unlock"] = "error"
    else:
        snap["unlock"] = None

    # 10) 股票名称（从新闻/资金流里取不到时留空，Agent 可用代码检索）
    snap["data_quality"] = quality
    return _clean(snap)


def get_snapshot_json(symbol, days=120, sections=None):
    """get_snapshot 的纯 JSON 版本（供前端侧边栏 function-call 使用）。

    并发保护：本函数在 gateway 事件循环中同步执行，单次约 10s。若前端连点两只
    股票，第二个请求会阻塞整个网关（表现为"网关卡死"）。因此用进程内锁串行化：
    已有快照在构建时，后来者**立即**返回 busy 标记（绝不等待），由前端稍后重试，
    避免第二个请求再次长时间独占事件循环。
    """
    if not _snapshot_lock.acquire(blocking=False):
        return {
            "success": False,
            "busy": True,
            "error": "数据正在加载中，请稍后重试",
            "symbol": norm_symbol(symbol),
        }
    try:
        return get_snapshot(symbol, days=days, sections=sections)
    finally:
        _snapshot_lock.release()


# ---------------------------------------------------------------------------
# 对外暴露函数白名单（gateway 前端可调用）
# ---------------------------------------------------------------------------
PUBLIC_FUNCTIONS = [
    "get_snapshot",
    "get_snapshot_json",
    "get_kline",
    "get_kline_json",
    "get_intraday",
    "get_fund_flow",
    "get_index_kline",
    "get_zt_pool",
    "get_news",
    "get_margin",
    "get_north_flow",
    "get_unlock",
    "get_cyq",
    "watchlist",
    "get_names",
]


def get_names(symbols):
    """
    批量获取股票名称（极轻量，仅调新浪 hq.sinajs.cn 单只行情取名称，不拉行情）。

    供前端自选股列表在打开面板时快速显示名称，避免触发完整行情抓取。
    symbols: 代码列表或逗号分隔字符串。
    返回 {"names": {code: name}, "errors": [...]}
    """
    if isinstance(symbols, str):
        codes = [s.strip() for s in symbols.replace("，", ",").split(",") if s.strip()]
    elif isinstance(symbols, (list, tuple)):
        codes = [str(s).strip() for s in symbols if str(s).strip()]
    else:
        return {"names": {}, "errors": [{"error": "symbols 参数格式不支持"}]}
    names, errors = {}, []
    for c in codes:
        try:
            name = _get_stock_name(c)
            if name:
                names[norm_symbol(c)] = name
            else:
                errors.append({"symbol": c, "error": "未取到名称"})
        except Exception as e:  # noqa: BLE001
            errors.append({"symbol": c, "error": str(e)[:200]})
    return {"names": names, "errors": errors}


def watchlist(symbols):
    """
    批量获取自选股行情快照（前端自选股列表用）。
    symbols: 代码列表或逗号分隔字符串。
    返回 {"items": [ {symbol, name, price, chg_pct, session_state, ...} ], "errors": [...]}
    """
    if isinstance(symbols, str):
        codes = [s.strip() for s in symbols.replace("，", ",").split(",") if s.strip()]
    elif isinstance(symbols, (list, tuple)):
        codes = [str(s).strip() for s in symbols if str(s).strip()]
    else:
        return {"items": [], "errors": [{"error": "symbols 参数格式不支持"}]}

    items, errors = [], []
    is_intraday, session_state = is_trading_session(dt.datetime.now())
    for i, c in enumerate(codes):
        if i > 0:
            time.sleep(0.3)  # 防限流
        try:
            code = norm_symbol(c)
            item = {"symbol": code, "session_state": session_state}
            item["name"] = _get_stock_name(code)
            df = get_kline(code, days=30)
            if df is not None and not df.empty:
                last = df.iloc[-1]
                item["last_close"] = _safe_float(last.get("close"))
                item["date"] = str(last.get("date"))[:10]
                prev = df.iloc[-2] if len(df) >= 2 else None
                if prev is not None:
                    pc = _safe_float(prev.get("close"))
                    if pc and item["last_close"]:
                        item["chg_pct"] = round((item["last_close"] / pc - 1) * 100, 2)
            if is_intraday:
                intra = get_intraday(code)
                if intra and intra.get("available"):
                    item["price"] = intra.get("price")
                    item["chg_pct"] = intra.get("chg_pct")
                    item["intraday"] = True
            if "price" not in item:
                item["price"] = item.get("last_close")
            items.append(item)
        except Exception as e:
            errors.append({"symbol": c, "error": str(e)[:200]})
    return {"items": items, "errors": errors, "session_state": session_state}
