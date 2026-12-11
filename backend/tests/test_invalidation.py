# ============================================================
# test_invalidation.py — 建议失效条件（build_invalidation）
# ------------------------------------------------------------
# 这个功能的目的是把「相信判断」变成「知道边界」：
# 每条建议都带可验证的阈值，越界了判断就该重做。
#
# 最要紧的一组是止盈分类（分位 ≥70 vs 50-70）：
#   第一版统一写「分位回落至 70% 以下」，结果对分位 54% 的美的集团
#   输出「回落至 70% 以下（现 54%）」—— 它本来就在 70% 以下，
#   这句话是废话，而且掩盖了真正的失效点是「跌破 50%」。
# ============================================================

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts"))

import portfolio_advice as pa


def ops(action: str) -> list:
    return [{"action": action, "reason": "", "priority": "high"}]


QUAL_GOOD = {"grade": "good", "ratingLabel": "宽护城河", "score": 80}
QUAL_POOR = {"grade": "poor", "ratingLabel": "无护城河", "score": 30}


# ── 补仓类 ─────────────────────────────────────────────

def test_补仓_带分位闸门与合理估值():
    r = pa.build_invalidation(ops("补仓"), blend_pct=38.0, fair_value=24.0,
                              price=23.0, quality=QUAL_GOOD, window_label="10年", val={})
    assert any("分位升破 50%" in x and "38%" in x for x in r)
    assert any("24.00" in x and "还需涨" in x for x in r)
    # 质量 good 才提示降级风险；已经 poor 的没必要再提
    assert any("质量评级降为 poor" in x for x in r)


def test_补仓_质量已poor时不提示再降级():
    r = pa.build_invalidation(ops("补仓"), blend_pct=38.0, fair_value=24.0,
                              price=23.0, quality=QUAL_POOR, window_label="10年", val={})
    assert not any("质量评级降为 poor" in x for x in r)


def test_补仓_现价已高于合理估值时如实说依据不靠估值():
    """藏格这类：分位 46（可补）但现价远低于合理估值的情况少见；
    这里测反向 —— 现价高于合理估值时分位仍允许补仓的边界"""
    r = pa.build_invalidation(ops("补仓"), blend_pct=45.0, fair_value=80.0,
                              price=90.0, quality=QUAL_GOOD, window_label="10年", val={})
    assert any("不靠估值" in x for x in r)


# ── 暂缓补仓 ────────────────────────────────────────────

def test_暂缓补仓_给出回落到多少才可谈():
    r = pa.build_invalidation(ops("暂缓补仓"), blend_pct=60.0, fair_value=80.0,
                              price=90.0, quality=QUAL_POOR, window_label="10年", val={})
    assert any("80.00" in x and "约需跌" in x for x in r)
    assert any("分位跌破 30%" in x for x in r)


# ── 止盈：两种区间必须分开 ──────────────────────────────

def test_止盈_分位高于70用70阈值():
    r = pa.build_invalidation(ops("部分止盈"), blend_pct=84.0, fair_value=27.9,
                              price=30.5, quality=QUAL_GOOD, window_label="10年", val={})
    assert any("回落至 70%" in x and "84%" in x for x in r)
    assert not any("跌破 50%" in x for x in r)


def test_止盈_分位50到70用50阈值():
    """美的实录：分位 54.2 走的是「仓位再平衡」分支，依据是价格超中位数，
    失效点是分位跌破 50 或价格回到合理估值以下 —— 不是 70"""
    r = pa.build_invalidation(ops("部分止盈"), blend_pct=54.2, fair_value=84.42,
                              price=93.93, quality=QUAL_GOOD, window_label="10年", val={})
    assert any("分位跌破 50%" in x and "54%" in x for x in r), r
    assert not any("回落至 70%" in x for x in r), f"分位 54% 时不该说回落至 70%：{r}"
    # 应给出价格需要跌多少才不用减
    assert any("84.42" in x and "约需跌" in x for x in r)


def test_止盈_质量升为good可作为持有依据():
    r = pa.build_invalidation(ops("减仓"), blend_pct=88.0, fair_value=None,
                              price=None, quality=QUAL_POOR, window_label="5年", val={})
    assert any("质量评级升为 good" in x for x in r)


# ── 数据缺失 ────────────────────────────────────────────

def test_数据缺失_说明何时才有分位():
    """长鑫 0.4 年：还要约 8 个月样本才满 1 年"""
    r = pa.build_invalidation(ops("估值数据缺失·按纪律判断"), blend_pct=None,
                              fair_value=None, price=40.7, quality=QUAL_POOR,
                              window_label="", val={"history_years": 0.4})
    assert any("上市满 1 年" in x and "0.4" in x for x in r)
    assert any("PE 转正" in x for x in r)


def test_数据缺失_无历史年数时给通用表述():
    r = pa.build_invalidation(ops("估值数据缺失·按纪律判断"), blend_pct=None,
                              fair_value=None, price=10.0, quality=None,
                              window_label="", val=None)
    assert any("样本覆盖足够" in x for x in r)
    assert not any("None" in x for x in r)


# ── 其他类别 ────────────────────────────────────────────

def test_持有收息_双向阈值():
    r = pa.build_invalidation(ops("持有收息"), blend_pct=29.3, fair_value=40.6,
                              price=42.5, quality=QUAL_GOOD, window_label="10年", val={})
    assert any("跌破 20%" in x for x in r)
    assert any("升破 80%" in x for x in r)


def test_估值历史低位_说明安全边际何时消失():
    r = pa.build_invalidation(ops("估值历史低位"), blend_pct=3.0, fair_value=147.7,
                              price=82.7, quality=QUAL_POOR, window_label="5年", val={})
    assert any("升破 20%" in x for x in r)
    assert any("147.70" in x and "约需涨" in x for x in r)


def test_投机仓纪律_不靠估值靠仓位():
    r = pa.build_invalidation(ops("投机仓纪律"), blend_pct=1.3, fair_value=None,
                              price=62.0, quality=QUAL_POOR, window_label="全历史3.0年", val={})
    assert any("仓位占比" in x for x in r)
    assert any("分位升破 50%" in x for x in r)


def test_基本面止损_给出撤销条件():
    r = pa.build_invalidation(ops("基本面止损预警"), blend_pct=82.0, fair_value=None,
                              price=10.0, quality=QUAL_POOR, window_label="10年", val={})
    assert any("撤销止损预警" in x for x in r)


# ── 通用约束 ────────────────────────────────────────────

def test_最多三条且去重():
    r = pa.build_invalidation(ops("补仓"), blend_pct=10.0, fair_value=20.0,
                              price=10.0, quality=QUAL_GOOD, window_label="10年", val={})
    assert len(r) <= 3
    assert len(r) == len(set(r))


def test_空建议返回空():
    assert pa.build_invalidation([], 50.0, 10.0, 9.0, QUAL_GOOD, "10年", {}) == []


def test_不输出None或浮点噪声():
    """阈值文本必须干净：不能出现 None、nan、超长小数"""
    for blend in (None, 0.0, 54.2, 84.2):
        r = pa.build_invalidation(ops("补仓"), blend_pct=blend, fair_value=None,
                                  price=None, quality=None, window_label="10年", val=None)
        joined = " ".join(r)
        assert "None" not in joined and "nan" not in joined
