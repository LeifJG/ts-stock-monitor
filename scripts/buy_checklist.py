#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
买入前自查引擎（长线视角）

===== 这个脚本解决什么问题 =====

用户是长线价值投资者，真正的问题不是"不知道估值多少"，
而是"想买的时候，所有数据都会看起来支持买入"。

所以这里不是再算一遍估值，而是做一件事：
**把买入决定拆成 8 组必须逐项签字的检查，任何一组不过就亮红灯。**

核心设计原则：
  1. 能算的一律算（估值/质量/股息/财务/周期位置），绝不让用户自己端数据
  2. 算不出的（情绪）做成必答项，不填就不给结论 —— 防的是"绕过清单"
  3. 每条检查都带规则原文（阈值多少、为什么），用户能反驳规则
  4. 结论只分三档：可以买 / 有条件买 / 别买。不给"看起来还行"

===== 与 portfolio_advice.py 的关系 =====

复用它的底层能力（行情、估值缓存、护城河、股息），
并且**走同一条分位口径**（10 年 PE:PB = 6:4 混合）——
两套系统对同一只票给出不同的分位数，是之前踩过的坑。

用法：
  python3 scripts/buy_checklist.py --code 000807 --amount 20000
  python3 scripts/buy_checklist.py --code 000807 --amount 20000 \
      --reason "铝价高位但估值低" --years 3 --answers '{"drop20":"hold","competitors":3}'
  python3 scripts/buy_checklist.py --check      # 自检
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from portfolio_advice import (  # noqa: E402
    analyze_position,
    fetch_tencent_quotes,
    load_valuation_cache,
)

DATA_DIR = ROOT / "data"
CACHE_DIR = ROOT / "cache"


# ============================================================
# 阈值：长线口径，与短线不同，集中定义便于反驳和调整
# ============================================================
# 每条都写清楚"为什么是这个数"，用户不同意可以改这里，而不是在结果里猜。
THRESHOLDS = {
    "valuation": {
        # 分位：长线买的容忍度比短线宽（可以接受 30-50% 合理区间），
        # 但 70% 以上不买 —— 长线的复利被高估值吃掉是最贵的错误
        "pass_below": 50.0,      # <50% → 通过
        "fail_above": 70.0,      # ≥70% → 不买
    },
    "quality": {
        # 护城河评级：poor 直接否，none 提醒（很多周期股本来就没护城河，
        # 但对长线持仓来说"没有护城河"意味着必须靠低估值+周期判断，风险更高）
        "fail_rating": "poor",
        "warn_rating": "none",
    },
    "dividend": {
        # 股息率：长线靠"股息+成长"两条腿。低于 1% 不算否决（成长股），
        # 但要求质量必须过关，且分红率不能超过 100%（借钱分红不可持续）
        "pass_above": 3.0,
        "warn_below": 1.0,
        "payout_fail_above": 100.0,
    },
    "financial": {
        # 负债率：银行/保险/公用事业天然高负债，金融类豁免（见 SECTOR_EXEMPT）
        "debt_fail_above": 70.0,
        "ocf_warn_below": 0.7,   # 经营现金流 / 净利润 < 0.7 → 盈利质量存疑
        "ocf_fail_below": 0.3,   # < 0.3 → 利润基本不是现金
        "gm_drop_warn": -5.0,    # 毛利率 5 年下滑 5pp 以上 → 定价权在流失
    },
    "cycle": {
        # 周期顶识别：PE 分位很低但 PB 分位很高，是"盈利在顶"的典型特征
        # （PE 的分母是当期利润，利润在高位 → PE 被动变低）
        "divergence_warn": 40.0,
    },
    "portfolio": {
        "single_fail_above": 20.0,   # 单只权重 >20% → 太集中
        "single_warn_above": 12.0,
        "industry_warn_above": 40.0, # 单一行业 >40%
        "cash_warn_below": 10.0,     # 现金占比 <10% 还要买 → 没有子弹
    },
    "emotion": {
        # 追涨检测：30 天涨幅超过这个数还要买 → 大概率是情绪
        "chase_warn_above": 15.0,
        "chase_fail_above": 30.0,
        "reason_min_chars": 15,      # 买入理由少于 15 字 → 视为没想清楚
    },
}

# 负债率高但属于商业模式（不是风险）的行业关键词
SECTOR_DEBT_EXEMPT = ("银行", "保险", "证券", "公用事业", "电力", "水务", "燃气", "高速")

