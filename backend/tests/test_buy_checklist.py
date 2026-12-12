# ============================================================
# test_buy_checklist.py — 买入前自查引擎单测
# ============================================================
# 这些测试锁的是「清单的判定逻辑」，全是纯函数，不跑网络。
#
# 锁定的行为（每条都对应一个真实的判断失误）：
#   1. 估算口径的股息率不能判通过 —— 云铝 8.74% 就是这么被误信的
#   2. 买入理由出现「听说/大家都说」必须一票否决
#   3. 说不出竞争对手 / 不答「跌20%会怎样」→ 不能给「可以买」
#   4. 周期股「低 PE 高 PB」要报盈利顶风险
#   5. 银行/公用事业的高负债率不算风险
#   6. 失效条件的股息率必须与检查项同口径（都是 TTM 实付）
#
# ⚠ 全部用虚构代码与虚构数值，禁止抄真实持仓。
# ============================================================

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

spec = importlib.util.spec_from_file_location("buy_checklist", ROOT / "scripts" / "buy_checklist.py")
bc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bc)


def adv(**kw):
    """构造一个 analysis 结果（只填测试需要的字段）"""
    base = {
        "stockCode": "888001",
        "stockName": "虚构股份",
        "currentPrice": 10.0,
        "valuationPct": 20.0,
        "valuationWindow": "10年",
        "fairValue": 12.0,
        "dividendYield": None,
        "quality": {"rating": "narrow", "ratingLabel": "窄护城河", "score": 60.0},
    }
    base.update(kw)
    return base


# ── A. 估值 ─────────────────────────────────────────────

def test_valuation_pass_below_50():
    c = bc.check_valuation(adv(valuationPct=20.0))
    assert c["status"] == "pass"


def test_valuation_warn_between_50_70():
    c = bc.check_valuation(adv(valuationPct=60.0))
    assert c["status"] == "warn"


def test_valuation_fail_above_70():
    c = bc.check_valuation(adv(valuationPct=75.0))
    assert c["status"] == "fail"


def test_valuation_missing_is_unknown_not_neutral():
    """没有分位必须明确 unknown，不能当默认中性放行"""
    c = bc.check_valuation(adv(valuationPct=None))
    assert c["status"] == "unknown"


# ── B. 质量 ─────────────────────────────────────────────

def test_quality_poor_fails():
    out = bc.check_quality(adv(quality={"rating": "poor", "ratingLabel": "无", "score": 20.0}), None)
    assert out[0]["status"] == "fail"


def test_quality_none_warns():
    out = bc.check_quality(adv(quality={"rating": "none", "ratingLabel": "无护城河", "score": 40.0}), None)
    assert out[0]["status"] == "warn"


def test_quality_missing_is_unknown():
    out = bc.check_quality(adv(quality={}), None)
    assert out[0]["status"] == "unknown"


def test_cash_creation_dimension_scored():
    moat = {"dims": {"现金创造": {"score": 3.0, "max": 10}}}
    out = bc.check_quality(adv(), moat)
    cash = [c for c in out if c["id"] == "cash"][0]
    assert cash["status"] == "fail"   # 3/10 低于 35%


# ── C. 股息 ─────────────────────────────────────────────

def test_dividend_uses_real_dps_not_estimate():
    """有每股分红时用真实 TTM，不受 adv.dividendYield（估算）影响"""
    out = bc.check_dividend(adv(), {"888001": {"dividend_per_share": 0.5}}, None)
    d = [c for c in out if c["id"] == "dividend"][0]
    # 0.5 / 10.0 = 5%
    assert "5.00%" in d["value"]
    assert d["status"] == "pass"


def test_dividend_estimate_never_passes():
    """估算口径一律 warn —— 这条防的是云铝 8.74% 那种年化外推"""
    out = bc.check_dividend(adv(dividendYield=8.74, dividendYieldSource="estimate"), {}, None)
    d = [c for c in out if c["id"] == "dividend"][0]
    assert d["status"] == "warn", "估算的股息率不能算通过"
    assert "估算" in d["label"]


