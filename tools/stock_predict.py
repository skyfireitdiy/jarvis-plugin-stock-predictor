# -*- coding: utf-8 -*-
"""
stock_predict 工具：A股多维度原始数据快照（供 Agent 自行分析）。

设计原则：**本工具只提供数据，不做任何预测结论。**
不输出方向/涨跌幅区间/置信度/得分——这些由 Agent（大模型）基于返回的
原始数据自行研判。理由：大模型能理解新闻语义、题材逻辑与盘口异动，
规则引擎只能做关键词计数，且规则口径无法随市场环境灵活调整。

返回内容（结构化文本，便于 Agent 阅读理解）：
  1. 交易时段状态（盘中/午休/盘前/收盘），盘中额外给出实时快照
  2. 日K + 技术指标（MA/MACD/RSI/BOLL/量比/换手/ATR）
  3. 筹码类指标（CYC成本均线/CYS短线盈亏/CYF市场能量/CYR市场强弱/CYD承接/
     CYDD动态承接/CYMR筹码承接率/CYQK博弈K线/CYQKR博弈趋势）
  4. 筹码分布（CYQ：获利比例/平均成本/90与70成本区间及集中度）
  5. 个股主力资金流（近10日）
  6. 市场情绪（涨停池家数/最高连板/行业分布）
  7. 大盘环境（上证近60日）
  8. 消息面新闻原文（交由 Agent 做语义理解）
  9. 两融余额、北向资金、限售解禁
  10. 数据可用性清单（哪项缺失，Agent 据此判断可信度）
"""
import os

_PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_API_PATH = os.path.join(_PLUGIN_DIR, "plugin", "api.py")
import importlib.util as _importlib_util

# 用 spec_from_file_location 动态加载插件私有 api.py（tools 与 plugin 是兄弟目录，
# 不能直接 import；注意必须显式 import importlib.util，只 import importlib 时
# 干净进程里 importlib.util 可能尚未加载，会抛 AttributeError）。
_spec = _importlib_util.spec_from_file_location("stock_predictor_api", _API_PATH)
api = _importlib_util.module_from_spec(_spec)
_spec.loader.exec_module(api)


# ---------------------------------------------------------------------------
# 格式化辅助
# ---------------------------------------------------------------------------
SESSION_TXT = {
    "pre_open": "盘前（未开盘）",
    "trading": "盘中交易中",
    "lunch_break": "午间休市（仍属盘中）",
    "closed": "已收盘",
    "no_data": "无数据",
}


def _f(v, nd=2, suffix=""):
    """安全格式化数值。"""
    if v is None:
        return "—"
    if isinstance(v, (int, float)):
        return f"{v:.{nd}f}{suffix}"
    return str(v)


def _fmt_intraday(snap):
    lines = ["", "【一、盘中实时快照】"]
    if not snap:
        lines.append("  当前非盘中（或盘中数据不可用），无实时快照。")
        return lines
    lines.append(
        f"  数据时间 {snap.get('trade_date')} {snap.get('updated_at')}"
        f"（来源 {snap.get('source')}{'，仅最新价' if snap.get('partial') else ''}）"
    )
    lines.append(f"  现价 {_f(snap.get('price'))}   昨收 {_f(snap.get('prev_close'))}   涨跌 {_f(snap.get('chg_pct'), 2, '%')}")
    lines.append(
        f"  开 {_f(snap.get('open'))}  高 {_f(snap.get('high'))}  低 {_f(snap.get('low'))}  "
        f"均价(VWAP) {_f(snap.get('vwap'), 3)}"
    )
    lines.append(
        f"  相对均价 {_f(snap.get('chg_vs_vwap'), 2, '%')}  相对开盘 {_f(snap.get('chg_vs_open'), 2, '%')}  "
        f"日内位置 {_f(snap.get('pos_in_range'), 1, '%')}"
    )
    lines.append(
        f"  盘中量比 {_f(snap.get('vol_ratio_intraday'))}  30分钟动量 {_f(snap.get('mom30'), 2, '%')}  "
        f"振幅 {_f(snap.get('amplitude'), 2, '%')}  已交易 {snap.get('trade_minutes')} 分钟"
    )
    return lines