# 情绪化买入理由的关键词：出现即判 fail —— 这些词说明理由来自别人而非自己
EMOTION_KEYWORDS = (
    "听说", "大家都说", "都在买", "朋友推荐", "群里", "消息", "内幕",
    "涨得好", "涨得猛", "最近涨", "大V", "博主", "老师", "带单",
    "不买就没了", "怕错过", "追", "跟风", "别人都说",
)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def ensure_stock_data(code: str) -> tuple:
    """确保护城河 / 财务 / 分红三份数据齐全，缺了现场抓。

    为什么必须有这一步：三个缓存只覆盖「已关注的 58 只」，而买入自查的对象
    恰恰是没持仓的新股票 —— 不补抓的话，任何新股跑出来都是一片
    「数据缺失」，清单等于没有。

    抓取失败不抛异常：降级成 unknown，让用户看到「不知道」，
    而不是拿估算值冒充数据（假数字比没数字危险）。
    """
    moat = load_json(DATA_DIR / "moat_cache.json", {}).get(code)
    fin = load_json(DATA_DIR / "financials_cache.json", {}).get(code)
    div = load_json(DATA_DIR / "dividend_yields.json", {}).get(code)
    if moat and fin and div:
        return moat, fin, div

    import subprocess

    py = sys.executable
    # 财务先跑（护城河脚本会读财务缓存）
    if not fin:
        try:
            subprocess.run([py, str(ROOT / "scripts" / "financials_data.py"), code],
                           cwd=str(ROOT), timeout=240, capture_output=True, text=True)
        except Exception:
            pass
    if not moat:
        try:
            subprocess.run([py, str(ROOT / "scripts" / "moat_data.py"), code],
                           cwd=str(ROOT), timeout=300, capture_output=True, text=True)
        except Exception:
            pass

    return (load_json(DATA_DIR / "moat_cache.json", {}).get(code),
            load_json(DATA_DIR / "financials_cache.json", {}).get(code),
            load_json(DATA_DIR / "dividend_yields.json", {}).get(code))


def check(status: str, cid: str, label: str, value: str, detail: str, rule: str) -> dict:
    """统一的检查项结构。status ∈ pass / warn / fail / unknown"""
    return {"id": cid, "label": label, "status": status,
            "value": value, "detail": detail, "rule": rule}


def fmt(v, spec=".1f", dash="—"):
    return dash if v is None else format(v, spec)


# ============================================================
# A. 估值
# ============================================================
def check_valuation(adv: dict) -> dict:
    pct = adv.get("valuationPct")
    window = adv.get("valuationWindow") or ""
    fair = adv.get("fairValue")
    price = adv.get("currentPrice")
    t = THRESHOLDS["valuation"]

    if pct is None:
        return check("unknown", "valuation", "估值分位", "无分位数据",
                     "上市不足 1 年或数据源缺分位。没有分位就没有买入的估值依据，"
                     "只能靠绝对估值和股息判断 —— 这是明确的能力圈外。",
                     "需要 10 年 PE:PB=6:4 混合分位")

    detail = f"{window}分位 {pct:.0f}%"
    if fair:
        prem = (price / fair - 1) * 100
        detail += f"；现价 {price:.2f} vs 合理估值 {fair:.2f}（{'溢价' if prem > 0 else '折价'} {abs(prem):.1f}%）"

    if pct >= t["fail_above"]:
        return check("fail", "valuation", "估值分位", f"{pct:.0f}%（{window}）", detail,
                     f"分位 ≥{t['fail_above']:.0f}% 不买（长线的复利最怕高位买入）")
    if pct >= t["pass_below"]:
        return check("warn", "valuation", "估值分位", f"{pct:.0f}%（{window}）", detail,
                     f"分位 {t['pass_below']:.0f}–{t['fail_above']:.0f}% 属偏贵区间，长线可等更好的价格")
    return check("pass", "valuation", "估值分位", f"{pct:.0f}%（{window}）", detail,
                 f"分位 <{t['pass_below']:.0f}% 属可买区间")


# ============================================================
# B. 质量（护城河 5 维）
# ============================================================
def check_quality(adv: dict, moat: dict | None) -> list[dict]:
    out = []
    q = adv.get("quality") or {}
    rating = q.get("rating") or (moat or {}).get("rating")
    label = q.get("ratingLabel") or (moat or {}).get("ratingLabel") or "无评级"
    score = q.get("score") if q.get("score") is not None else (moat or {}).get("score")
    t = THRESHOLDS["quality"]

    if rating is None:
        out.append(check("unknown", "quality", "护城河", "无评级数据",
                         "缺财务数据，无法评估质量。长线买入必须知道买的是什么生意。",
                         "需要 ≥5 年 ROIC / 毛利率 / 现金流"))
    else:
        detail = f"护城河评分 {fmt(score)}，评级 {label}"
        dims = (moat or {}).get("dims") or {}
        if dims:
            parts = [f"{k} {v.get('score', 0):.0f}/{v.get('max', 0):.0f}"
                     for k, v in dims.items()]
            detail += "；" + " · ".join(parts)
        if rating == t["fail_rating"]:
            out.append(check("fail", "quality", "护城河", f"{label}（{fmt(score)}）", detail,
                             "评级 poor：盈利不能持续覆盖资本成本，长线不适合"))
        elif rating == t["warn_rating"]:
            out.append(check("warn", "quality", "护城河", f"{label}（{fmt(score)}）", detail,
                             "无护城河：只能靠低估值+周期判断，容错空间小"))
        else:
            out.append(check("pass", "quality", "护城河", f"{label}（{fmt(score)}）", detail,
                             "评级 narrow/wide：生意本身能持续赚钱"))

    # 现金创造维度单独拎出来：护城河好但赚不到现金，是会计利润不是生意
    cash = (moat or {}).get("dims", {}).get("现金创造") or {}
    if cash.get("score") is not None and cash.get("max"):
        ratio = cash["score"] / cash["max"]
        status = "pass" if ratio >= 0.6 else ("warn" if ratio >= 0.35 else "fail")
        out.append(check(status, "cash", "现金创造",
                         f"{cash['score']:.0f}/{cash['max']:.0f}",
                         "经营现金流能否覆盖净利润 —— 利润是不是真钱",
                         "得分率 ≥60% 通过"))
    return out