def test_payout_above_100_fails():
    moat = {"dims": {"股东回报": {"payout": 1.2}}}
    out = bc.check_dividend(adv(), {}, moat)
    p = [c for c in out if c["id"] == "payout"][0]
    assert p["status"] == "fail"


# ── D. 财务安全 ─────────────────────────────────────────

def test_debt_ratio_fails_above_70():
    out = bc.check_financials({"debtRatio": 85.0, "ocfToNetProfit": 1.1, "grossMargin": 20.0}, None, "虚构股份")
    d = [c for c in out if c["id"] == "debt"][0]
    assert d["status"] == "fail"


def test_bank_high_debt_is_exempt():
    """银行高负债是商业模式，不标红"""
    out = bc.check_financials({"debtRatio": 92.0, "ocfToNetProfit": 1.1}, None, "虚构银行")
    d = [c for c in out if c["id"] == "debt"][0]
    assert d["status"] == "pass"
    assert "豁免" in d["value"]


def test_ocf_below_threshold_fails():
    out = bc.check_financials({"ocfToNetProfit": 0.2}, None, "虚构股份")
    o = [c for c in out if c["id"] == "ocf"][0]
    assert o["status"] == "fail"


def test_missing_financials_is_unknown():
    out = bc.check_financials(None, None, "虚构股份")
    assert out[0]["status"] == "unknown"


# ── E. 周期位置 ─────────────────────────────────────────

def test_low_pe_high_pb_flagged_as_cycle_top():
    """PE 分位低但 PB 分位高 = 利润在顶，周期股最典型的陷阱"""
    c = bc.check_cycle({"pe_pct_10y": 10.0, "pb_pct_10y": 75.0}, adv())
    assert c["status"] == "warn"
    assert "盈利" in c["value"] or "顶" in c["detail"]


def test_consistent_percentiles_pass():
    c = bc.check_cycle({"pe_pct_10y": 30.0, "pb_pct_10y": 35.0}, adv())
    assert c["status"] == "pass"


def test_cycle_missing_percentiles_is_unknown():
    c = bc.check_cycle({}, adv())
    assert c["status"] == "unknown"


# ── G. 情绪自检 ─────────────────────────────────────────

def test_chase_detection_fails_on_big_30d_gain():
    out = bc.check_emotion(adv(), "估值合理，风险可控，这只是理由凑字数用的完整句子", {"drop20": "hold", "competitors": 3}, 35.0)
    ch = [c for c in out if c["id"] == "chase"][0]
    assert ch["status"] == "fail"


def test_chase_detection_warns_on_moderate_gain():
    out = bc.check_emotion(adv(), "估值合理，风险可控，这只是理由凑字数用的完整句子", {"drop20": "hold", "competitors": 3}, 20.0)
    ch = [c for c in out if c["id"] == "chase"][0]
    assert ch["status"] == "warn"


def test_reason_with_emotion_keyword_fails():
    """买 $入理由里出现「听说」直接否决"""
    out = bc.check_emotion(adv(), "听说这家公司要涨，大家都说好，风险还不知道", {"drop20": "hold", "competitors": 3}, 5.0)
    r = [c for c in out if c["id"] == "reason"][0]
    assert r["status"] == "fail"
    assert "听说" in r["value"]


def test_reason_too_short_fails():
    out = bc.check_emotion(adv(), "便宜", {"drop20": "hold", "competitors": 3}, 5.0)
    r = [c for c in out if c["id"] == "reason"][0]
    assert r["status"] == "fail"


def test_reason_without_risk_warns():
    out = bc.check_emotion(adv(), "这家公司估值便宜而且分红很高值得长期持有", {"drop20": "hold", "competitors": 3}, 5.0)
    r = [c for c in out if c["id"] == "reason"][0]
    assert r["status"] == "warn"


def test_unanswered_drop20_fails():
    """不答「跌20%会怎样」不能放行"""
    out = bc.check_emotion(adv(), "估值合理，风险可控，这只是理由凑字数用的完整句子", {}, 5.0)
    d = [c for c in out if c["id"] == "drop20"][0]
    assert d["status"] == "fail"


