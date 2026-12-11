import { NextResponse } from 'next/server';
import fs from 'fs/promises';
import path from 'path';

const PORTFOLIO_FILE = path.resolve('/home/lijg/ts-stock-monitor/data/portfolio.json');

// GET: 读取持仓数据
// 返回 updatedAt（文件 mtime），前端据此判断「服务端是否被外部更新过」——
// 银河证券同步脚本会直接写这个文件，若不比较，前端的本地旧数据一旦保存就会覆盖它。
export async function GET() {
  try {
    const data = await fs.readFile(PORTFOLIO_FILE, 'utf-8');
    const positions = JSON.parse(data);
    let updatedAt = 0;
    try {
      const st = await fs.stat(PORTFOLIO_FILE);
      updatedAt = Math.round(st.mtimeMs);
    } catch {
      /* 拿不到 mtime 就当 0，前端会退化为「本地优先」 */
    }
    return NextResponse.json({ success: true, data: positions, updatedAt });
  } catch (error) {
    console.error('读取持仓文件失败:', error);
    return NextResponse.json(
      { success: false, error: '读取持仓文件失败' },
      { status: 500 }
    );
  }
}

// POST: 更新持仓数据
// 写前先备份一份 portfolio.json.bak —— 覆盖错了还能捞回来。
// 兼容两种 body：裸数组（旧调用）或 { data: [...] }。
export async function POST(request: Request) {
  try {
    const body = await request.json();
    const positions = Array.isArray(body) ? body : body?.data;
    if (!Array.isArray(positions)) {
      return NextResponse.json(
        { success: false, error: '需要数组或 { data: [...] }' },
        { status: 400 }
      );
    }

    // 备份：只在文件存在时备份，失败不阻断写入
    try {
      const old = await fs.readFile(PORTFOLIO_FILE, 'utf-8');
      await fs.writeFile(PORTFOLIO_FILE + '.bak', old, 'utf-8');
    } catch {
      /* 首次写入没有旧文件 */
    }

    await fs.writeFile(PORTFOLIO_FILE, JSON.stringify(positions, null, 2), 'utf-8');
    let updatedAt = 0;
    try {
      const st = await fs.stat(PORTFOLIO_FILE);
      updatedAt = Math.round(st.mtimeMs);
    } catch {}
    return NextResponse.json({ success: true, message: '持仓数据已更新', updatedAt, count: positions.length });
  } catch (error) {
    console.error('写入持仓文件失败:', error);
    return NextResponse.json(
      { success: false, error: '写入持仓文件失败' },
      { status: 500 }
    );
  }
}
