// ============================================================
// usePortfolio.ts — 持仓管理 hook（localStorage 持久化）
// ------------------------------------------------------------
// 计算逻辑统一走 src/lib/portfolio-calc.ts（唯一口径）；
// 实时行情自动合并（含 watchlist 之外的港股，走共享缓存）。
// ============================================================

"use client";

import { useState, useCallback, useEffect, useMemo, useRef } from "react";
import { PORTFOLIO_ENDPOINT } from "@/lib/api-endpoints";
import type { Position, DividendRecord, StockData } from "@/lib/types";
import {
  normalizePositions,
  calcPositionMetrics,
  calcPortfolioSummary,
} from "@/lib/portfolio-calc";
import { usePortfolioStocks } from "./usePortfolioStocks";

const STORAGE_KEY = "ts-stock-monitor:portfolio";

// ─── 持久化 ───────────────────────────────────────────────────

function loadPositions(): Position[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return [];
    // 读取即清洗：归一化字段 + 过滤坏数据（无代码/0股/无成本），并回写修复
    const cleaned = normalizePositions(JSON.parse(raw));
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(cleaned));
    } catch {
      // 回写失败不影响使用
    }
    return cleaned;
  } catch {
    return [];
  }
}

function savePositions(positions: Position[]) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(positions));
  } catch {
    // 静默失败
  }
}

function genId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
}

// ─── 服务端双向同步 ───────────────────────────────────────────
// 原来只有单向回灌：localStorage 为空时才从服务端拉，本地改动从不推回去。
// 结果是浏览器清缓存/换设备后靠服务端救回来，但服务端那份永远停在
// 「最后一次本地为空」的时刻 —— 用户改了半年持仓，服务端还是旧数据。
//
// 现在：
//   读 → 本地空 → 采用服务端；服务端 mtime 比本地记录的新 → 也采用服务端
//        （银河证券同步脚本会直接写 portfolio.json，不比较就会被本地旧数据覆盖）
//   写 → 防抖 800ms 推送服务端，成功后记下当时的 updatedAt 作为「已同步版本」

const SYNCED_AT_KEY = "ts-stock-monitor:portfolio:syncedAt";

function getSyncedAt(): number {
  try {
    return Number(localStorage.getItem(SYNCED_AT_KEY)) || 0;
  } catch {
    return 0;
  }
}

function setSyncedAt(v: number) {
  try {
    localStorage.setItem(SYNCED_AT_KEY, String(v));
  } catch {
    /* 存不了就算了，退化为本地优先 */
  }
}

// 模块级防抖计时器：多个 usePortfolio 实例共享，避免重复写盘
let serverSyncTimer: ReturnType<typeof setTimeout> | null = null;

function pushPortfolioToServer(positions: Position[]): void {
  if (typeof window === "undefined") return;
  if (serverSyncTimer) clearTimeout(serverSyncTimer);
  serverSyncTimer = setTimeout(async () => {
    try {
      const res = await fetch(PORTFOLIO_ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data: positions }),
      });
      const json = await res.json();
      // 记下服务端版本，下次加载据此判断它有没有被别人（银河同步）改过
      if (json?.success && json.updatedAt) setSyncedAt(Number(json.updatedAt));
    } catch {
      // 服务端不可用不影响本地使用；不更新 syncedAt，下次变更会再试
    }
  }, 800);
}

async function syncWithServer(
  local: Position[],
  setPositions: (p: Position[]) => void
): Promise<void> {
  try {
    const res = await fetch(PORTFOLIO_ENDPOINT);
    if (!res.ok) return;
    const json = await res.json();
    const list = Array.isArray(json?.data) ? json.data : [];
    if (!list.length) return;               // 服务端为空不覆盖本地
    const serverAt = Number(json?.updatedAt) || 0;

    // 竞态保护：等待期间用户已改动本地 → 放弃采用服务端
    const localNow = loadPositions();
    if (local.length > 0 && localNow.length !== local.length) return;

    const localEmpty = local.length === 0;
    // 服务端被别人更新过（银河同步脚本写文件 → mtime 变新）；留 1 秒容差
    const serverNewer = serverAt > 0 && serverAt > getSyncedAt() + 1000;

    if (!localEmpty && !serverNewer) return;  // 本地优先

    const cleaned = normalizePositions(list);
    if (!cleaned.length) return;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(cleaned));
    setSyncedAt(serverAt);
    setPositions(cleaned);
  } catch {
    // 服务端不可用时静默，不影响本地使用
  }
}

// ─── Hook ─────────────────────────────────────────────────────

/**
 * @param externalMap 页面级行情（watchlist 内股票），可缺省——
 *                    持仓里不在 watchlist 的股票（港股等）会自动通过
 *                    usePortfolioStocks 拉取并合并
 */