# ============================================================
# C. 股息可持续性
# ============================================================
def check_dividend(adv: dict, div_cache: dict, moat: dict | None) -> list[dict]:
    out = []
    t = THRESHOLDS["dividend"]
    code = str(adv.get("stockCode") or "")
    dy = adv.get("dividendYield")
    dy_src = adv.get("dividendYieldSource")

    # 铁律：只用真实每股分红 / 现价，不用任何"年化/外推/预估"股息率。
    # 云铝案例：2026 中期分红 8.87 元/10 股年化后算成 8.98%，
    # 而近 12 个月真实到手只有 6.41% —— 外推把周期顶部当常态。
    dps = (div_cache.get(code) or {}).get("dividend_per_share")
    if dps and adv.get("currentPrice"):
        dy_real = dps / adv["currentPrice"] * 100
        out.append(check(
            "pass" if dy_real >= t["pass_above"] else ("warn" if dy_real < t["warn_below"] else "warn"),
            "dividend", "股息率（TTM 实付）",
            f"{dy_real:.2f}%",
            f"每股分红 {dps:.3f} 元 ÷ 现价 {adv['currentPrice']:.2f} 元。"
            f"口径：仅统计已实施的分红，不含任何年化外推",
            f"≥{t['pass_above']:.0f}% 属收息资产；<{t['warn_below']:.0f}% 则必须靠成长或低估"))
    elif dy is not None:
        # 估算口径（payout÷PE 或数据源推算）一律 warn，不给 pass。
        # 云铝 8.74% 就是这么来的：把中期分红年化，而近 12 个月真实到手只有 6.41%。
        # 买入决策不能被一个没核实过的估算数推着走。
        out.append(check("warn", "dividend", "股息率（估算，未核实）",
                         f"{dy:.2f}%（{dy_src or '来源未知'}）",
                         "没取到每股分红明细，这是估算值（可能按分红率或年化推算）。"
                         "买入前要回原始公告核实——估算值经常把周期顶部的分红当常态",
                         "估算口径不计入通过项，需核实原始分红公告"))

    # 分红率：超过 100% 说明在分红超出利润，不可持续（可能借钱或卖资产）
    payout = None
    for k in ("payout", "payoutRatio"):
        if (moat or {}).get("dims", {}).get("股东回报", {}).get(k) is not None:
            payout = moat["dims"]["股东回报"][k]
    if payout is None:
        payout = (moat or {}).get("dims", {}).get("股东回报", {}).get("payout_ratio")
    if payout is not None:
        p = payout * 100 if payout <= 1.5 else payout
        status = "fail" if p > t["payout_fail_above"] else ("warn" if p > 80 else "pass")
        out.append(check(status, "payout", "分红率",
                         f"{p:.0f}%",
                         "分红占净利润比例。>80% 需利润稳定；>100% 是在分掉本金",
                         f"≤{t['payout_fail_above']:.0f}% 通过"))
    return out