def test_panic_on_drop_fails():
    out = bc.check_emotion(adv(), "估值合理，风险可控，这只是理由凑字数用的完整句子",
                           {"drop20": "panic", "competitors": 3}, 5.0)
    d = [c for c in out if c["id"] == "drop20"][0]
    assert d["status"] == "fail"


def test_unknown_competitors_zero_fails():
    out = bc.check_emotion(adv(), "估值合理，风险可控，这只是理由凑字数用的完整句子",
                           {"drop20": "hold", "competitors": 0}, 5.0)
    c = [c for c in out if c["id"] == "competitors"][0]
    assert c["status"] == "fail"


# ── H. 结论判定 ─────────────────────────────────────────

def make(statuses):
    return [{"id": f"c{i}", "label": f"检查{i}", "status": s,
             "value": "v", "detail": "d", "rule": "r"} for i, s in enumerate(statuses)]


def test_any_fail_rejects():
    v = bc.judge(make(["pass", "pass", "fail"]))
    assert v["level"] == "reject"
    assert len(v["blockers"]) == 1


def test_two_warns_is_caution():
    v = bc.judge(make(["pass", "warn", "warn"]))
    assert v["level"] == "caution"


def test_unknown_triggers_caution():
    v = bc.judge(make(["pass", "unknown"]))
    assert v["level"] == "caution"


def test_all_pass():
    v = bc.judge(make(["pass", "pass"]))
    assert v["level"] == "pass"


# ── I. 失效条件口径一致 ─────────────────────────────────

def test_stop_condition_uses_ttm_not_estimate():
    """失效条件的股息率必须与检查项同源（TTM 实付），不能用 adv 的估算值"""
    a = adv(dividendYield=8.74)          # 估算口径
    div = {"888001": {"dividend_per_share": 0.5}}   # 真实 → 5%
    conds = bc.build_stop_conditions(a, [], div)
    joined = " ".join(conds)
    assert "8.7" not in joined, f"失效条件里出现了估算值: {joined}"
    assert "5.0%" in joined or "3.0%" in joined   # 5% × 0.6 = 3.0%


# ── J. 日报模式（待买池扫描）────────────────────────────
#
# 日报是自动跑的，没人当场回答「跌20%会怎样」，所以这里只跑自动项，
# 输出的是「值得进一步自查的候选」。测试锁定的是等级判定与排序，
# 不是取数（取数走 monkeypatch）。

@pytest.fixture()
def fake_market(monkeypatch, tmp_path):
    """把行情/分析/补抓全部替换掉，只测判定逻辑"""
    monkeypatch.setattr(bc, "DATA_DIR", tmp_path)
    monkeypatch.setattr(bc, "ensure_stock_data", lambda code: (None, None, None))
    monkeypatch.setattr(bc, "load_valuation_cache", lambda: {})
    monkeypatch.setattr(bc, "fetch_tencent_quotes",
                        lambda codes: {c: {"name": f"虚构{c}", "price": 10.0} for c in codes})

    state = {"pct": 20.0, "rating": "narrow", "debt": 20.0, "ocf": 1.2}

    def fake_analyze(pos, quote, val=None):
        return {
            "stockCode": pos["stockCode"],
            "stockName": quote.get("name"),
            "currentPrice": quote.get("price"),
            "valuationPct": state["pct"],
            "valuationWindow": "10年",
            "quality": {"rating": state["rating"], "ratingLabel": "窄护城河"},
        }

    monkeypatch.setattr(bc, "analyze_position", fake_analyze)

    import json as _json
    (tmp_path / "watchlist.json").write_text(_json.dumps({"codes": []}), encoding="utf-8")

    def set_watch(codes):
        (tmp_path / "watchlist.json").write_text(_json.dumps({"codes": codes}), encoding="utf-8")

    return state, set_watch


def test_watchlist_low_percentile_is_candidate(fake_market):
    state, set_watch = fake_market
    state["pct"] = 20.0
    state["rating"] = "narrow"
    set_watch(["888001"])
    r = bc.scan_watchlist()
    assert r["count"] == 1
    assert r["rows"][0]["level"] == "candidate"


