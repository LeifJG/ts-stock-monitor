"use client";

// ============================================================
// BuyChecklist.tsx — 买入前自查（长线视角）
// ============================================================
// 解决的痛点是「想买的时候，所有数据都看起来支持买入」——
// 所以这里不是再展示一遍估值，而是让你逐项签字：
//
//   ① 估值/质量/股息/财务/周期/仓位 —— 六组硬数据自动跑，通过就绿
//   ② 情绪自检 —— 追涨检测自动算，但「跌 20% 会怎样」「说出几个对手」
//      必须你自己答。不答就不给结论（防绕过）
//   ③ 买入理由 —— 少于 15 字、或出现「听说/大家都说/涨得好」直接否决
//   ④ 失效条件 —— 买之前就写清楚什么情况下认错
//
// 结论只有三档：别买 / 降规模买 / 按计划买。不给「看起来还行」。

import { useState } from "react";
import {
  Alert, Button, Card, Col, Divider, Empty, Flex, Form, Input,
  InputNumber, Radio, Row, Select, Spin, Tag, Tooltip, Typography,
} from "antd";

const { Text, Title, Paragraph } = Typography;
const { TextArea } = Input;

type Status = "pass" | "warn" | "fail" | "unknown";

interface CheckItem {
  id: string;
  label: string;
  status: Status;
  value: string;
  detail: string;
  rule: string;
}

interface CheckResult {
  success: boolean;
  code: string;
  name: string;
  price: number;
  amount: number;
  shares: number | null;
  holdingYears: number;
  priceChange30d: number | null;
  checks: CheckItem[];
  verdict: {
    level: "pass" | "caution" | "reject";
    headline: string;
    summary: string;
    blockers: string[];
  };
  stopConditions: string[];
  counts: { pass: number; warn: number; fail: number; unknown: number };
  generatedAt: string;
}

const STATUS_META: Record<Status, { icon: string; color: string; label: string }> = {
  pass: { icon: "✅", color: "#16a34a", label: "通过" },
  warn: { icon: "⚠️", color: "#d97706", label: "留意" },
  fail: { icon: "❌", color: "#dc2626", label: "不通过" },
  unknown: { icon: "❓", color: "#8c8c8c", label: "数据缺失" },
};

const LEVEL_META = {
  pass: { bg: "#f0fdf4", border: "#86efac", color: "#15803d", icon: "✅" },
  caution: { bg: "#fffbeb", border: "#fcd34d", color: "#b45309", icon: "⚠️" },
  reject: { bg: "#fef2f2", border: "#fca5a5", color: "#b91c1c", icon: "🛑" },
};