def _fmt_indicators(ind):
    lines = ["", "【二、技术指标（最新交易日）】"]
    if not ind:
        lines.append("  技术指标不可用。")
        return lines
    lines.append(f"  日期 {ind.get('date')}  收盘 {_f(ind.get('close'))}  涨跌 {_f(ind.get('chg_pct'), 2, '%')}")
    lines.append(
        f"  MA5 {_f(ind.get('ma5'))}  MA10 {_f(ind.get('ma10'))}  "
        f"MA20 {_f(ind.get('ma20'))}  MA60 {_f(ind.get('ma60'))}"
    )
    lines.append(
        f"  MACD: DIF {_f(ind.get('dif'), 4)}  DEA {_f(ind.get('dea'), 4)}  柱 {_f(ind.get('macd'), 4)}"
    )
    lines.append(
        f"  RSI14 {_f(ind.get('rsi14'), 2)}  BOLL 上 {_f(ind.get('boll_up'))} / 中 {_f(ind.get('boll_mid'))} / 下 {_f(ind.get('boll_low'))}"
    )
    lines.append(
        f"  量比 {_f(ind.get('vol_ratio'))}  换手率 {_f(ind.get('turnover'), 2, '%')}  "
        f"5日均换手 {_f(ind.get('turnover_ma5'), 2, '%')}  ATR14 {_f(ind.get('atr14'))}"
    )
    # 筹码类指标（CY* 家族，基于成本均线与获利盘；仅当数据层算出时展示）
    cy = {
        "CYC5": ind.get("cyc5"), "CYC13": ind.get("cyc13"), "CYC34": ind.get("cyc34"),
        "CYC∞": ind.get("cyc_inf"),
    }
    if any(v is not None for v in cy.values()):
        lines.append(
            "  CYC成本均线  " + "  ".join(f"{k} {_f(v)}" for k, v in cy.items())
        )
    lines.append(
        f"  CYS13(短线盈亏) {_f(ind.get('cys13'), 2, '%')}  "
        f"CYR(市场强弱) {_f(ind.get('cyr'), 3, '%')}  "
        f"CYF(市场能量) {_f(ind.get('cyf'), 1)}  "
        f"获利盘比例 {_f(ind.get('profit_ratio') * 100 if isinstance(ind.get('profit_ratio'), (int, float)) else None, 1, '%')}"
    )
    lines.append(
        f"  CYD(承接) {_f(ind.get('cyd'), 4)}  CYDD(动态承接) {_f(ind.get('cydd'), 1)}  "
        f"CYMR(筹码承接率) {_f(ind.get('cymr'), 2, '%')}"
    )
    lines.append(
        f"  CYQK(博弈K线) {_f(ind.get('cyqk'), 2)}  CYQKR(博弈趋势) {_f(ind.get('cyqkr'), 2)}"
    )
    return lines


def _fmt_cyq(cyq, source=None):
    src_txt = {"eastmoney": "东财源", "tencent_local": "腾讯源本地计算"}.get(source, "东财源")
    lines = [f"", f"【筹码分布（CYQ，{src_txt}）】"]
    if not cyq:
        lines.append("  筹码分布数据不可用（数据源限流或接口异常）。")
        return lines
    last = cyq[-1]
    lines.append(
        f"  最新 {last.get('日期')}  获利比例 {_f(last.get('获利比例') * 100 if isinstance(last.get('获利比例'), (int, float)) else None, 1, '%')}  "
        f"平均成本 {_f(last.get('平均成本'))}"
    )
    lines.append(
        f"  90%成本区间 {_f(last.get('90成本-低'))} ~ {_f(last.get('90成本-高'))}  "
        f"集中度 {_f(last.get('90集中度'), 2, '%')}"
    )
    lines.append(
        f"  70%成本区间 {_f(last.get('70成本-低'))} ~ {_f(last.get('70成本-高'))}  "
        f"集中度 {_f(last.get('70集中度'), 2, '%')}"
    )
    lines.append("  近10日获利比例：" + "  ".join(
        _f(r.get("获利比例") * 100 if isinstance(r.get("获利比例"), (int, float)) else None, 1, "%")
        for r in cyq[-10:]
    ))
    return lines