def test_watchlist_mid_percentile_is_watch(fake_market):
    state, set_watch = fake_market
    state["pct"] = 60.0
    set_watch(["888002"])
    r = bc.scan_watchlist()
    assert r["rows"][0]["level"] == "watch"


def test_watchlist_high_percentile_is_avoid(fake_market):
    state, set_watch = fake_market
    state["pct"] = 80.0
    set_watch(["888003"])
    r = bc.scan_watchlist()
    assert r["rows"][0]["level"] == "avoid"


def test_watchlist_poor_quality_is_avoid(fake_market):
    state, set_watch = fake_market
    state["pct"] = 20.0
    state["rating"] = "poor"
    set_watch(["888004"])
    r = bc.scan_watchlist()
    assert r["rows"][0]["level"] == "avoid"
    assert "质量" in r["rows"][0]["reason"]


def test_watchlist_no_percentile_is_unknown(fake_market):
    state, set_watch = fake_market
    state["pct"] = None
    set_watch(["888005"])
    r = bc.scan_watchlist()
    assert r["rows"][0]["level"] == "unknown"


def test_watchlist_sorted_candidates_first(fake_market):
    """candidate 必须排在 watch/avoid 前面，否则日报第一条就是不能买的"""
    state, set_watch = fake_market
    set_watch(["888001", "888002", "888003"])
    # quick_check 对每只调用同一 state，这里改用按代码返回不同分位
    orig = bc.analyze_position
    pcts = {"888001": 80.0, "888002": 60.0, "888003": 20.0}

    def by_code(pos, quote, val=None):
        state["pct"] = pcts[pos["stockCode"]]
        return orig(pos, quote, val)
    bc.analyze_position = by_code
    try:
        r = bc.scan_watchlist()
        levels = [x["level"] for x in r["rows"]]
        assert levels[0] == "candidate", levels
    finally:
        bc.analyze_position = orig


def test_watchlist_dedupes_codes(fake_market):
    _, set_watch = fake_market
    set_watch(["888001", "888001", " 888001 "])
    r = bc.scan_watchlist()
    assert r["count"] == 1


def test_watchlist_caps_at_eight(fake_market):
    """日报要短，且每只都可能触发抓数据 —— 上限 8 只"""
    _, set_watch = fake_market
    set_watch([f"8880{i:02d}" for i in range(1, 15)])
    r = bc.scan_watchlist()
    assert r["count"] <= 8


def test_watchlist_empty_file(fake_market):
    _, set_watch = fake_market
    set_watch([])
    r = bc.scan_watchlist()
    assert r["count"] == 0
    assert r["rows"] == []


def test_watchlist_missing_price_goes_to_errors(monkeypatch, fake_market):
    state, set_watch = fake_market
    monkeypatch.setattr(bc, "fetch_tencent_quotes", lambda codes: {})
    set_watch(["888001"])
    r = bc.scan_watchlist()
    assert r["count"] == 0
    assert r["errors"], "行情缺失要报错，不能静默算成 0"


# ── K. 待买池推送提醒（只在状态变化时推）──────────────
#
# 提醒的价值在「变化」，不在「重复」。这些测试锁定的就是这条：
# 状态没变必须完全静默，否则每天推一条同样的「可买」，两天后被无视。

@pytest.fixture()
def alert_env(monkeypatch, tmp_path):
    """把 scan_watchlist 和状态文件都换成可控的"""
    import importlib.util as _iu

    spec2 = _iu.spec_from_file_location("watchlist_alert", ROOT / "scripts" / "watchlist_alert.py")
    wa = _iu.module_from_spec(spec2)
    spec2.loader.exec_module(wa)

    monkeypatch.setattr(wa, "DATA_DIR", tmp_path)
    monkeypatch.setattr(wa, "STATE_FILE", tmp_path / "watchlist_state.json")

    box = {"rows": []}

    def fake_scan():
        return {"success": True, "count": len(box["rows"]), "rows": box["rows"], "errors": []}

    monkeypatch.setattr(wa, "scan_watchlist", fake_scan)

    def set_rows(rows):
        box["rows"] = rows

    def set_state(state):
        import json as _json
        (tmp_path / "watchlist_state.json").write_text(_json.dumps(state), encoding="utf-8")

    def read_state():
        import json as _json
        return _json.loads((tmp_path / "watchlist_state.json").read_text(encoding="utf-8"))

    return wa, set_rows, set_state, read_state


