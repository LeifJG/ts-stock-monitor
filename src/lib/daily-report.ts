// ============================================================
// daily-report.ts — 收盘日报生成器（服务端，唯一实现）
// ------------------------------------------------------------
// 取代 scripts/daily_portfolio_report.py（旧版只 print、不落盘、
// 港股汇率缺失、口径与页面不一致）。
//
// 数据源（全部服务端本地/内网，无浏览器依赖）：
//   - data/portfolio.json      持仓（经 usePortfolioSync 自动同步）
//   - /api/stocks 实时行情      fetchFullStockData 直调
//   - data/advice_cache.json   操作建议/网格/PE（portfolio_advice 缓存）
//   - cache/index_valuations.json 指数估值温度表
//
// 口径：与页面完全一致 —— 全部复用 portfolio-calc
//   （normalizePosition 归一化、港股 ×0.86、盈亏含分红回补）。
//
// 幂等规则：交易日（周一~五）北京时间 15:05 后生成当天报告；
//   当天已生成则直接复用；周末复用最近一份报告。
// ============================================================

import * as fs from "fs";
import * as path from "path";
import { fetchFullStockData } from "@/lib/stock-api";
import { runPythonScript } from "@/lib/python-runner";
import { setHkdRate } from "@/lib/stockUtils";
import {
  normalizePositions,
  calcPositionMetrics,
  calcPortfolioSummary,
  type NormalizedPosition,
} from "@/lib/portfolio-calc";
import type { Position, StockData } from "@/lib/types";
import { valuationMarginLabel, gridDistanceLabel } from "@/lib/safety-labels";
import { buildCashPlan } from "@/lib/cash-plan";

const CACHE_DIR = path.join(process.cwd(), "cache");
const REPORT_FILE = path.join(CACHE_DIR, "latest_report.md");
const ADVICE_CACHE = path.join(process.cwd(), "data", "advice_cache.json");
const VALUATION_CACHE = path.join(CACHE_DIR, "index_valuations.json");
const CASH_FILE = path.join(process.cwd(), "data", "cash.json");
const BOND_CACHE = path.join(process.cwd(), "data", "bond_cache.json");

// ─── 时间工具（北京时间 UTC+8） ─────────────────────────────

function beijingNow(): Date {
  return new Date(Date.now() + 8 * 3600 * 1000);
}
function beijingDateStr(): string {
  return beijingNow().toISOString().slice(0, 10);
}
function beijingMinutes(): number {
  const d = beijingNow();
  return d.getUTCHours() * 60 + d.getUTCMinutes();
}
function isTradingDayToday(): boolean {
  const day = beijingNow().getUTCDay();
  return day >= 1 && day <= 5;
}

/** 收盘线：15:05（留 5 分钟等收盘数据落定） */
const CLOSE_OFFSET_MIN = 15 * 60 + 5;

// ─── advice 缓存读取 ────────────────────────────────────────

interface AdviceItem {
  stockCode: string;
  stockName?: string;
  pe?: number | null;
  // 估值侧口径（卖出决策依据，与成本收益率解耦）
  valuationPct?: number | null;
  valuationWindow?: string | null;
  valuationBasis?: string | null;
  fairValue?: number | null;
  fairValueBasis?: string | null;
  fairValuePremiumPct?: number | null;
  costProfitPct?: number | null;
  operations?: Array<{ action: string; reason: string; priority?: string; trigger?: string }>;
  gridLevels?: Array<{ type: string; price: number; label?: string }>;
}

function loadAdviceMap(): Map<string, AdviceItem> {
  const m = new Map<string, AdviceItem>();
  try {
    const raw = JSON.parse(fs.readFileSync(ADVICE_CACHE, "utf-8"));
    // 结构: { timestamp, data: { success, advice: [...] } }
    const list = raw?.data?.advice;
    if (Array.isArray(list)) {
      list.forEach((a: AdviceItem) => m.set(a.stockCode, a));
    }
  } catch {
    // 缓存缺失/损坏 → 无建议板块，不影响日报主体
  }
  return m;
}