def _fmt_kline(kline, n=10):
    lines = [f"", f"【三、近 {n} 日K线（含指标）】"]
    if not kline:
        lines.append("  K线数据不可用。")
        return lines
    lines.append("  日期        开      高      低      收      涨跌%   量比   换手%   MA5     MA20")
    for r in kline[-n:]:
        lines.append(
            f"  {str(r.get('date'))[:10]}  "
            f"{_f(r.get('open')):>7} {_f(r.get('high')):>7} {_f(r.get('low')):>7} {_f(r.get('close')):>7} "
            f"{_f(r.get('chg_pct'), 2):>7} {_f(r.get('vol_ratio')):>6} {_f(r.get('turnover'), 2):>6} "
            f"{_f(r.get('ma5')):>7} {_f(r.get('ma20')):>7}"
        )
    return lines


def _fmt_fund_flow(ff):
    lines = ["", "【四、个股主力资金流（近10日）】"]
    if not ff:
        lines.append("  资金流数据不可用（数据源限流或接口异常）。")
        return lines
    lines.append("  日期        收盘    涨跌%   主力净额(万)  主力净占比  超大单净额(万)")
    for r in ff[-10:]:
        main_amt = r.get("主力净流入-净额")
        sup_amt = r.get("超大单净流入-净额")
        lines.append(
            f"  {str(r.get('日期'))[:10]}  {_f(r.get('收盘价')):>7} {_f(r.get('涨跌幅'), 2):>7} "
            f"{_f(main_amt / 10000 if isinstance(main_amt, (int, float)) else None, 1):>12} "
            f"{_f(r.get('主力净流入-净占比'), 2):>10} "
            f"{_f(sup_amt / 10000 if isinstance(sup_amt, (int, float)) else None, 1):>13}"
        )
    return lines


def _fmt_zt(zt):
    lines = ["", "【五、市场情绪（涨停池）】"]
    if not zt:
        lines.append("  涨停池数据不可用。")
        return lines
    lines.append(f"  涨停家数 {zt.get('count')}   最高连板 {zt.get('max_board')}")
    rank = zt.get("industry_rank") or []
    if rank:
        lines.append("  涨停行业分布（前10）：" + "  ".join(f"{x['industry']}({x['count']})" for x in rank))
    lst = zt.get("list") or []
    if lst:
        top = sorted(lst, key=lambda x: -(x.get("连板数") or 0))[:8]
        lines.append("  高标个股：" + "  ".join(
            f"{x.get('名称')}({x.get('连板数')}板)" for x in top
        ))
    return lines


def _fmt_index(idx):
    lines = ["", "【六、大盘环境（上证指数近60日）】"]
    if not idx:
        lines.append("  大盘数据不可用。")
        return lines
    last = idx[-1]
    lines.append(f"  最新 {last.get('date')}  收 {_f(last.get('close'))}")
    for n in (5, 10, 20, 60):
        if len(idx) >= n:
            base = idx[-n].get("close")
            if base:
                lines.append(f"  近{n}日涨跌 {_f((last.get('close') / base - 1) * 100, 2, '%')}")
    lines.append("  近10日收盘：" + "  ".join(_f(r.get("close")) for r in idx[-10:]))
    return lines


def _fmt_news(news):
    lines = ["", "【七、消息面新闻（原文，需语义理解）】"]
    if not news:
        lines.append("  近期无相关新闻。")
        return lines
    for i, n in enumerate(news[:15], 1):
        title = n.get("新闻标题") or ""
        tm = n.get("发布时间") or ""
        src = n.get("文章来源") or ""
        content = (n.get("新闻内容") or "").replace("\n", " ")
        if len(content) > 180:
            content = content[:180] + "…"
        lines.append(f"  {i}. [{tm}] {title}（{src}）")
        if content:
            lines.append(f"     {content}")
    return lines


def _fmt_macro(margin, north, unlock):
    lines = ["", "【八、两融 / 北向 / 解禁】"]
    if margin:
        last = margin[-1]
        keys = [k for k in last.keys() if k not in ("日期",)]
        lines.append(f"  两融（沪市，{last.get('日期')}）：" + "  ".join(
            f"{k} {_f(last.get(k))}" for k in keys[:5]
        ))
    else:
        lines.append("  两融数据不可用。")
    if north:
        for r in north[:4]:
            lines.append(
                f"  北向/南向 {r.get('交易日')} {r.get('板块')}：净买额 {_f(r.get('成交净买额'))}  "
                f"净流入 {_f(r.get('资金净流入'))}"
            )
    else:
        lines.append("  北向资金数据不可用。")
    if unlock:
        lines.append("  未来60天解禁：")
        for r in unlock[:5]:
            lines.append(
                f"    {r.get('解禁时间')}  {r.get('限售股类型')}  "
                f"数量 {_f(r.get('解禁数量'))}  市值 {_f(r.get('实际解禁市值'))}  "
                f"占流通比 {_f(r.get('占解禁前流通市值比例'), 2, '%')}"
            )
    else:
        lines.append("  未来60天无解禁记录。")
    return lines