export function usePortfolio(externalMap?: Map<string, StockData>) {
  // hydration 安全：首渲染固定空数组（与 SSR 一致），mount 后再读 localStorage。
  // 若惰性初始化直读 localStorage，PortfolioMiniCard 等组件首渲染与 SSR HTML
  // 不匹配 → React #418 → 事件树与 DOM 脱节（表现为添加自选后表格不刷新）。
  const [positions, setPositions] = useState<Position[]>([]);

  // 挂载后同步：读 localStorage 真实持仓；为空 → 从服务端回灌（每页面加载最多尝试一次）
  const restoredRef = useRef(false);
  useEffect(() => {
    if (restoredRef.current) return;
    restoredRef.current = true;
    if (typeof window === "undefined") return;
    const loaded = loadPositions();
    if (loaded.length > 0) setPositions(loaded);
    // 无论本地有没有都跟服务端比一次版本：
    //   本地空 → 采用服务端；服务端被外部更新 → 采用服务端；否则本地优先
    syncWithServer(loaded, setPositions);
  }, []);

  const persist = useCallback((fn: (prev: Position[]) => Position[]) => {
    setPositions((prev) => {
      const next = fn(prev);
      savePositions(next);
      // 本地为主，但同步一份到服务端 —— 清缓存/换设备靠它恢复
      pushPortfolioToServer(next);
      return next;
    });
  }, []);

  // ── 实时行情合并（共享缓存，多组件只发一次请求） ──────────
  const quoteCodes = useMemo(
    () =>
      positions
        .map((p) => (p.stockCode || p.code || "").toString())
        .filter((c) => c && !(externalMap?.has(c) && externalMap.get(c)?.quote?.currentPrice != null)),
    [positions, externalMap]
  );
  const quoteMap = usePortfolioStocks(quoteCodes);

  const stockDataMap = useMemo(() => {
    const merged = new Map<string, StockData>(externalMap ?? []);
    quoteMap.forEach((v, k) => merged.set(k, v));
    return merged;
  }, [externalMap, quoteMap]);

  // ── CRUD ──────────────────────────────────────────────

  const addPosition = useCallback(
    (p: Omit<Position, "id">) => {
      persist((prev) => [
        ...prev,
        { ...p, id: genId(), baseShares: p.baseShares ?? p.shares, dividends: Array.isArray(p.dividends) ? p.dividends : [] },
      ]);
    },
    [persist]
  );

  const removePosition = useCallback(
    (id: string) => {
      persist((prev) => prev.filter((p) => p.id !== id));
    },
    []
  );

  const updatePosition = useCallback(
    (id: string, partial: Partial<Pick<Position, "shares" | "buyPrice" | "totalCost" | "stockName" | "baseShares" | "lastAddPrice">>) => {
      persist((prev) =>
        prev.map((p) => (p.id === id ? { ...p, ...partial } : p))
      );
    },
    [persist]
  );

  // ── 分红 ───────────────────────────────────────────────

  const addDividend = useCallback(
    (positionId: string, d: Omit<DividendRecord, "id">) => {
      persist((prev) =>
        prev.map((p) =>
          p.id === positionId
            ? { ...p, dividends: [...(p.dividends || []), { ...d, id: genId() }] }
            : p
        )
      );
    },
    [persist]
  );

  const removeDividend = useCallback(
    (positionId: string, dividendId: string) => {
      persist((prev) =>
        prev.map((p) =>
          p.id === positionId
            ? { ...p, dividends: (p.dividends || []).filter((d) => d.id !== dividendId) }
            : p
        )
      );
    },
    [persist]
  );

  // ── 计算指标（统一走 portfolio-calc，唯一口径） ──────────

  // normalized：字段必填（stockCode/totalCost/buyPrice/dividends），
  // 下游组件（表格/环形图/卡片）一律使用它，天然免疫格式差异和坏数据
  const normalized = useMemo(() => normalizePositions(positions), [positions]);

  const metrics = useMemo(() => {
    const m = new Map<string, ReturnType<typeof calcPositionMetrics>>();
    for (const pos of normalized) {
      m.set(pos.id, calcPositionMetrics(pos, stockDataMap.get(pos.stockCode)));
    }
    return m;
  }, [normalized, stockDataMap]);

  const summary = useMemo(
    () => calcPortfolioSummary(normalized, stockDataMap),
    [normalized, stockDataMap]
  );

  return {
    positions: normalized,
    metrics,
    summary,
    stockDataMap,
    addPosition,
    removePosition,
    updatePosition,
    addDividend,
    removeDividend,
  };
}