// ─── 市场温度表 ─────────────────────────────────────────────

interface IndexValuation {
  code?: string;   // 如 000300（沪深300），用于取代表性分位
  name: string;
  pe?: number;
  pct_5y?: number;
  desc?: string;
  etf?: string;
}

function loadValuations(): { indices: IndexValuation[]; asOf?: string; warnings: string[] } {
  try {
    const raw = JSON.parse(fs.readFileSync(VALUATION_CACHE, "utf-8"));
    // ⚠️ 用 data_date（数据最后一天）而不是 generated_at（抓取时间）。
    // 历史事故：中证接口默认 end_date 写死在 2024-06-04，generated_at 每天在变、
    // 数据其实是两年前的，日报却显示"数据日期 2026-11-03"，误导买入决策。
    let asOf: string | undefined =
      typeof raw?.data_date === "string" ? raw.data_date.slice(0, 10) : undefined;
    if (!asOf) {
      const g = raw?.generated_at;
      if (typeof g === "number") asOf = new Date(g + 8 * 3600 * 1000).toISOString().slice(0, 10);
      else if (typeof g === "string") asOf = g.slice(0, 10);
    }
    const warnings: string[] = Array.isArray(raw?.warnings) ? raw.warnings : [];
    return { indices: Array.isArray(raw?.indices) ? raw.indices : [], asOf, warnings };
  } catch {
    return { indices: [], warnings: [] };
  }
}

// ─── 格式化 ─────────────────────────────────────────────────

const fmt = (v: number | null | undefined, d = 2): string =>
  v != null && Number.isFinite(v) ? v.toFixed(d) : "--";
const fmtPct = (v: number | null | undefined): string =>
  v != null && Number.isFinite(v) ? (v > 0 ? "+" : "") + v.toFixed(2) + "%" : "--";
const fmtMoney = (v: number): string => {
  const sign = v < 0 ? "-" : "";
  const abs = Math.abs(v);
  return abs >= 10000 ? `${sign}¥${(abs / 10000).toFixed(2)}万` : `${sign}¥${abs.toFixed(2)}`;
};

// ─── 幂等检查 ───────────────────────────────────────────────

/** 现有报告是否已经覆盖「本次需要」：交易日 15:05 后需要当日报告；其余时间复用最近一份 */
export function isReportFresh(): boolean {
  try {
    const stats = fs.statSync(REPORT_FILE);
    if (!stats.isFile()) return false;
    const mtime = new Date(stats.mtime.getTime() + 8 * 3600 * 1000); // → 北京时间
    const mtimeDate = mtime.toISOString().slice(0, 10);
    const mtimeMins = mtime.getUTCHours() * 60 + mtime.getUTCMinutes();

    if (mtimeDate !== beijingDateStr()) return false; // 不是今天的报告
    if (!isTradingDayToday()) return true;             // 周末：今天的报告即最新
    return mtimeMins >= CLOSE_OFFSET_MIN;              // 交易日：需在 15:05 后生成
  } catch {
    return false;
  }
}

// ─── 生成 ───────────────────────────────────────────────────