def _fmt_quality(q):
    lines = ["", "【九、数据可用性】"]
    label = {
        "ok": "✅", "empty": "⚪空", "error": "❌失败",
        "none": "⚪无", "not_available": "⚪非盘中",
    }
    lines.append("  " + "  ".join(f"{k}:{label.get(v, v)}" for k, v in q.items()))
    bad = [k for k, v in q.items() if v == "error"]
    if bad:
        lines.append(f"  ⚠️ 以下数据源本次获取失败，分析时请说明数据缺失：{', '.join(bad)}")
    return lines


_DIRECTION_TXT = {
    "bullish": "偏多",
    "bearish": "偏空",
    "neutral": "中性",
}
_POSITION_TXT = {
    "light": "轻仓",
    "half": "半仓",
    "heavy": "重仓",
}


def _fmt_advice(adv):
    """格式化「可量化操作建议」块（markdown 表格 + 免责声明）。

    仅输出规则化方向信号与量化参考值，**不输出买卖结论**；最终判断由 Agent
    结合新闻/题材/盘口等语义信息给出。
    """
    lines = ["", "【可量化操作建议】（规则化信号模板，供参考，非买卖指令）"]
    if not adv or adv.get("direction") is None:
        lines.append("  信号数据不足，无法给出量化建议模板。")
        return lines
    direction = adv.get("direction")
    score = adv.get("direction_score")
    targets = adv.get("targets") or {}
    pos_txt = _POSITION_TXT.get(adv.get("position"), "观望")
    pos_ratio = adv.get("position_ratio")
    ratio_txt = f"{int(pos_ratio * 100)}%" if isinstance(pos_ratio, (int, float)) else "—"
    rules = "、".join(adv.get("rules_hit") or []) or "无"
    lines.append("  | 项目 | 值 |")
    lines.append("  |---|---|")
    lines.append(f"  | 方向信号 | {_DIRECTION_TXT.get(direction, direction)}（得分 {_f(score, 1)}） |")
    lines.append(f"  | 入场参考 | {_f(adv.get('entry_ref'))} 元 |")
    lines.append(f"  | 止损 | {_f(adv.get('stop_loss'))} 元 |")
    lines.append(
        f"  | 目标价 | T+1: {_f(targets.get('t1'))} / T+5: {_f(targets.get('t5'))} / T+20: {_f(targets.get('t20'))} |"
    )
    lines.append(f"  | 建议仓位 | {pos_txt}（{ratio_txt}） |")
    lines.append(f"  | 时间窗口 | {'/'.join(adv.get('timeframe') or [])} |")
    lines.append(f"  | 依据 | {rules} |")
    lines.append(f"  | 数据充分度 | {adv.get('signal_quality')} |")
    lines.append("  > ⚠️ 以上为基于客观指标的规则化信号模板，非投资建议，不构成买卖指令。")
    return lines


_LOCK_TXT = {
    "locked": "🔒 开", "unlocked": "🔓 关",
    "neutral": "◐ 中性", "unknown": "— 未知",
}
_RESONANCE_TXT = {
    "all_locked": "三锁全亮（趋势+资金+活跃度共振）",
    "all_unlocked": "三锁全灭",
    "partial": "部分共振",
    "insufficient": "数据不足",
}