# ============================================================
# D. 财务安全
# ============================================================
def check_financials(fin: dict | None, moat: dict | None, name: str) -> list[dict]:
    out = []
    t = THRESHOLDS["financial"]
    if not fin:
        out.append(check("unknown", "financial", "财务安全", "无财务数据",
                         "缺负债率/现金流数据，无法判断会不会出问题",
                         "需要最新财报"))
        return out

    debt = fin.get("debtRatio")
    exempt = any(k in (name or "") for k in SECTOR_DEBT_EXEMPT)
    if debt is not None:
        if exempt:
            out.append(check("pass", "debt", "负债率", f"{debt:.1f}%（行业豁免）",
                             "银行/公用事业类负债率高是商业模式（存款、预收），不是偿债风险",
                             "该行业不适用负债率阈值"))
        elif debt > t["debt_fail_above"]:
            out.append(check("fail", "debt", "负债率", f"{debt:.1f}%",
                             "负债过高：周期下行时先杀高杠杆公司",
                             f"≤{t['debt_fail_above']:.0f}% 通过"))
        else:
            out.append(check("pass", "debt", "负债率", f"{debt:.1f}%",
                             "杠杆水平在可接受范围", f"≤{t['debt_fail_above']:.0f}% 通过"))

    ocf = fin.get("ocfToNetProfit")
    if ocf is not None:
        if ocf < t["ocf_fail_below"]:
            st, note = "fail", "利润基本没变成现金，可能是应收账款堆出来的"
        elif ocf < t["ocf_warn_below"]:
            st, note = "warn", "现金流转化偏弱，要盯应收账款和存货"
        else:
            st, note = "pass", "利润有现金支撑"
        out.append(check(st, "ocf", "经营现金流/净利润", f"{ocf:.2f}",
                         note, f"≥{t['ocf_warn_below']:.1f} 通过"))

    gm = fin.get("grossMargin")
    gm_5y = (moat or {}).get("dims", {}).get("定价权", {})
    gm_trend = gm_5y.get("gm_trend")
    if gm is not None:
        detail = f"毛利率 {gm:.1f}%"
        if gm_trend is not None:
            detail += f"，5 年变化 {gm_trend:+.1f}pp"
        if gm_trend is not None and gm_trend < t["gm_drop_warn"]:
            out.append(check("warn", "margin", "毛利率趋势", f"{gm:.1f}%",
                             detail + " —— 持续下滑说明定价权在流失",
                             f"5 年降幅 >{abs(t['gm_drop_warn']):.0f}pp 报警"))
        else:
            out.append(check("pass", "margin", "毛利率", f"{gm:.1f}%", detail,
                             "毛利率稳定或改善"))
    return out


# ============================================================
# E. 周期位置（长线最贵的错误：在盈利顶买入）
# ============================================================
def check_cycle(val: dict | None, adv: dict) -> dict:
    t = THRESHOLDS["cycle"]
    pe_p = (val or {}).get("pe_pct_10y") or (val or {}).get("pe_pct_5y")
    pb_p = (val or {}).get("pb_pct_10y") or (val or {}).get("pb_pct_5y")
    if pe_p is None or pb_p is None:
        return check("unknown", "cycle", "周期位置", "无法判断",
                     "缺 PE 或 PB 分位，不能识别「低 PE 高 PB」的盈利顶特征",
                     "需要 PE 与 PB 分位双向对比")

    gap = pb_p - pe_p
    detail = f"PE 分位 {pe_p:.0f}% / PB 分位 {pb_p:.0f}%，差 {gap:+.0f}pp"
    if gap >= t["divergence_warn"]:
        return check("warn", "cycle", "周期位置", "疑似盈利在高位", 
                     detail + " —— PB 分位远高于 PE 分位：利润在顶，PE 被动变低。"
                     "周期股最典型的买入陷阱就是这时候看着便宜",
                     f"PB 与 PE 分位差 ≥{t['divergence_warn']:.0f}pp 报警")
    if gap <= -t["divergence_warn"]:
        return check("pass", "cycle", "周期位置", "疑似盈利在低位",
                     detail + " —— PE 分位高于 PB：利润在底部，可能是周期反转前的估值高点"
                     "（但对价值买入是有利位置）",
                     "利润低位 + 资产不贵")
    return check("pass", "cycle", "周期位置", "无背离",
                 detail + " —— PE 与 PB 分位一致，没有明显的周期顶/底特征",
                 f"分位差 <{t['divergence_warn']:.0f}pp")


# ============================================================
# F. 组合适配（买多少、买了之后组合变成什么样）
# ============================================================
def check_portfolio(code: str, name: str, amount: float, price: float,
                   portfolio: list[dict], cash: dict | None) -> list[dict]:
    t = THRESHOLDS["portfolio"]
    out = []

    # 现持仓市值（简化：用成本估算，精确市值由前端传现价；这里只做占比判断）
    existing_value = 0.0
    for p in portfolio:
        sh = p.get("shares") or 0
        bp = p.get("buyPrice") or p.get("cost") or 0
        existing_value += sh * bp
    cash_amt = (cash or {}).get("amount") or (cash or {}).get("cash") or 0
    total_before = existing_value + cash_amt
    total_after = total_before  # 买入是现金换股票，总资产不变
    new_value = amount

    if total_after > 0:
        single_pct = new_value / total_after * 100
        if single_pct > t["single_fail_above"]:
            out.append(check("fail", "concentration", "单只权重", f"{single_pct:.1f}%",
                             f"这一笔占组合 {single_pct:.1f}%，超过 {t['single_fail_above']:.0f}% 上限",
                             f"单只 ≤{t['single_fail_above']:.0f}%"))
        elif single_pct > t["single_warn_above"]:
            out.append(check("warn", "concentration", "单只权重", f"{single_pct:.1f}%",
                             f"这一笔占组合 {single_pct:.1f}%，长线可以集中但要确认真懂",
                             f"单只 ≤{t['single_warn_above']:.0f}% 舒适区"))
        else:
            out.append(check("pass", "concentration", "单只权重", f"{single_pct:.1f}%",
                             "单一标的占比在合理范围", f"单只 ≤{t['single_warn_above']:.0f}%"))

    if total_before > 0 and cash_amt > 0:
        cash_pct_after = (cash_amt - amount) / total_after * 100
        if cash_pct_after < 0:
            out.append(check("fail", "cash", "现金充足度", "现金不够",
                             f"现金仅 {cash_amt:,.0f}，这笔要 {amount:,.0f}",
                             "买入金额不能超过可用现金"))
        elif cash_pct_after < t["cash_warn_below"]:
            out.append(check("warn", "cash", "买入后现金占比", f"{cash_pct_after:.1f}%",
                             "买完现金偏薄，下跌时没有补仓弹药",
                             f"买入后现金 ≥{t['cash_warn_below']:.0f}%"))
        else:
            out.append(check("pass", "cash", "买入后现金占比", f"{cash_pct_after:.1f}%",
                             "买完仍留有弹药", f"≥{t['cash_warn_below']:.0f}%"))
    return out


