import {
  Building2,
  Calendar,
  ChevronRight,
  CloudSun,
  DollarSign,
  Globe,
  Mail,
  Newspaper,
  ShieldAlert,
  Terminal,
  TrendingUp,
} from "lucide-react";

interface ToolCardProps {
  toolName: string;
  riskLevel?: string;
  status: "running" | "done" | "error" | "rejected";
  latencyMs?: number;
  tainted?: boolean;
  details?: Record<string, unknown> | null;
  contentPreview?: string;
}

function safeHref(url: unknown): string | undefined {
  const s = String(url ?? "").trim();
  return /^https?:\/\//i.test(s) ? s : undefined;
}

function cleanPreview(text: string): string {
  return text.replace(/<\/?untrusted_data[^>]*>/gi, "").trim();
}

export function ToolCard({
  toolName,
  riskLevel = "R0",
  status,
  latencyMs,
  tainted,
  details,
  contentPreview,
}: ToolCardProps) {
  const cardType = typeof details?.card_type === "string" ? details.card_type : "";
  const cached = Boolean(details?.cached);
  const blocked = Boolean(details?.blocked);

  const Icon = blocked
    ? ShieldAlert
    : cardType === "weather"
    ? CloudSun
    : cardType === "stock"
    ? TrendingUp
    : cardType === "fx"
    ? DollarSign
    : cardType === "news"
    ? Newspaper
    : cardType.startsWith("email")
    ? Mail
    : cardType.startsWith("calendar")
    ? Calendar
    : cardType === "hotel_search"
    ? Building2
    : cardType === "web_search" || cardType === "web_page"
    ? Globe
    : Terminal;

  const isErr = status === "error" || blocked;
  const statusStyle =
    status === "rejected"
      ? { color: "var(--text-muted)" }
      : status === "running"
      ? { color: "var(--accent)" }
      : isErr
      ? { color: "var(--status-danger)" }
      : { color: "var(--status-ok)" };

  return (
    <details
      className="tool-disclosure rounded-xl border px-3.5 py-2.5 text-[13px] transition-colors"
      style={{
        borderColor: isErr ? "var(--status-danger)" : "var(--border-hairline)",
        backgroundColor: isErr ? "var(--status-danger-bg)" : "var(--bg-surface)",
      }}
    >
      <summary className="select-none font-medium text-[var(--text-primary)]">
        <ChevronRight className="chevron-icon h-4 w-4 shrink-0 text-[var(--text-muted)]" aria-hidden="true" />
        <Icon
          className="h-4 w-4 shrink-0"
          style={{ color: isErr ? "var(--status-danger)" : "var(--accent)" }}
          aria-hidden="true"
        />
        <span className="font-mono text-[12.5px]">{toolName}</span>
        <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-muted)]">
          {riskLevel}
        </span>
        {cached && (
          <span
            className="rounded px-1.5 py-0.5 text-[10px] font-medium"
            style={{ backgroundColor: "var(--status-ok-bg)", color: "var(--status-ok)" }}
          >
            缓存命中
          </span>
        )}
        {tainted && (
          <span
            className="rounded px-1.5 py-0.5 text-[10px] font-medium"
            style={{ backgroundColor: "var(--status-warn-bg)", color: "var(--status-warn)" }}
          >
            外源隔离
          </span>
        )}
        {blocked && (
          <span className="text-xs font-medium" style={{ color: "var(--status-danger)" }}>
            策略拦截
          </span>
        )}
        {status === "error" && !blocked && (
          <span className="text-xs font-medium" style={{ color: "var(--status-danger)" }}>
            调用失败
          </span>
        )}
        <span className="ml-auto tabular-nums text-xs" style={statusStyle}>
          {status === "rejected"
            ? "已拒绝"
            : status === "running"
            ? "执行中…"
            : isErr
            ? blocked
              ? "已拦截"
              : "失败"
            : latencyMs !== undefined
            ? `${latencyMs.toFixed(0)} ms`
            : "完成"}
        </span>
      </summary>

      <div className="mt-2.5 border-t border-[var(--border-hairline)] pt-2.5 text-[var(--text-secondary)]">
        {cardType === "weather" && renderWeatherDetails(details!)}
        {cardType === "stock" && renderStockDetails(details!)}
        {cardType === "fx" && renderFxDetails(details!)}
        {(cardType === "web_search" || cardType === "news") && renderWebSearchDetails(details!)}
        {cardType === "hotel_search" && renderHotelDetails(details!)}
        {cardType === "email_read" && renderEmailReadDetails(details!)}
        {!["weather", "stock", "fx", "web_search", "news", "hotel_search", "email_read"].includes(cardType) && (
          <pre className="pa-scroll max-h-56 whitespace-pre-wrap rounded-lg bg-[var(--bg-canvas)] p-2.5 font-mono text-xs text-[var(--text-primary)]">
            {contentPreview ? cleanPreview(contentPreview) : JSON.stringify(details ?? {}, null, 2)}
          </pre>
        )}
      </div>
    </details>
  );
}