def _fmt_three_locks(tl):
    """格式化「三把锁」多维共振块（参考信号，非买卖指令）。"""
    lines = ["", "【三把锁】（趋势/资金/活跃度/筹码多维共振，参考信号，非买卖指令）"]
    if not tl:
        lines.append("  三把锁数据不足。")
        return lines
    lines.append("  | 锁 | 状态 |")
    lines.append("  |---|---|")
    lines.append(f"  | 趋势锁（站上MA20+多头排列） | {_LOCK_TXT.get(tl.get('trend_lock'), tl.get('trend_lock'))} |")
    lines.append(f"  | 资金锁（近3日主力净流入同向） | {_LOCK_TXT.get(tl.get('fund_lock'), tl.get('fund_lock'))} |")
    lines.append(f"  | 活跃度锁（量比+相对换手放大） | {_LOCK_TXT.get(tl.get('activity_lock'), tl.get('activity_lock'))} |")
    lines.append(f"  | 筹码锁（获利盘占优且不流失） | {_LOCK_TXT.get(tl.get('chip_lock'), tl.get('chip_lock'))} |")
    lines.append(f"  | 共振 | {_RESONANCE_TXT.get(tl.get('resonance'), tl.get('resonance'))}（开 {tl.get('locked_count', 0)}/4） |")
    fs = tl.get("fund_strength")
    if fs is not None:
        lines.append(f"  | 资金力度 | 近3日主力净流入占成交额 {fs}% |")
    oh = tl.get("overheat")
    if oh is True:
        lines.append("  | ⚠️ 过热 | 趋势锁开但 RSI/乖离过热，买点风险偏高 |")
    lines.append(f"  | 数据充分度 | {tl.get('quality')} |")
    lines.append("  > ⚠️ 三把锁为公开逻辑复刻，非官方算法；仅供参考，不构成买卖指令。")
    return lines


_CHAN_TREND_TXT = {"up": "向上笔", "down": "向下笔"}
_CHAN_DIV_TXT = {"top": "顶背驰", "bottom": "底背驰"}


def _fmt_chan(chan):
    """格式化「缠论」结构块（分型/笔/线段/中枢/背驰，参考信号，非买卖指令）。"""
    lines = ["", "【缠论结构】（分型/笔/线段/中枢/背驰，规则化复刻，参考信号，非买卖指令）"]
    if not chan or chan.get("quality") == "insufficient":
        lines.append("  缠论数据不足（日K不足或无法识别结构）。")
        return lines
    bi = chan.get("bi") or []
    segs = chan.get("segments") or []
    centers = chan.get("centers") or []
    div = chan.get("divergence") or {}
    lines.append("  | 项目 | 值 |")
    lines.append("  |---|---|")
    lines.append(f"  | 笔数量 | {len(bi)} |")
    lines.append(f"  | 线段数量 | {len(segs)} |")
    lines.append(f"  | 中枢数量 | {len(centers)} |")
    if centers:
        c = centers[-1]
        lines.append(f"  | 最近中枢 | {c.get('zd')} ~ {c.get('zg')}（{c.get('bi_count')} 笔） |")
    lines.append(f"  | 趋势方向 | {_CHAN_TREND_TXT.get(chan.get('trend'), chan.get('trend') or '--')} |")
    if div.get("type"):
        lines.append(
            f"  | 背驰 | {_CHAN_DIV_TXT.get(div.get('type'), div.get('type'))}"
            f"（力度比 {div.get('ratio')}） |"
        )
    else:
        lines.append("  | 背驰 | 无 |")
    lines.append(f"  | 数据充分度 | {chan.get('quality')} |")
    lines.append("  > ⚠️ 缠论为公开通行规则的简化复刻（笔/线段/中枢/背驰），存在滞后与主观性；仅供参考，不构成买卖指令。")
    return lines


_RATING_TXT = {
    "strong_buy": "强（买入评级最高档）",
    "buy": "偏强",
    "neutral": "中性",
    "sell": "偏弱",
    "strong_sell": "弱（卖出评级最高档）",
}


def _fmt_rating(rating):
    """格式化「买入/卖出评级」块（聚合 advice_signals + three_locks + chan 评分，参考信号，非买卖指令）。"""
    lines = ["", "【买入/卖出评级】（聚合 advice_signals + three_locks + chan 评分，参考信号，非买卖指令）"]
    if not rating:
        lines.append("  评级数据不足。")
        return lines
    lines.append("  | 项目 | 值 |")
    lines.append("  |---|---|")
    lines.append(f"  | 买入评分 | {_f(rating.get('buy_score'), 1)} / 100 |")
    lines.append(f"  | 卖出评分 | {_f(rating.get('sell_score'), 1)} / 100 |")
    lines.append(f"  | 买入评级 | {_RATING_TXT.get(rating.get('buy_rating'), rating.get('buy_rating') or '--')} |")
    lines.append(f"  | 卖出评级 | {_RATING_TXT.get(rating.get('sell_rating'), rating.get('sell_rating') or '--')} |")
    if rating.get("divergence_veto") == "top":
        lines.append("  | 背驰 | 顶背驰（已计入缠论分量，不再额外降档） |")
    elif rating.get("divergence_veto") == "bottom":
        lines.append("  | 背驰 | 底背驰（已计入缠论分量，不再额外降档） |")
    if rating.get("overheat") is True:
        lines.append("  | ⚠️ 过热否决 | 趋势锁开但 RSI/乖离过热，买入评级已降一档 |")
    lines.append(f"  | 数据充分度 | {rating.get('rating_quality')} |")
    lines.append("  > ⚠️ 评级为规则化信号聚合（advice 45% + 四锁 30% + 缠论 25%），非投资建议，不构成买卖指令。")
    return lines