export default function BuyChecklist() {
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<CheckResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [form] = Form.useForm();

  const submit = async () => {
    let values: any;
    try {
      values = await form.validateFields();
    } catch {
      return; // 校验失败，antd 已经标红
    }
    setLoading(true);
    setError(null);
    setResult(null);

    const params = new URLSearchParams({
      code: String(values.code).trim(),
      amount: String(values.amount ?? 0),
      years: String(values.years ?? 3),
      reason: values.reason ?? "",
      answers: JSON.stringify({
        drop20: values.drop20 ?? "unknown",
        competitors: values.competitors ?? null,
      }),
    });

    try {
      const res = await fetch(`/api/buy-checklist?${params.toString()}`);
      const json = await res.json();
      if (!json.success) {
        setError(json.error || "自查失败");
      } else {
        setResult(json);
      }
    } catch (e: any) {
      setError(e?.message || "请求失败");
    } finally {
      setLoading(false);
    }
  };

  return (
    <Card
      title={<span>🧾 买入前自查 <Text type="secondary" style={{ fontSize: 13, fontWeight: 400 }}>长线视角 · 情绪拦不住的时候，让清单来拦</Text></span>}
      styles={{ body: { paddingTop: 16 } }}
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="这不是分析工具，是拦截器"
        description="六组硬数据自动跑；但「跌 20% 会怎样」「说出几个竞争对手」「买入理由」必须你自己答——不答不给结论。真话不好听，但比买错了便宜。"
      />

      <Form form={form} layout="vertical" initialValues={{ years: 3, amount: 10000, drop20: "hold", competitors: 3 }}>
        <Row gutter={12}>
          <Col xs={24} sm={8}>
            <Form.Item name="code" label="股票代码" rules={[{ required: true, message: "填代码" }]}>
              <Input placeholder="600036 / 00700" />
            </Form.Item>
          </Col>
          <Col xs={24} sm={8}>
            <Form.Item name="amount" label="拟买入金额（元）">
              <InputNumber min={0} step={1000} style={{ width: "100%" }} />
            </Form.Item>
          </Col>
          <Col xs={24} sm={8}>
            <Form.Item name="years" label="计划持有（年）" tooltip="小于 1 年不是长线买入，本清单逻辑不适用">
              <Select
                options={[
                  { value: 1, label: "1 年" },
                  { value: 2, label: "2 年" },
                  { value: 3, label: "3 年" },
                  { value: 5, label: "5 年" },
                  { value: 10, label: "10 年+" },
                ]}
              />
            </Form.Item>
          </Col>
        </Row>

        <Form.Item
          name="reason"
          label="买入理由（必须写，且必须包含「如果错了会怎样」）"
          rules={[{ required: true, message: "写不出理由就是没想清楚" }]}
          extra="反面词举例：风险、跌、错、缺点。出现「听说」「大家都说」「涨得好」会被直接否决。"
        >
          <TextArea rows={3} placeholder="例：估值分位 20% 属历史低位，护城河窄但 ROIC 稳定在 15%+，股息率 6% 可作底仓收息；风险是铝价下行导致盈利腰斩，届时分红也会跟着砍。" />
        </Form.Item>

        <Row gutter={12}>
          <Col xs={24} sm={12}>
            <Form.Item name="drop20" label="如果明天跌 20%，你会？" rules={[{ required: true }]}>
              <Radio.Group optionType="button" buttonStyle="solid">
                <Radio.Button value="add">加仓</Radio.Button>
                <Radio.Button value="hold">拿住</Radio.Button>
                <Radio.Button value="panic">会慌/想卖</Radio.Button>
                <Radio.Button value="unknown">说不准</Radio.Button>
              </Radio.Group>
            </Form.Item>
          </Col>
          <Col xs={24} sm={12}>
            <Form.Item
              name="competitors"
              label="能说出几家同行竞争对手？"
              tooltip="说不出对手，说明这门生意的护城河判断来自研报而不是你自己"
            >
              <InputNumber min={0} max={10} style={{ width: 120 }} />
            </Form.Item>
          </Col>
        </Row>

        <Flex gap={8} align="center">
          <Button type="primary" onClick={submit} loading={loading}>
            {loading ? "正在跑数据（新股票首次要抓财报，可能 1-3 分钟）" : "开始自查"}
          </Button>
          {result && (
            <Button onClick={() => { setResult(null); setError(null); }}>清空重来</Button>
          )}
        </Flex>
      </Form>

      {error && (
        <Alert type="error" showIcon style={{ marginTop: 16 }} message={error} />
      )}

      {loading && (
        <Flex justify="center" style={{ padding: 32 }}>
          <Spin tip="正在抓取估值 / 护城河 / 财务 / 分红数据…" />
        </Flex>
      )}

      {result && <ResultBlock data={result} />}
    </Card>
  );
}