# ============================================================
# G. 情绪自检（清单的灵魂：这几项没有数据能做替你回答）
# ============================================================
def check_emotion(adv: dict, reason: str, answers: dict, price_chg_30d: float | None) -> list[dict]:
    t = THRESHOLDS["emotion"]
    out = []

    # 1) 追涨检测：近 30 天涨幅
    if price_chg_30d is not None:
        if price_chg_30d >= t["chase_fail_above"]:
            out.append(check("fail", "chase", "是不是在追涨", f"近30日 {price_chg_30d:+.1f}%",
                             f"这只票 30 天涨了 {price_chg_30d:.0f}%，此时买入大概率是情绪驱动，"
                             "不是在买公司的价值",
                             f"涨幅 ≥{t['chase_fail_above']:.0f}% 时暂停"))
        elif price_chg_30d >= t["chase_warn_above"]:
            out.append(check("warn", "chase", "是不是在追涨", f"近30日 {price_chg_30d:+.1f}%",
                             f"30 天涨了 {price_chg_30d:.0f}%，问自己：如果它没涨，我还会买吗",
                             f"涨幅 ≥{t['chase_warn_above']:.0f}% 提醒"))
        else:
            out.append(check("pass", "chase", "是不是在追涨", f"近30日 {price_chg_30d:+.1f}%",
                             "近期没有明显上涨，不像情绪驱动", f"<{t['chase_warn_above']:.0f}% 通过"))
    else:
        out.append(check("unknown", "chase", "是不是在追涨", "无 30 日数据",
                         "取不到近 30 日走势", "需要日线数据"))

    # 2) 买入理由的措辞检测 —— 理由来自别人 = 不是你的判断
    reason = (reason or "").strip()
    hit = [k for k in EMOTION_KEYWORDS if k in reason]
    if len(reason) < t["reason_min_chars"]:
        out.append(check("fail", "reason", "买入理由", f"仅 {len(reason)} 字",
                         "写不出理由说明还没想清楚。要求：为什么是这家公司、为什么是现在、"
                         "如果错了会错在哪",
                         f"至少 {t['reason_min_chars']} 字，且必须包含风险"))
    elif hit:
        out.append(check("fail", "reason", "买入理由", f"含情绪化措辞：{'/'.join(hit)}",
                         "理由里出现「听说」「大家都说」「涨得好」这类词，说明判断来源不是你自己。"
                         "请改写成可验证的事实（估值、分红、竞争力）",
                         "不得出现他人影响类措辞"))
    elif not any(k in reason for k in ("风险", "错", "失败", "跌", "缺点")):
        out.append(check("warn", "reason", "买入理由", "未提风险",
                         "理由里只写了为什么好，没写可能怎么错。单边论证是确认偏误的入口",
                         "必须包含「如果错了会怎样」"))
    else:
        out.append(check("pass", "reason", "买入理由", f"{len(reason)} 字，含风险分析",
                         "理由完整且包含反面情形", "≥15 字且包含风险描述"))

    # 3) 下跌承受力（必答）
    drop = (answers or {}).get("drop20")
    mapping = {
        "add": ("pass", "会加仓", "跌 20% 想加仓 —— 说明你买的是价值，价格下跌对你是机会"),
        "hold": ("pass", "会拿住", "跌 20% 能拿住 —— 心理承受力与长线一致"),
        "panic": ("fail", "会慌/想卖", "跌 20% 会慌 —— 说明仓位或认知超过了承受力，"
                                      "先小仓位建，不要一次性买满"),
        "unknown": ("warn", "说不准", "说不准就按「会慌」处理：仓位减半"),
    }
    if drop in mapping:
        st, label, note = mapping[drop]
        out.append(check(st, "drop20", "下跌 20% 会怎样", label, note, "必答项"))
    else:
        out.append(check("fail", "drop20", "下跌 20% 会怎样", "未回答",
                         "这一项不做答就无法评估你的真实风险承受力，清单不完整",
                         "必答项"))

    # 4) 竞争对手（懂不懂这生意）
    comp = (answers or {}).get("competitors")
    try:
        comp_n = int(comp)
    except (TypeError, ValueError):
        comp_n = None
    if comp_n is None:
        out.append(check("fail", "competitors", "同行竞争格局", "未回答",
                         "说不出竞争对手说明没研究过行业", "必答项"))
    elif comp_n >= 3:
        out.append(check("pass", "competitors", "同行竞争格局", f"能说出 {comp_n} 家",
                         "知道对手是谁，才可能判断护城河真伪", "≥3 家"))
    elif comp_n >= 1:
        out.append(check("warn", "competitors", "同行竞争格局", f"能说出 {comp_n} 家",
                         "对手了解得不够，护城河判断可能来自研报而非自己", "≥3 家"))
    else:
        out.append(check("fail", "competitors", "同行竞争格局", "0 家",
                         "说不出一家竞争对手，这笔买入在能力圈外", "≥3 家"))
    return out


