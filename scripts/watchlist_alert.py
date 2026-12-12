#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
待买池提醒：标的进入/离开可买区间时单独推送

===== 为什么不能每天推 =====

日报里已经有一段「买入自查（待买池）」，每天都会出现。
如果这个提醒也每天推同样的内容，两天之后就会被无视 ——
提醒的价值在于「变化」，不在于「重复」。

所以这里的规则是：
  · 新进入 candidate（可买区间）→ 推
  · 从 candidate 掉出（变贵 / 质量恶化 / 财务出问题）→ 推
  · 状态没变 → 静默退出，一个字都不输出（shell 就不会调用 hermes send）

===== 为什么首次运行不推 =====

第一次跑没有基线状态，如果这时把所有 candidate 都推一遍，
用户会一次性收到 N 条「进入可买区间」—— 而他昨天刚在日报里看过。
首次只建立基线，状态文件落地，从第二次开始才谈得上「变化」。

用法：
  python3 scripts/watchlist_alert.py          # 输出提醒文本（无变化则无输出）
  python3 scripts/watchlist_alert.py --dry    # 只看当前状态，不写状态文件
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from buy_checklist import scan_watchlist  # noqa: E402

DATA_DIR = ROOT / "data"
STATE_FILE = DATA_DIR / "watchlist_state.json"

LEVEL_LABEL = {
    "candidate": "可买区间",
    "watch": "偏贵",
    "avoid": "有硬伤",
    "unknown": "无分位数据",
}


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只看状态，不写状态文件")
    args = ap.parse_args()

    scan = scan_watchlist()
    rows = scan.get("rows") or []

    if not rows:
        # 待买池为空或全部取数失败：静默（errors 写日志由 shell 层处理）
        return

    prev: dict = load_json(STATE_FILE, {})
    first_run = not prev

    alerts: list[str] = []
    new_state: dict = {}
    today = datetime.now().strftime("%Y-%m-%d")

    for r in rows:
        code = r["code"]
        old_level = (prev.get(code) or {}).get("level")
        new_level = r["level"]
        price = r.get("price")
        price_txt = f"现价 {price}" if price is not None else ""

        if new_level == "candidate" and old_level != "candidate":
            alerts.append(
                f"🟢 {r['name']}（{code}）进入可买区间\n"
                f"   {r['reason']}  {price_txt}\n"
                f"   → 点进「买入自查」跑完整清单（含情绪自检）再决定"
            )
        elif old_level == "candidate" and new_level != "candidate":
            alerts.append(
                f"⚪ {r['name']}（{code}）已离开可买区间\n"
                f"   现在：{LEVEL_LABEL.get(new_level, new_level)} —— {r['reason']}\n"
                f"   → 之前若已建仓，重看一次失效条件"
            )

        new_state[code] = {
            "level": new_level,
            "date": today,
            "reason": r["reason"],
            "price": price,
        }

    if not args.dry:
        try:
            STATE_FILE.write_text(
                json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            print(f"[warn] 状态写入失败: {exc}", file=sys.stderr)

    if first_run:
        # 首次只建基线，不推（避免把日报里已出现的内容再轰炸一遍）
        print(
            f"[{today}] 建立待买池基线 {len(rows)} 只，不推送："
            + "、".join(f"{r['name']}={LEVEL_LABEL.get(r['level'], r['level'])}" for r in rows),
            file=sys.stderr,
        )
        return

    if not alerts:
        return  # 静默：shell 看到空输出就不推送

    out = [
        "📬 **待买池提醒**",
        f"日期 {today} · 待买池 {len(rows)} 只",
        "",
    ]
    out.extend(alerts)
    out.append("")
    out.append("（只在状态变化时提醒，不重复推。待买池在 data/watchlist.json 管理）")
    print("\n".join(out))


if __name__ == "__main__":
    main()