def row(code="888001", level="candidate", name="虚构A", reason="分位 20%"):
    return {"code": code, "name": name, "price": 10.0, "pct": 20.0,
            "divYield": 5.0, "quality": "窄护城河", "rating": "narrow",
            "level": level, "reason": reason}


def test_alert_first_run_is_silent(alert_env, capsys, monkeypatch):
    """首次只建基线，不推 —— 避免把日报里已出现的内容再轰一遍"""
    wa, set_rows, set_state, read_state = alert_env
    set_rows([row()])
    monkeypatch.setattr(sys, "argv", ["x"])
    wa.main()
    out = capsys.readouterr().out
    assert out.strip() == "", "首次运行不应输出推送内容"
    assert read_state()["888001"]["level"] == "candidate", "但基线必须落地"


def test_alert_entering_candidate_pushes(alert_env, capsys, monkeypatch):
    wa, set_rows, set_state, _ = alert_env
    set_rows([row(level="candidate")])
    set_state({"888001": {"level": "watch", "date": "2026-01-01"}})
    monkeypatch.setattr(sys, "argv", ["x"])
    wa.main()
    out = capsys.readouterr().out
    assert "进入可买区间" in out
    assert "888001" in out


def test_alert_leaving_candidate_pushes(alert_env, capsys, monkeypatch):
    """从可买区间掉出也要推 —— 用户可能正在犹豫，标的恶化了必须知道"""
    wa, set_rows, set_state, _ = alert_env
    set_rows([row(level="avoid", reason="质量差")])
    set_state({"888001": {"level": "candidate", "date": "2026-01-01"}})
    monkeypatch.setattr(sys, "argv", ["x"])
    wa.main()
    out = capsys.readouterr().out
    assert "已离开可买区间" in out
    assert "质量差" in out


def test_alert_no_change_is_silent(alert_env, capsys, monkeypatch):
    """状态没变必须一个字都不输出，shell 才不会推送"""
    wa, set_rows, set_state, _ = alert_env
    set_rows([row(level="candidate")])
    set_state({"888001": {"level": "candidate", "date": "2026-01-01"}})
    monkeypatch.setattr(sys, "argv", ["x"])
    wa.main()
    assert capsys.readouterr().out.strip() == ""


def test_alert_watch_to_watch_silent(alert_env, capsys, monkeypatch):
    """非 candidate 之间的变化（偏贵→有硬伤）不推，避免噪音"""
    wa, set_rows, set_state, _ = alert_env
    set_rows([row(level="avoid")])
    set_state({"888001": {"level": "watch", "date": "2026-01-01"}})
    monkeypatch.setattr(sys, "argv", ["x"])
    wa.main()
    assert capsys.readouterr().out.strip() == ""


def test_alert_dry_does_not_write_state(alert_env, monkeypatch):
    wa, set_rows, set_state, read_state = alert_env
    set_rows([row(level="avoid")])
    set_state({"888001": {"level": "candidate", "date": "2026-01-01"}})
    monkeypatch.setattr(sys, "argv", ["x", "--dry"])
    wa.main()
    assert read_state()["888001"]["level"] == "candidate", "--dry 不应改状态文件"


def test_alert_empty_watchlist_silent(alert_env, capsys, monkeypatch):
    wa, set_rows, set_state, _ = alert_env
    set_rows([])
    set_state({"888001": {"level": "candidate"}})
    monkeypatch.setattr(sys, "argv", ["x"])
    wa.main()
    assert capsys.readouterr().out.strip() == ""


def test_stop_condition_valuation_target_is_concrete():
    """写具体目标分位，不写「现价+10pp」这种要用户自己算的表达式"""
    conds = bc.build_stop_conditions(adv(valuationPct=20.0), [], {})
    assert any("30%" in c for c in conds), conds