function renderWeatherDetails(d: Record<string, unknown>) {
  const cur = (d.current as Record<string, unknown>) || {};
  const forecast = (d.forecast as Array<Record<string, unknown>>) || [];
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-semibold text-[var(--text-primary)]">{String(d.city ?? "")}</span>
        <span className="tabular-nums text-xs text-[var(--text-muted)]">
          {String(d.source ?? "Open-Meteo")} · {String(d.observed_at ?? "")}
        </span>
      </div>
      <div className="tabular-nums text-[var(--text-primary)]">
        当前 {String(cur.condition ?? "")}，{String(cur.temp_c ?? "-")}°C（体感{" "}
        {String(cur.feels_like_c ?? "-")}°C），湿度 {String(cur.humidity_pct ?? "-")}%，风速{" "}
        {String(cur.wind_kmh ?? "-")} km/h
      </div>
      {forecast.length > 0 && (
        <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-3">
          {forecast.map((row, i) => (
            <div
              key={i}
              className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-2 tabular-nums text-xs"
            >
              <div className="font-medium text-[var(--text-primary)]">{String(row.date ?? "")}</div>
              <div>
                {String(row.condition ?? "")} · {String(row.temp_min_c ?? "-")}°C ~ {String(row.temp_max_c ?? "-")}°C
              </div>
              <div className="text-[var(--text-muted)]">降水概率 {String(row.precip_prob_pct ?? 0)}%</div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function renderStockDetails(d: Record<string, unknown>) {
  const chg = Number(d.change ?? 0);
  const up = chg >= 0;
  return (
    <div className="space-y-1.5 tabular-nums">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-semibold text-[var(--text-primary)]">
          {String(d.name ?? "")} ({String(d.symbol ?? "")})
        </span>
        <span className="text-xs font-medium text-[var(--text-secondary)]">
          {String(d.market_status ?? "")}
        </span>
      </div>
      <div className="flex items-baseline gap-3">
        <span className="text-base font-semibold text-[var(--text-primary)]">
          {String(d.price ?? "-")} {String(d.currency ?? "")}
        </span>
        <span className="font-medium" style={{ color: up ? "var(--status-ok)" : "var(--status-danger)" }}>
          {up ? "+" : ""}
          {String(d.change ?? 0)} ({up ? "+" : ""}
          {String(d.change_pct ?? 0)}%)
        </span>
        <span className="text-xs text-[var(--text-muted)]">昨收 {String(d.prev_close ?? "-")}</span>
      </div>
      <div className="text-xs text-[var(--text-muted)]">
        数据时间：{String(d.quote_time ?? "")} · 来源：{String(d.source ?? "")}
      </div>
    </div>
  );
}

function renderFxDetails(d: Record<string, unknown>) {
  return (
    <div className="space-y-1 tabular-nums">
      <div className="font-semibold text-[var(--text-primary)]">
        {String(d.amount ?? 1)} {String(d.from_currency ?? "")} = {Number(d.converted ?? 0).toFixed(2)}{" "}
        {String(d.to_currency ?? "")}
      </div>
      <div className="text-xs text-[var(--text-muted)]">
        参考汇率 1 {String(d.from_currency ?? "")} = {Number(d.rate ?? 0).toFixed(4)} {String(d.to_currency ?? "")} ·{" "}
        {String(d.updated_at ?? "")}
      </div>
    </div>
  );
}

function renderWebSearchDetails(d: Record<string, unknown>) {
  const items = (d.results as Array<{ title: string; url: string; snippet: string }>) || [];
  return (
    <div className="space-y-2">
      <div className="text-xs text-[var(--text-muted)]">
        检索源：{String(d.provider ?? "")} · 关键词：{String(d.query ?? "")}
      </div>
      <ul className="space-y-1.5">
        {items.map((it, idx) => {
          const href = safeHref(it.url);
          return (
            <li key={idx} className="border-l-2 border-[var(--border-strong)] pl-2.5">
              {href ? (
                <a
                  href={href}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="font-medium text-[var(--accent)] hover:underline"
                >
                  {it.title || href}
                </a>
              ) : (
                <span className="font-medium text-[var(--text-primary)]">{it.title || it.url}</span>
              )}
              {it.snippet && <p className="mt-0.5 text-xs text-[var(--text-secondary)]">{it.snippet}</p>}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function renderHotelDetails(d: Record<string, unknown>) {
  const hotels = (d.hotels as Array<Record<string, unknown>>) || [];
  return (
    <div className="space-y-2">
      <div className="text-xs text-[var(--text-muted)]">
        只读比价（{String(d.city ?? "")} {String(d.area ?? "")} · 数据源：{String(d.provider ?? "")} · 已过 Q-LLM 抽取）
      </div>
      {hotels.length > 0 ? (
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-xs">
            <thead>
              <tr className="bg-[var(--bg-canvas)] text-[var(--text-muted)]">
                <th scope="col" className="border border-[var(--border-hairline)] px-2 py-1.5 text-left">酒店</th>
                <th scope="col" className="border border-[var(--border-hairline)] px-2 py-1.5 text-left">参考价</th>
                <th scope="col" className="border border-[var(--border-hairline)] px-2 py-1.5 text-left">评分</th>
                <th scope="col" className="border border-[var(--border-hairline)] px-2 py-1.5 text-left">位置与亮点</th>
              </tr>
            </thead>
            <tbody>
              {hotels.map((h, i) => (
                <tr key={i}>
                  <td className="border border-[var(--border-hairline)] px-2 py-1.5 font-medium text-[var(--text-primary)]">
                    {safeHref(h.url) ? (
                      <a href={safeHref(h.url)} target="_blank" rel="noreferrer noopener" className="text-[var(--accent)] hover:underline">
                        {String(h.name ?? "")}
                      </a>
                    ) : (
                      String(h.name ?? "")
                    )}
                  </td>
                  <td className="border border-[var(--border-hairline)] px-2 py-1.5 tabular-nums">
                    {String(h.price_cny_est ?? "-")}
                  </td>
                  <td className="border border-[var(--border-hairline)] px-2 py-1.5 tabular-nums">
                    {String(h.rating ?? "-")}
                  </td>
                  <td className="border border-[var(--border-hairline)] px-2 py-1.5 text-[var(--text-secondary)]">
                    {String(h.location ?? "")} {String(h.highlights ?? "")}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="text-xs text-[var(--text-muted)]">详见正文汇总。</div>
      )}
    </div>
  );
}

function renderEmailReadDetails(d: Record<string, unknown>) {
  const removed = Number(d.removed_hidden_nodes ?? 0);
  const quarantined = Boolean(d.q_llm_quarantined);
  return (
    <div className="space-y-1.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold text-[var(--text-primary)]">{String(d.subject ?? "")}</span>
        <span
          className="font-medium"
          style={{ color: quarantined ? "var(--status-warn)" : "var(--status-ok)" }}
        >
          {quarantined ? "陌生发件人 · 已启用 Q-LLM 零工具抽取" : "白名单发件人"}
        </span>
      </div>
      <div className="text-[var(--text-muted)]">
        发件人：{String(d.sender ?? "")} · 已剥离隐藏 HTML 节点：{removed} 个
      </div>
      <div className="rounded-lg bg-[var(--bg-canvas)] p-2.5 whitespace-pre-wrap text-[var(--text-secondary)]">
        {String(d.body_preview ?? "")}
      </div>
    </div>
  );
}