# ============================================================
# H. 失效条件（买之前就写清楚什么情况下放弃）
# ============================================================
def build_stop_conditions(adv: dict, checks: list[dict], div_cache: dict | None = None) -> list[str]:
    """买入失效条件：买之前就写清楚什么情况下认错

    铁律：这里的每个数字必须与检查项同源。曾经失效条件用 adv.dividendYield
    （数据源估算 8.65%）而检查项用真实每股分红（TTM 6.36%），
    同一份清单里出现两个股息率 —— 买入依据和失效阈值对不上就没意义了。
    """
    out = []
    pct = adv.get("valuationPct")
    fair = adv.get("fairValue")
    price = adv.get("currentPrice")
    code = str(adv.get("stockCode") or "")

    if pct is not None:
        # 写具体目标数字，不写「现价+10pp」这种要用户自己算的表达式
        target = min(100.0, pct + 10)
        out.append(f"估值分位升破 {target:.0f}%（现 {pct:.0f}%）→ 买入的估值前提消失")
    if fair and price:
        drop_room = (price / fair - 1) * 100
        if drop_room > 0:
            out.append(f"现价已高于合理估值 {drop_room:.1f}% → 需要等回到 {fair:.2f} 以内")

    q = adv.get("quality") or {}
    if q.get("rating") in ("wide", "narrow"):
        out.append(f"护城河评级降为 none/poor（现 {q.get('ratingLabel')}）→ 立即重估，不摊平")
    # 必须用真实到手的股息率（每股分红 ÷ 现价），不能用数据源估算值
    dps = ((div_cache or {}).get(code) or {}).get("dividend_per_share")
    if dps and price:
        dy_ttm = dps / price * 100
        if dy_ttm >= 3:
            out.append(f"分红被砍（TTM 股息率跌破 {dy_ttm * 0.6:.1f}%，现 {dy_ttm:.1f}%）→ 收息逻辑失效")

    for c in checks:
        if c["id"] == "cycle" and c["status"] == "warn":
            out.append("若下期财报净利润同比下滑 >20% → 确认盈利在顶，停止加仓")
        if c["id"] == "ocf" and c["status"] in ("warn", "fail"):
            out.append("若经营现金流/净利润连续两期 <0.7 → 利润质量恶化，退出")

    out.append("出现「买入理由当初没考虑到」的新事实 → 先减仓再研究，不要边跌边找理由")
    return out[:5]


# ============================================================
# 汇总判定
# ============================================================
def judge(checks: list[dict]) -> dict:
    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    unknowns = [c for c in checks if c["status"] == "unknown"]

    if fails:
        return {
            "level": "reject",
            "headline": f"先别买（{len(fails)} 项不通过）",
            "summary": "有一票否决的项目没解决。清单的意义就在这里："
                       "情绪最强的时候，最容易被这些拦下来。",
            "blockers": [f"{c['label']}：{c['value']} — {c['detail']}" for c in fails],
        }
    if len(warns) >= 2 or unknowns:
        bits = []
        if warns:
            bits.append(f"{len(warns)} 项需留意")
        if unknowns:
            bits.append(f"{len(unknowns)} 项数据缺失")
        return {
            "level": "caution",
            "headline": "可以买，但要降规模（" + "、".join(bits) + "）",
            "summary": "没有硬否决项，但没有全绿。建议先建三分之一底仓，"
                       "回落到估值更低的区域再补 —— 长线不是一次性梭哈。",
            "blockers": [],
        }
    return {
        "level": "pass",
        "headline": "各项通过，可以按计划买",
        "summary": "估值、质量、财务、情绪四关都过。仍然建议分批："
                   "长线买入的机会不会一天消失，但判断可能是错的。",
        "blockers": [],
    }