export async function generateDailyReport(force = false): Promise<{ content: string; generatedAt: string }> {
  if (!force && isReportFresh()) {
    return { content: fs.readFileSync(REPORT_FILE, "utf-8"), generatedAt: fs.statSync(REPORT_FILE).mtime.toISOString() };
  }

  // 0) 注入实时港币汇率（P1-5：缓存缺失时沿用默认 0.86）
  try {
    const fx = JSON.parse(fs.readFileSync(path.join(process.cwd(), "cache", "fx_rate.json"), "utf-8"));
    if (typeof fx?.rate === "number") setHkdRate(fx.rate);
  } catch {
    /* 沿用默认 */
  }

  // 1) 持仓（归一化 + 坏数据过滤，与页面同源同口径）
  const raw: Position[] = JSON.parse(
    fs.readFileSync(path.join(process.cwd(), "data", "portfolio.json"), "utf-8")
  );
  const positions = normalizePositions(raw);
  if (positions.length === 0) {
    const empty = `📊 **收盘持仓报告** — ${beijingDateStr()}\n\n暂无持仓数据。\n`;
    writeReport(empty);
    return { content: empty, generatedAt: new Date().toISOString() };
  }

  // 2) 实时行情（含港股）
  const stocks: StockData[] = await fetchFullStockData(positions.map((p) => p.stockCode));
  const stockMap = new Map<string, StockData>();
  stocks.forEach((s) => stockMap.set(s.quote.code, s));

  // 3) 指标（portfolio-calc 唯一口径）+ 建议缓存
  const adviceMap = loadAdviceMap();
  const metrics = new Map<string, ReturnType<typeof calcPositionMetrics>>();
  for (const p of positions) metrics.set(p.id, calcPositionMetrics(p, stockMap.get(p.stockCode)));
  const summary = calcPortfolioSummary(positions, stockMap);

  // 显示名回退链：持仓名 → 行情名 → 建议缓存名 → 代码（portfolio.json 无名称字段）
  const displayName = (pos: NormalizedPosition): string =>
    pos.stockName !== pos.stockCode
      ? pos.stockName
      : stockMap.get(pos.stockCode)?.quote?.name ||
        adviceMap.get(pos.stockCode)?.stockName ||
        pos.stockCode;

  // ── 组装 Markdown ──
  const now = beijingNow();
  const lines: string[] = [];
  lines.push(`📊 **收盘持仓报告** — ${now.toISOString().slice(0, 16).replace("T", " ")}`);
  lines.push("");
  lines.push("---");
  lines.push("");

  for (const pos of positions) {
    const m = metrics.get(pos.id)!;
    const sd = stockMap.get(pos.stockCode);
    const adv = adviceMap.get(pos.stockCode);
    const isHK = pos.stockCode.length === 5;
    const cur = isHK ? "HK$" : "¥";
    const pnlSymbol = m.totalProfit > 0 ? "📈" : m.totalProfit < 0 ? "📉" : "➖";

    lines.push(`### ${pnlSymbol} ${displayName(pos)} (${pos.stockCode})${isHK ? " ·港" : ""}`);
    lines.push("");
    lines.push("| 指标 | 数值 |");
    lines.push("|:---|:---:|");
    lines.push(`| 现价 | ${cur}${fmt(sd?.quote.currentPrice ?? pos.buyPrice)} |`);
    lines.push(`| 成本价 | ${cur}${fmt(pos.buyPrice)} |`);
    lines.push(`| 持仓 | ${pos.shares.toLocaleString()} 股 |`);
    lines.push(`| 盈亏 | ${fmtPct(m.totalProfitPct)}（${fmtMoney(m.totalProfit)}）|`);
    lines.push(`| 市值 | ${fmtMoney(m.marketValue)} |`);
    lines.push(`| 累计分红 | ${fmtMoney(m.totalDividends)} |`);
    const peVal = adv?.pe ?? sd?.fundamentals?.pe;
    // PE<=0（亏损股）无估值参考意义，避免「估值偏低可加仓」类误导
    lines.push(`| PE | ${peVal != null && peVal > 0 ? fmt(peVal, 2) : "亏损，不适用"} |`);
    // 估值侧口径：卖出决策看这两行，不看浮盈百分比
    if (adv?.valuationPct != null) {
      const basis =
        adv.valuationBasis === "PB" ? "PB 分位"
        : adv.valuationBasis === "指数分位" ? "指数分位"
        : "估值分位";
      lines.push(`| ${basis} | ${fmt(adv.valuationPct, 0)}%（${adv.valuationWindow ?? "10年"}） |`);
    }
    if (adv?.fairValue != null) {
      const prem = adv.fairValuePremiumPct;
      const premTxt = prem == null ? "" : `，现价${prem >= 0 ? "溢价" : "折价"} ${Math.abs(prem).toFixed(1)}%`;
      lines.push(`| 合理估值 | ${cur}${fmt(adv.fairValue)}（${adv.fairValueBasis ?? "历史中位数"}${premTxt}） |`);
    }
    lines.push(`| 现价股息率 | ${fmt(sd?.fundamentals?.dividendYield, 2)}% |`);
    if (m.costYield > 0) lines.push(`| 成本股息率 | **${fmt(m.costYield)}%** |`);
    lines.push("");

    const ops = adv?.operations ?? [];
    if (ops.length > 0) {
      lines.push("**📋 操作建议：**");
      for (const op of ops) {
        // 过滤亏损股上的「估值偏低」建议（PE 为负时的误判）
        if (op.action.includes("估值偏低") && peVal != null && peVal <= 0) continue;
        const p = op.priority ?? "info";
        const icon = p === "high" ? "🔴" : p === "medium" ? "🟡" : "🔵";
        // 触发源：让「因为估值」「因为仓位」「纪律/股息」一眼可分
        const tag = op.trigger ? `（${op.trigger}）` : "";
        lines.push(`- ${icon} **${op.action}**${tag}: ${op.reason}`);
      }
      lines.push("");
    }

    const grid = adv?.gridLevels ?? [];
    const buys = grid.filter((g) => g.type === "buy").slice(0, 3);
    const sells = grid.filter((g) => g.type === "sell").slice(0, 3);
    if (buys.length > 0) {
      lines.push(`📐 **网格买入**: ${buys.map((g) => `${cur}${fmt(g.price)}`).join(" / ")}`);
    }
    if (sells.length > 0) {
      lines.push(`📐 **网格卖出**: ${sells.map((g) => `${cur}${fmt(g.price)}`).join(" / ")}`);
    }
    lines.push("");
    lines.push("---");
    lines.push("");
  }

  // 组合汇总（CNY，含分红，与页面一致）
  lines.push("### 📊 组合汇总");
  lines.push("");
  lines.push("| 指标 | 数值 |");
  lines.push("|:---|:---:|");
  lines.push(`| 总投入 | ${fmtMoney(summary.totalInvested)} |`);
  lines.push(`| 当前市值 | ${fmtMoney(summary.totalMarketValue)} |`);
  lines.push(`| 总盈亏 | ${fmtPct(summary.totalProfitPct)}（${fmtMoney(summary.totalProfit)}）|`);
  lines.push(`| 累计分红 | ${fmtMoney(summary.totalDividends)} |`);
  lines.push(`| 年化分红收入 | ${fmtMoney(summary.annualDividendIncome)} |`);
  lines.push(`| 成本股息率 | **${fmt(summary.dividendYieldOnCost)}%** |`);
  lines.push(`| 持仓数 | ${summary.positionCount} 只 |`);
  lines.push("");
  lines.push("---");
  lines.push("");

  // 💵 现金与仓位（分母 = 股票市值 + 现金，没录入就如实说没录入）
  const { indices: rawIndices, asOf, warnings: valWarnings } = loadValuations();
  // 只统计真的算出了分位的指数：unsupported（如深证 399xxx）与 fallback 参考值不参与
  const indices = rawIndices.filter((i) => {
    const st = (i as { status?: string }).status;
    return st !== "unsupported" && st !== "missing" && i.pct_5y != null;
  });
  // 说明：被排除的指数由 cache 的 warnings 统一提示（这里不再重复拼一句）
  const hs300Pct = indices.find((i) => i.code === "000300")?.pct_5y ?? null;
  let cashAmount = 0;
  let cashRecorded = false;
  try {
    const raw = JSON.parse(fs.readFileSync(CASH_FILE, "utf-8"));
    cashAmount = Number(raw?.amount) || 0;
    cashRecorded = typeof raw?.updatedAt === "string";
  } catch {
    // 未录入
  }
  let parkingRate: number | null = null;
  try {
    const b = JSON.parse(fs.readFileSync(BOND_CACHE, "utf-8"));
    parkingRate = b?.repo?.GC007?.rate ?? b?.repo?.GC001?.rate ?? null;
  } catch {
    // 无债券缓存时用默认利率兜底
  }
  const cashPlan = buildCashPlan({
    cash: cashAmount,
    stockValue: summary.totalMarketValue,
    marketPct: hs300Pct,
    parkingRate,
  });

  lines.push("─── 💵 现金与仓位 ───");
  lines.push("");
  if (!cashRecorded) {
    lines.push(`现金未录入 → 仓位无法分析（现按 0 计）。`);
    lines.push(`按沪深300分位 ${hs300Pct != null ? `${hs300Pct.toFixed(0)}%` : "--"}，建议现金占比 ${cashPlan.band.min}–${cashPlan.band.max}%：`);
    lines.push(`股票市值 ${fmtMoney(summary.totalMarketValue)} 时对应约 ${fmtMoney((cashPlan.band.min / 100) * summary.totalMarketValue)}–${fmtMoney((cashPlan.band.max / 100) * summary.totalMarketValue)}。`);
    lines.push(`在页面「可用现金与仓位」录入后，日报即按真实值计算。`);
  } else {
    lines.push(`| 指标 | 数值 |`);
    lines.push(`|:---|:---:|`);
    lines.push(`| 可用现金 | ${fmtMoney(cashAmount)} |`);
    lines.push(`| 股票市值 | ${fmtMoney(summary.totalMarketValue)} |`);
    lines.push(`| 总资产 | ${fmtMoney(cashAmount + summary.totalMarketValue)} |`);
    lines.push(`| 现金占比 | **${cashPlan.ratioPct ?? 0}%**（建议 ${cashPlan.band.min}–${cashPlan.band.max}%）|`);
    lines.push("");
    lines.push(`${cashPlan.level === "short" ? "🔴" : cashPlan.level === "excess" ? "🟡" : "🟢"} ${cashPlan.headline}`);
    if (cashPlan.gapToMin > 0) lines.push(`- 距建议下限还差 ${fmtMoney(cashPlan.gapToMin)}`);
    if (cashPlan.excessAboveMax > 0) lines.push(`- 超出建议上限 ${fmtMoney(cashPlan.excessAboveMax)}`);
    lines.push(`- ${cashPlan.actions[0]}`);
  }
  lines.push("");
  lines.push("---");
  lines.push("");

  // 📅 定投计划 —— 每天报溢价率（场内的确定性成本），失败不拖垮整份日报
  try {
    const planRaw = runPythonScript("investment_plans.py", [], { timeout: 90000 });
    const planData = JSON.parse(planRaw);
    const plans: any[] = planData.plans ?? [];
    if (plans.length > 0) {
      lines.push("─── 📅 定投计划 ───");
      lines.push("");
      lines.push("| 计划 | 模式 | 标的 | 当前判断 | 下次定投 |");
      lines.push("|:---|:---:|:---:|:---|:---:|");
      for (const p of plans) {
        const modeTxt = p.mode === "onsite" ? "场内" : "场外";
        const prem = p.premiumPct == null
          ? "—"
          : `${p.premiumPct > 0 ? "+" : ""}${Number(p.premiumPct).toFixed(2)}%`;
        let verdict: string;
        if (p.mode === "onsite") {
          verdict = p.premiumPct != null && p.premiumPct > p.premiumMax
            ? `🔴 溢价 ${prem} 超上限 ${p.premiumMax}%，不买`
            : `🟢 溢价 ${prem}（上限 ${p.premiumMax}%）`;
        } else {
          verdict = `🟢 按净值申购，无溢价`;
        }
        lines.push(`| ${p.name} | ${modeTxt} | ${p.target ?? "—"} | ${verdict} | ${p.nextDueDate ?? "—"} |`);
      }
      lines.push("");
      // 明细去重：多条计划的均线偏离来自同一指数，重复输出没意义
      const allReasons = Array.from(new Set<string>(plans.flatMap((p: any) => p.reasons ?? [])));
      for (const r of allReasons) lines.push(`- ${r}`);
      // 只补「溢价是什么」，场外/限额的说明已由各计划 reasons 提供，这里再说一遍会重复
      lines.push(`- 溢价率 = 场内市价 ÷ 单位净值 − 1；溢价是**确定性成本**，溢价消失时净值不变、价格回落，那部分实亏`);
      lines.push("");
      lines.push("---");
      lines.push("");
    }
  } catch (e: any) {
    lines.push("─── 📅 定投计划 ───");
    lines.push("");
    lines.push(`⚠️ 定投数据获取失败：${e?.message ?? e}（其余段落不受影响）`);
    lines.push("");
    lines.push("---");
    lines.push("");
  }

  // 🧾 买入自查（待买池）—— 只做筛选，结论留给人工跑完整清单
  // 为什么要单独一段：持仓段讲的是「已买的怎么办」，这段讲的是
  // 「想买的到没到位置」，两件事的触发条件和心理状态完全不同。
  // 语气必须克制：分位低 ≠ 该买，否则日报会变成荐股。
  try {
    const buyRaw = runPythonScript("buy_checklist.py", ["--watchlist"], { timeout: 180000 });
    const startIdx = buyRaw.indexOf("{");
    const buyData = startIdx >= 0 ? JSON.parse(buyRaw.slice(startIdx)) : null;
    const rows: any[] = buyData?.rows ?? [];
    if (rows.length > 0) {
      lines.push("─── 🧾 买入自查（待买池）───");
      lines.push("");
      lines.push("| 标的 | 估值分位 | 股息率(TTM) | 质量 | 判断 |");
      lines.push("|:---|:---:|:---:|:---:|:---|");
      const LEVEL_ICON: Record<string, string> = {
        candidate: "🟢 进入可买区间",
        watch: "🟡 偏贵，等回落",
        avoid: "🔴 有硬伤",
        unknown: "❓ 无分位数据",
      };
      for (const r of rows) {
        const pctTxt = r.pct == null ? "—" : `${Number(r.pct).toFixed(0)}%`;
        const dyTxt = r.divYield == null ? "—" : `${Number(r.divYield).toFixed(2)}%`;
        const icon = LEVEL_ICON[r.level] ?? r.level;
        lines.push(`| ${r.name} ${r.code} | ${pctTxt} | ${dyTxt} | ${r.quality ?? "—"} | ${icon} |`);
      }
      lines.push("");
      const candidates = rows.filter((r) => r.level === "candidate");
      if (candidates.length > 0) {
        lines.push(`- 值得进一步看的：${candidates.map((r) => `${r.name}（${r.reason}）`).join("；")}`);
      }
      // 这一句是这段的灵魂：日报只筛不判
      lines.push(`- 以上只是筛选：分位低 ≠ 该买。点进「买入自查」跑完整清单（估值/质量/财务/周期/情绪自检）再决定`);
      if (buyData?.errors?.length) {
        lines.push(`- ⚠️ 取数失败：${buyData.errors.join("；")}`);
      }
      lines.push("");
      lines.push("---");
      lines.push("");
    }
  } catch (e: any) {
    lines.push("─── 🧾 买入自查（待买池）───");
    lines.push("");
    lines.push(`⚠️ 待买池检查失败：${e?.message ?? e}（其余段落不受影响）`);
    lines.push("");
    lines.push("---");
    lines.push("");
  }

  // 📡 市场温度表
  if (indices.length > 0) {
    lines.push("─── 📡 市场温度表 ───" + (asOf ? `（数据日期 ${asOf}）` : ""));
    lines.push("");
    for (const idx of indices) {
      // 缺分位不能默认成 50%（会显示"适中"，看起来像有数据）
      if (idx.pct_5y == null) continue;
      const pct = idx.pct_5y;
      const [marker, verdict] =
        pct >= 80 ? ["🔴", "⚠️ 偏高"] :
        pct >= 60 ? ["🟡", "中等偏上"] :
        pct >= 40 ? ["🔵", "适中"] :
        ["🟢", "偏低 ✅"];
      lines.push(`${marker} **${idx.name}** PE=${fmt(idx.pe, 2)} · 近5年${pct.toFixed(0)}%分位 · ${verdict}`);
    }
    lines.push("");
    lines.push("> 数据来源：中证指数（滚动市盈率，近5年分位）· PE百分位越低越便宜");
    const staleNotes = Array.from(new Set(valWarnings.filter(Boolean)));
    if (staleNotes.length > 0) {
      lines.push(">");
      for (const n of staleNotes) lines.push(`> ⚠️ ${n}`);
    }
    lines.push("");
  }

  // 🎯 值得关注
  lines.push("─── 🎯 值得关注 ───");
  lines.push("");
  const candidates = indices.filter((i) => (i.pct_5y ?? 100) < 40).sort((a, b) => (a.pct_5y ?? 0) - (b.pct_5y ?? 0));
  if (candidates.length > 0) {
    lines.push("**📉 低估指数（百分位 < 40%），可关注相应 ETF：**");
    for (const idx of candidates) {
      lines.push(`- 🟢 **${idx.name}** (${idx.etf ?? "?"}) PE=${fmt(idx.pe, 2)} · ${(idx.pct_5y ?? 0).toFixed(0)}%分位 · ${idx.desc ?? ""}`);
    }
    lines.push("");
  }

  const divSorted = [...positions]
    .map((p) => ({ p, m: metrics.get(p.id)! }))
    .filter((x) => x.m.costYield > 1)
    .sort((a, b) => b.m.costYield - a.m.costYield)
    .slice(0, 5);
  lines.push("**💰 高股息持仓（按成本股息率排序）：**");
  if (divSorted.length > 0) {
    for (const { p, m } of divSorted) {
      lines.push(`- ${displayName(p)} (${p.stockCode}) 成本股息率 **${fmt(m.costYield, 1)}%** · 现价股息率 ${fmt(stockMap.get(p.stockCode)?.fundamentals?.dividendYield, 1)}%`);
    }
  } else {
    lines.push("- 暂无成本股息率 > 1% 的持仓");
  }
  lines.push("");

  // 💡 安全边际（估值口径：现价相对合理估值；网格距离只作中性信息）
  lines.push("─── 💡 安全边际分析 ───");
  lines.push("");
  for (const pos of positions) {
    const adv = adviceMap.get(pos.stockCode);
    const sd = stockMap.get(pos.stockCode);
    const price = sd?.quote.currentPrice ?? pos.buyPrice;
    const pe = adv?.pe ?? sd?.fundamentals?.pe;
    const grid = adv?.gridLevels ?? [];
    const buyLevels = grid.filter((g) => g.type === "buy");

    let peNote = "";
    if (pe != null && Number.isFinite(pe)) {
      peNote =
        pe <= 0 ? "⚪ PE亏损" :
        pe < 10 ? "🔵 PE偏低" : pe < 15 ? "🟢 PE适中" : pe < 25 ? "🟡 PE偏高" : "🔴 PE高";
    }
    // ① 真·安全边际：现价 vs 合理估值（不再拿网格距离冒充安全垫）
    const safety = valuationMarginLabel(adv?.fairValuePremiumPct);
    // ② 网格距离：中性信息，避免把「波动小」误读成「风险高」
    let gridNote = "";
    if (buyLevels.length > 0 && price > 0) {
      const nearestBuy = Math.max(...buyLevels.map((g) => g.price));
      gridNote = gridDistanceLabel(((price - nearestBuy) / price) * 100);
    }
    if (peNote || safety || gridNote) {
      const parts = [`- **${displayName(pos)}**`];
      if (peNote) parts.push(peNote);
      if (safety) parts.push(safety);
      if (gridNote) parts.push(gridNote);
      lines.push(parts.join(" · "));
    }
  }
  lines.push("");
  lines.push("💡 *操作建议仅供参考，不构成投资建议*");
  lines.push("");

  const content = lines.join("\n");
  writeReport(content);
  return { content, generatedAt: new Date().toISOString() };
}

function writeReport(content: string) {
  if (!fs.existsSync(CACHE_DIR)) fs.mkdirSync(CACHE_DIR, { recursive: true });
  fs.writeFileSync(REPORT_FILE, content, "utf-8");
}