function ResultBlock({ data }: { data: CheckResult }) {
  const meta = LEVEL_META[data.verdict.level];

  return (
    <div style={{ marginTop: 20 }}>
      {/* 结论卡 */}
      <div
        style={{
          background: meta.bg,
          borderRadius: 10,
          padding: "14px 16px",
          boxShadow: `0px 0px 0px 1px ${meta.border}`,
        }}
      >
        <Flex justify="space-between" align="center" wrap="wrap" gap={8}>
          <div>
            <div style={{ fontSize: 17, fontWeight: 700, color: meta.color }}>
              {meta.icon} {data.verdict.headline}
            </div>
            <div style={{ fontSize: 13, color: "#595959", marginTop: 6, lineHeight: 1.7 }}>
              {data.verdict.summary}
            </div>
          </div>
          <div style={{ textAlign: "right", fontSize: 12, color: "#8c8c8c", lineHeight: 1.8 }}>
            <div>
              <strong>{data.name}</strong> {data.code}
            </div>
            <div>现价 {data.price}</div>
            {data.amount > 0 && (
              <div>
                {data.amount.toLocaleString()} 元 ≈ {data.shares} 股
              </div>
            )}
            <div>计划持有 {data.holdingYears} 年</div>
          </div>
        </Flex>

        {data.verdict.blockers.length > 0 && (
          <div style={{ marginTop: 12, paddingTop: 10, borderTop: `1px dashed ${meta.border}` }}>
            <Text strong style={{ fontSize: 13, color: meta.color }}>一票否决项：</Text>
            {data.verdict.blockers.map((b, i) => (
              <div key={i} style={{ fontSize: 13, color: "#595959", marginTop: 4, lineHeight: 1.6 }}>
                · {b}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 检查项 */}
      <Flex gap={8} style={{ margin: "14px 0 8px" }} wrap="wrap">
        <Tag color="success">通过 {data.counts.pass}</Tag>
        <Tag color="warning">留意 {data.counts.warn}</Tag>
        <Tag color="error">不通过 {data.counts.fail}</Tag>
        {data.counts.unknown > 0 && <Tag>缺失 {data.counts.unknown}</Tag>}
        <Text type="secondary" style={{ fontSize: 12, marginLeft: "auto" }}>
          {data.generatedAt?.replace("T", " ").slice(0, 19)}
        </Text>
      </Flex>

      <div style={{ borderRadius: 8, boxShadow: "0px 0px 0px 1px rgba(0,0,0,0.06)", overflow: "hidden" }}>
        {data.checks.map((c, i) => {
          const m = STATUS_META[c.status];
          return (
            <div
              key={`${c.id}-${i}`}
              style={{
                padding: "10px 14px",
                borderTop: i === 0 ? "none" : "1px solid rgba(0,0,0,0.05)",
                background: c.status === "fail" ? "#fef2f2" : c.status === "warn" ? "#fffdf5" : "#fff",
              }}
            >
              <Flex justify="space-between" align="baseline" wrap="wrap" gap={6}>
                <span style={{ fontSize: 14 }}>
                  <span style={{ marginRight: 6 }}>{m.icon}</span>
                  <strong>{c.label}</strong>
                </span>
                <span style={{ fontSize: 14, fontWeight: 600, color: m.color }}>{c.value}</span>
              </Flex>
              <div style={{ fontSize: 12.5, color: "#595959", marginTop: 4, lineHeight: 1.7 }}>
                {c.detail}
              </div>
              <div style={{ fontSize: 11.5, color: "#a6a6a6", marginTop: 2 }}>
                <Tooltip title="这条检查的判定依据，不同意可以告诉我去改">
                  <span style={{ borderBottom: "1px dashed #d9d9d9", cursor: "help" }}>规则：{c.rule}</span>
                </Tooltip>
              </div>
            </div>
          );
        })}
      </div>

      {/* 失效条件 */}
      {data.stopConditions.length > 0 && (
        <div
          style={{
            marginTop: 14,
            background: "#faf5ff",
            borderRadius: 8,
            padding: "12px 14px",
            boxShadow: "0px 0px 0px 1px #e9d5ff",
          }}
        >
          <Text strong style={{ color: "#7c3aed", fontSize: 13 }}>
            🔍 买入失效条件
          </Text>
          <div style={{ fontSize: 12, color: "#8c8c8c", margin: "4px 0 8px" }}>
            买之前就写清楚什么情况下认错——不是免责声明，是阈值
          </div>
          {data.stopConditions.map((s, i) => (
            <div key={i} style={{ fontSize: 13, color: "#595959", lineHeight: 1.9 }}>
              · {s}
            </div>
          ))}
        </div>
      )}

      {data.priceChange30d !== null && (
        <div style={{ marginTop: 10, fontSize: 12, color: "#8c8c8c" }}>
          参考：近 30 个交易日 {data.priceChange30d > 0 ? "+" : ""}
          {data.priceChange30d}%
        </div>
      )}
    </div>
  );
}