# ============================================================
# 日报模式：扫观察池，只跑自动项
# ============================================================
# 为什么不能直接用完整自查：日报是自动跑的，没人当场回答
# 「跌20%会怎样」「能说出几个对手」。所以这里只输出
# 「值得进一步自查的候选」，结论仍然要点进去人工跑一次。
#
# 这一点必须写清楚，否则日报会把「分位低」包装成「该买了」。

def quick_check(code: str) -> dict | None:
    """单只快速自查（只跑自动可判定的项），失败返回 None 不抛异常"""
    quotes = fetch_tencent_quotes([code]) or {}
    quote = quotes.get(code) or {}
    price = quote.get("price")
    if not price:
        return None

    val = (load_valuation_cache() or {}).get(code) or {}
    try:
        _, fin, div = ensure_stock_data(code)
    except Exception:
        fin, div = None, None

    sim = {"stockCode": code, "stockName": quote.get("name", code),
           "shares": 1, "buyPrice": price, "dividends": []}
    try:
        adv = analyze_position(sim, quote, val) or {}
    except Exception:
        return None

    name = adv.get("stockName") or quote.get("name", code)
    pct = adv.get("valuationPct")
    dps = (div or {}).get("dividend_per_share")
    dy_ttm = (dps / price * 100) if (dps and price) else None
    rating = (adv.get("quality") or {}).get("rating")
    rating_label = (adv.get("quality") or {}).get("ratingLabel")

    debt = (fin or {}).get("debtRatio")
    ocf = (fin or {}).get("ocfToNetProfit")
    exempt = any(k in (name or "") for k in SECTOR_DEBT_EXEMPT)

    # 硬否决项（与完整自查同阈值，只有这些能拦）
    fails = []
    if pct is not None and pct >= THRESHOLDS["valuation"]["fail_above"]:
        fails.append(f"分位 {pct:.0f}% 偏高")
    if rating == "poor":
        fails.append("质量差")
    if debt is not None and not exempt and debt > THRESHOLDS["financial"]["debt_fail_above"]:
        fails.append(f"负债 {debt:.0f}%")
    if ocf is not None and ocf < THRESHOLDS["financial"]["ocf_fail_below"]:
        fails.append("现金流差")

    if fails:
        level, reason = "avoid", "、".join(fails)
    elif pct is None:
        level, reason = "unknown", "无估值分位，无法判断贵贱"
    elif pct < THRESHOLDS["valuation"]["pass_below"]:
        level = "candidate"
        bits = [f"分位 {pct:.0f}%"]
        if dy_ttm is not None:
            bits.append(f"股息 {dy_ttm:.2f}%")
        if rating_label:
            bits.append(rating_label)
        reason = "，".join(bits)
    else:
        level = "watch"
        reason = f"分位 {pct:.0f}%（{adv.get('valuationWindow') or ''}），偏贵区间，等回落"

    return {
        "code": code, "name": name, "price": price,
        "pct": round(pct, 1) if pct is not None else None,
        "divYield": round(dy_ttm, 2) if dy_ttm is not None else None,
        "quality": rating_label, "rating": rating,
        "level": level, "reason": reason,
    }


