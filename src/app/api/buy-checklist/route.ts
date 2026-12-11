// ============================================================
// src/app/api/buy-checklist/route.ts — 买入前自查 API
// ============================================================
// GET /api/buy-checklist?code=000807&amount=20000&years=3
//      &reason=...&answers={"drop20":"hold","competitors":3}
//
// 计算全部在 scripts/buy_checklist.py，这里只做参数校验 + HTTP 包装。
// 与 portfolio-advice 走同一套估值口径（10 年 PE:PB=6:4），
// 否则同一只票在两个页面显示不同分位 —— 之前踩过。
//
// 不做缓存：买入决策要的是"此刻"的判断，而底层数据（估值/财务/分红）
// 各自有自己的缓存，脚本侧已经处理了。
//
// 唯一的慢路径：新股票没有护城河/财务缓存时，脚本会现场抓（最长几分钟），
// 所以超时给到 300 秒。前端要显示「正在抓取财务数据」。

import { NextRequest, NextResponse } from "next/server";
import { runPythonScript } from "@/lib/python-runner";

export const dynamic = "force-dynamic";
export const maxDuration = 300;

export async function GET(request: NextRequest) {
  const sp = request.nextUrl.searchParams;
  const code = (sp.get("code") || "").trim();
  const amount = sp.get("amount") || "0";
  const years = sp.get("years") || "3";
  const reason = sp.get("reason") || "";
  const answers = sp.get("answers") || "{}";

  if (!code) {
    return NextResponse.json(
      { success: false, error: "缺少 code 参数" },
      { status: 400 }
    );
  }

  // 买入理由的长度下限在脚本里判（含关键词检测），这里只拦完全空的
  const args = [
    "--code", code,
    "--amount", amount,
    "--years", years,
    "--reason", reason,
    "--answers", answers,
  ];

  let raw: string;
  try {
    raw = runPythonScript("buy_checklist.py", args, { timeout: 300000 });
  } catch (err: any) {
    return NextResponse.json(
      { success: false, error: `自查脚本执行失败: ${err?.message || err}` },
      { status: 500 }
    );
  }

  // 脚本可能打印日志，取最后一个 JSON 对象
  const start = raw.indexOf("{");
  if (start < 0) {
    return NextResponse.json(
      { success: false, error: "脚本无 JSON 输出", raw: raw.slice(-500) },
      { status: 500 }
    );
  }

  try {
    const data = JSON.parse(raw.slice(start));
    return NextResponse.json(data);
  } catch (err: any) {
    return NextResponse.json(
      { success: false, error: `解析失败: ${err?.message}`, raw: raw.slice(-500) },
      { status: 500 }
    );
  }
}