class StockPredictTool:
    name = "stock_predict"
    description = (
        "获取A股某只股票的完整原始数据快照，供你（Agent）自行做多维度分析。"
        "返回：交易时段状态、盘中实时快照（现价/均价/日内位置/盘中量比/30分钟动量）、"
        "日K+技术指标（MA/MACD/RSI/BOLL/量比/换手/ATR）、筹码类指标"
        "（CYC成本均线/CYS13/CYF/CYR/CYD/CYDD/CYMR/CYQK/CYQKR）、筹码分布CYQ"
        "（获利比例/平均成本/成本区间/集中度）、个股主力资金流、涨停池情绪、"
        "大盘环境、新闻原文、两融/北向/解禁、可量化操作建议（规则化方向信号+量化参考值）、"
        "数据可用性清单。"
        "**本工具不输出任何预测结论**——方向、涨跌幅区间、置信度需你基于这些数据自行研判，"
        "并明确标注盘中/非盘中口径差异与数据缺失情况。输入为股票代码（如 600519）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "A股股票代码，如 600519 或 000001，支持 sh600519 格式"},
            "days": {"type": "integer", "description": "日K回溯天数，默认 120"},
        },
        "required": ["symbol"],
    }

    @staticmethod
    def check() -> bool:
        return True

    def execute(self, args):
        try:
            symbol = (args.get("symbol") or "").strip()
            if not symbol:
                return {"success": False, "stdout": "", "stderr": "缺少参数 symbol（股票代码）"}
            days = args.get("days") or 120
            try:
                days = max(30, min(int(days), 500))
            except Exception:  # noqa: BLE001
                days = 120

            snap = api.get_snapshot(symbol, days=days)
            if not snap:
                return {"success": False, "stdout": "", "stderr": f"未获取到 {symbol} 的数据"}

            state = snap.get("session_state")
            lines = [
                f"📊 股票 {snap.get('code')} 原始数据快照",
                f"数据时间 {snap.get('updated_at')}   交易时段：{SESSION_TXT.get(state, state)}",
                "─" * 60,
            ]
            if not snap.get("kline"):
                lines.append("❌ 未获取到日K数据，请检查股票代码是否正确（或该股已退市/停牌）。")
                lines.append("")
                lines.append(snap.get("disclaimer", api.DISCLAIMER))
                return {"success": True, "stdout": "\n".join(lines), "stderr": ""}

            lines += _fmt_intraday(snap.get("intraday"))
            lines += _fmt_indicators(snap.get("indicators"))
            lines += _fmt_kline(snap.get("kline"), n=10)
            lines += _fmt_cyq(snap.get("cyq"), snap.get("cyq_source"))
            lines += _fmt_fund_flow(snap.get("fund_flow"))
            lines += _fmt_zt(snap.get("zt_pool"))
            lines += _fmt_index(snap.get("index"))
            lines += _fmt_news(snap.get("news"))
            lines += _fmt_macro(snap.get("margin"), snap.get("north_flow"), snap.get("unlock"))
            lines += _fmt_advice(snap.get("advice_signals"))
            lines += _fmt_three_locks(snap.get("three_locks"))
            lines += _fmt_chan(snap.get("chan"))
            lines += _fmt_rating(snap.get("rating"))
            lines += _fmt_quality(snap.get("data_quality") or {})

            lines.append("")
            lines.append("─" * 60)
            lines.append("📌 以上为客观数据汇总，不含任何预测结论。请基于数据自行分析，并注意：")
            lines.append("   · 盘中数据为实时快照，与收盘数据口径不同；")
            lines.append("   · 数据可用性中标注失败/空的维度，分析时应说明缺失。")
            lines.append("")
            lines.append(snap.get("disclaimer", api.DISCLAIMER))
            return {"success": True, "stdout": "\n".join(lines), "stderr": ""}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "stdout": "", "stderr": f"执行异常: {e}"}