def scan_watchlist() -> dict:
    """扫 data/watchlist.json 里的待买池"""
    watch = load_json(DATA_DIR / "watchlist.json", {})
    codes = []
    for c in (watch.get("codes") or []):
        c = str(c).strip()
        if c and c not in codes:
            codes.append(c)

    rows, errors = [], []
    # 限 8 只：日报要短，且每只都可能触发抓数据
    for code in codes[:8]:
        try:
            row = quick_check(code)
            if row:
                rows.append(row)
            else:
                errors.append(f"{code} 行情缺失")
        except Exception as exc:
            errors.append(f"{code}: {exc}")

    order = {"candidate": 0, "watch": 1, "unknown": 2, "avoid": 3}
    rows.sort(key=lambda r: order.get(r["level"], 9))
    return {"success": True, "count": len(rows), "rows": rows, "errors": errors,
            "note": watch.get("_说明", "")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", help="股票代码")
    ap.add_argument("--amount", type=float, default=0, help="拟买入金额")
    ap.add_argument("--years", type=float, default=3, help="计划持有年限（长线默认 3 年）")
    ap.add_argument("--reason", default="", help="买入理由（必填，≥15 字且含风险）")
    ap.add_argument("--answers", default="{}", help='自检回答 JSON: {"drop20":"add|hold|panic|unknown","competitors":3}')
    ap.add_argument("--check", action="store_true", help="自检")
    ap.add_argument("--watchlist", action="store_true",
                    help="日报模式：扫 data/watchlist.json 待买池，只跑自动项")
    args = ap.parse_args()

    if args.watchlist:
        print(json.dumps(scan_watchlist(), ensure_ascii=False, indent=2))
        return

    if args.check:
        print(json.dumps({
            "success": True,
            "thresholds": THRESHOLDS,
            "checks": ["valuation", "quality", "dividend", "financial",
                       "cycle", "portfolio", "emotion", "stop_conditions"],
            "note": "阈值全部集中在 THRESHOLDS，可直接修改",
        }, ensure_ascii=False, indent=2))
        return

    if not args.code:
        print(json.dumps({"success": False, "error": "缺少 --code"}, ensure_ascii=False))
        return

    code = str(args.code).strip()
    answers = load_json_str(args.answers)

    # 行情
    quotes = fetch_tencent_quotes([code]) or {}
    quote = quotes.get(code) or {}
    if not quote.get("price"):
        print(json.dumps({"success": False,
                          "error": f"{code} 行情取数失败，无法自查（不猜价格）"},
                         ensure_ascii=False))
        return
    price = quote["price"]

    # 估值缓存
    val_map = load_valuation_cache() or {}
    val = val_map.get(code) or {}

    # 模拟持仓 → 复用 portfolio_advice 的全套口径（保证两处一致）
    shares = max(1, int(args.amount / price)) if (args.amount and price) else 1
    sim_pos = {
        "stockCode": code,
        "stockName": quote.get("name", code),
        "shares": shares,
        "buyPrice": price,          # 假设现在买 → 成本=现价，成本相关指标无意义
        "dividends": [],
    }
    try:
        adv = analyze_position(sim_pos, quote, val) or {}
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"分析失败: {exc}"}, ensure_ascii=False))
        return

    name = adv.get("stockName") or quote.get("name", code)
    # 缺数据现场抓（新股票常见），抓不到就降级 unknown
    moat_one, fin_one, div_one = ensure_stock_data(code)
    moat_cache = {code: moat_one} if moat_one else {}
    fin_cache = {code: fin_one} if fin_one else {}
    div_cache = {code: div_one} if div_one else {}
    portfolio = load_json(DATA_DIR / "portfolio.json", [])
    cash = load_json(DATA_DIR / "cash.json", {})

    # 近 30 日涨幅（追涨检测）
    chg30 = fetch_price_change(code, 30)

    checks: list[dict] = []
    checks.append(check_valuation(adv))
    checks.extend(check_quality(adv, moat_cache.get(code)))
    checks.extend(check_dividend(adv, div_cache, moat_cache.get(code)))
    checks.extend(check_financials(fin_cache.get(code), moat_cache.get(code), name))
    checks.append(check_cycle(val, adv))
    checks.extend(check_portfolio(code, name, args.amount, price, portfolio, cash))
    checks.extend(check_emotion(adv, args.reason, answers, chg30))

    verdict = judge(checks)

    # 长线年限检查：说持有 1 年以下的，本质是短线，不属于这个清单的场景
    if args.years and args.years < 1:
        verdict = {
            "level": "caution",
            "headline": "可以买，但这不是长线买入",
            "summary": f"计划持有 {args.years} 年 —— 这份清单是按 3 年以上设计的，"
                       "短期交易看的是情绪和流动性，与本清单的估值/护城河逻辑不匹配。",
            "blockers": verdict["blockers"],
        }

    print(json.dumps({
        "success": True,
        "code": code,
        "name": name,
        "price": price,
        "amount": args.amount,
        "shares": shares if args.amount else None,
        "holdingYears": args.years,
        "priceChange30d": chg30,
        "checks": checks,
        "verdict": verdict,
        "stopConditions": build_stop_conditions(adv, checks, div_one),
        "counts": {
            "pass": sum(1 for c in checks if c["status"] == "pass"),
            "warn": sum(1 for c in checks if c["status"] == "warn"),
            "fail": sum(1 for c in checks if c["status"] == "fail"),
            "unknown": sum(1 for c in checks if c["status"] == "unknown"),
        },
        "generatedAt": datetime.now().isoformat(),
    }, ensure_ascii=False, indent=2))


def load_json_str(s: str) -> dict:
    try:
        v = json.loads(s) if s else {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def fetch_price_change(code: str, days: int) -> float | None:
    """近 N 个交易日涨跌幅（前复权），失败返回 None —— 不猜"""
    import time
    import urllib.request

    sym = f"sh{code}" if code.startswith(("5", "6", "9")) else (
        f"sz{code}" if code.isdigit() else f"hk{code}")
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(3):
        try:
            url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
                   f"param={sym},day,,,{days + 10},qfq")
            raw = op.open(url, timeout=15).read().decode("utf-8", "ignore")
            data = json.loads(raw)["data"][sym]
            rows = data.get("qfqday") or data.get("day") or []
            if len(rows) < 2:
                return None
            close = [float(r[2]) for r in rows]
            base = close[-min(days, len(close))]
            return round((close[-1] / base - 1) * 100, 2)
        except Exception:
            time.sleep(1.5)
    return None


if __name__ == "__main__":
    main()
