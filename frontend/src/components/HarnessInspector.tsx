import { useState } from "react";
import { Activity, Cpu, Database, History, Layers, RotateCcw, Shield, Wrench, X } from "lucide-react";
import type {
  ApprovalAction,
  EvidenceState,
  GuardAlert,
  HealthData,
  InspectorSnapshot,
  ProjectionStats,
  TaintState,
} from "../types";

interface HarnessInspectorProps {
  snapshot: InspectorSnapshot | null;
  projection: ProjectionStats | null;
  taint: TaintState | null;
  evidence: EvidenceState | null;
  guards: GuardAlert[];
  actions: ApprovalAction[];
  health: HealthData | null;
  activeModel: string;
  onUndoAction: (actionId: string) => Promise<void>;
  onClose?: () => void;
}

export function HarnessInspector({
  snapshot,
  projection,
  taint,
  evidence,
  guards,
  actions,
  health,
  activeModel,
  onUndoAction,
  onClose,
}: HarnessInspectorProps) {
  const totals = snapshot?.totals ?? {
    prompt_tokens: 0,
    completion_tokens: 0,
    cached_tokens: 0,
    cost_usd: 0,
    calls: 0,
  };

  const [undoBusyId, setUndoBusyId] = useState<string | null>(null);
  const [undoError, setUndoError] = useState("");
  const utilPct = projection ? Math.min(100, Math.round(projection.utilization_ratio * 100)) : 0;

  return (
    <aside
      aria-label="运行时透视面板"
      className="flex h-full w-80 shrink-0 flex-col border-l border-[var(--border-hairline)] bg-[var(--bg-surface)]"
    >
      <div className="flex h-14 shrink-0 items-center justify-between border-b border-[var(--border-hairline)] px-4">
        <div className="min-w-0">
          <h2 className="flex items-center gap-1.5 text-[14px] font-semibold text-[var(--text-primary)]">
            <Activity className="h-4 w-4 text-[var(--accent)]" aria-hidden="true" />
            运行透视
          </h2>
          <div className="truncate font-mono text-[11px] text-[var(--text-muted)]">{activeModel}</div>
        </div>
        {onClose && (
          <button
            type="button"
            onClick={onClose}
            aria-label="收起透视面板"
            className="pa-icon-btn rounded-lg text-[var(--text-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)]"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        )}
      </div>

      <div className="pa-scroll flex-1 space-y-4 p-4 text-[13px]">
        {/* Prefix Cache & 5-Segment Projection */}
        <section className="space-y-2 border-b border-[var(--border-hairline)] pb-3.5">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-[var(--text-secondary)]">
            <Layers className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
            前缀缓存与上下文投影
          </h3>
          <dl className="grid grid-cols-2 gap-y-1.5 text-xs tabular-nums">
            <dt className="text-[var(--text-muted)]">静态前缀哈希</dt>
            <dd className="text-right font-mono text-[var(--text-primary)]">
              {projection?.static_prefix_hash || snapshot?.recent_prefix_hashes[0] || "-"}
            </dd>
            <dt className="text-[var(--text-muted)]">本轮稳定态</dt>
            <dd
              className="text-right font-medium"
              style={{
                color:
                  projection?.prefix_cache_status === "hit"
                    ? "var(--status-ok)"
                    : projection?.prefix_cache_status === "miss"
                    ? "var(--status-warn)"
                    : "var(--text-secondary)",
              }}
            >
              {projection?.prefix_cache_status === "hit"
                ? "稳定命中"
                : projection?.prefix_cache_status === "miss"
                ? "前缀变更"
                : projection?.prefix_cache_status === "first"
                ? "首轮建立"
                : `${snapshot?.prefix_stability_pct ?? 0}%`}
            </dd>
            <dt className="text-[var(--text-muted)]">上下文压缩状态</dt>
            <dd className="text-right text-[var(--text-primary)]">
              {projection?.compaction_mode || (projection?.needs_compaction ? "触发安全压缩" : "完整保留")}
              {projection?.cache_temperature ? ` · ${projection.cache_temperature}` : ""}
            </dd>
          </dl>

          <div className="space-y-1">
            <div className="flex justify-between text-[11px] tabular-nums text-[var(--text-muted)]">
              <span>上下文窗口占用</span>
              <span>
                {projection
                  ? `${projection.estimated_prompt_tokens.toLocaleString()} / ${projection.context_window_tokens.toLocaleString()} (${utilPct}%)`
                  : "等待首轮投影"}
              </span>
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
              <div
                className="h-full rounded-full transition-[width] duration-200"
                style={{
                  width: `${utilPct}%`,
                  backgroundColor: utilPct > 75 ? "var(--status-warn)" : "var(--accent)",
                }}
              />
            </div>
          </div>
        </section>

        {/* Taint & 0.6B Evidence Judge */}
        <section className="space-y-2 border-b border-[var(--border-hairline)] pb-3.5">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-[var(--text-secondary)]">
            <Shield className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
            安全污点与 0.6B 证据门控
          </h3>
          <dl className="grid grid-cols-2 gap-y-1.5 text-xs">
            <dt className="text-[var(--text-muted)]">轮内污点状态</dt>
            <dd
              className="text-right font-medium"
              style={{ color: taint?.tainted ? "var(--status-warn)" : "var(--status-ok)" }}
            >
              {taint?.tainted ? "已接触不可信外源" : "纯净受控"}
            </dd>
            <dt className="text-[var(--text-muted)]">Evidence Judge</dt>
            <dd
              className="text-right font-medium"
              style={{
                color:
                  evidence?.status === "supported"
                    ? "var(--status-ok)"
                    : evidence?.status === "unverified"
                    ? "var(--status-danger)"
                    : "var(--text-secondary)",
              }}
            >
              {evidence?.status === "supported"
                ? `证据充分 (${evidence.latency_ms?.toFixed(0) ?? 0}ms)`
                : evidence?.status === "unverified"
                ? "待核验警告"
                : evidence?.status === "fallback"
                ? "小模型降级放行"
                : "本轮未触发"}
            </dd>
          </dl>
          {taint && taint.provenances_seen.length > 0 && (
            <div className="text-[11px] text-[var(--text-muted)]">
              数据溯源：{taint.provenances_seen.join(", ")}
            </div>
          )}
          {guards.length > 0 && (
            <ul className="space-y-1 pt-1">
              {guards.slice(0, 4).map((g) => (
                <li
                  key={g.id}
                  className="rounded-lg border border-[var(--border-hairline)] px-2.5 py-1.5 text-[11px]"
                  style={{ backgroundColor: "var(--status-warn-bg)", color: "var(--status-warn)" }}
                >
                  {g.message}
                </li>
              ))}
            </ul>
          )}
        </section>

        {/* Token & Cost Ledger */}
        <section className="space-y-2 border-b border-[var(--border-hairline)] pb-3.5">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-[var(--text-secondary)]">
            <Cpu className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
            会话用量与成本账本
          </h3>
          <dl className="grid grid-cols-2 gap-y-1.5 text-xs tabular-nums">
            <dt className="text-[var(--text-muted)]">Prompt / Completion</dt>
            <dd className="text-right text-[var(--text-primary)]">
              {totals.prompt_tokens.toLocaleString()} / {totals.completion_tokens.toLocaleString()}
            </dd>
            <dt className="text-[var(--text-muted)]">服务端缓存 Token</dt>
            <dd className="text-right font-medium" style={{ color: "var(--status-ok)" }}>
              {totals.cached_tokens.toLocaleString()}
            </dd>
            <dt className="text-[var(--text-muted)]">估算费用（影子账）</dt>
            <dd className="text-right text-[var(--text-primary)]">${totals.cost_usd.toFixed(5)}</dd>
            <dt className="text-[var(--text-muted)]">累计模型调用</dt>
            <dd className="text-right text-[var(--text-primary)]">{totals.calls} 次</dd>
          </dl>

          {snapshot && snapshot.usage_entries.length > 0 && (
            <div className="pa-scroll mt-2 max-h-36 overflow-auto rounded-lg border border-[var(--border-hairline)]">
              <table className="w-full border-collapse text-[11px] tabular-nums">
                <thead>
                  <tr className="bg-[var(--bg-canvas)] text-[var(--text-muted)]">
                    <th scope="col" className="px-2 py-1 text-left font-medium">层级</th>
                    <th scope="col" className="px-2 py-1 text-right font-medium">Tokens</th>
                    <th scope="col" className="px-2 py-1 text-right font-medium">耗时</th>
                  </tr>
                </thead>
                <tbody>
                  {snapshot.usage_entries.slice(0, 8).map((u) => (
                    <tr key={u.id} className="border-t border-[var(--border-hairline)]">
                      <td className="px-2 py-1 font-mono text-[var(--text-primary)]">{u.tier}</td>
                      <td className="px-2 py-1 text-right text-[var(--text-secondary)]">
                        {u.prompt_tokens}+{u.completion_tokens}
                      </td>
                      <td className="px-2 py-1 text-right text-[var(--text-muted)]">
                        {u.latency_ms.toFixed(0)}ms
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Action history & one-click undo (W1/W2) */}
        <section className="space-y-2 border-b border-[var(--border-hairline)] pb-3.5">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-[var(--text-secondary)]">
            <History className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
            写操作历史与撤销 ({actions.length})
          </h3>
          {actions.length === 0 ? (
            <div className="text-xs text-[var(--text-muted)]">本会话暂无 W1/W2 写操作记录</div>
          ) : (
            <ul className="space-y-1.5 text-xs">
              {actions.slice(0, 8).map((act) => (
                <li
                  key={act.action_id}
                  className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-2.5 py-2"
                >
                  <div className="min-w-0">
                    <div className="truncate font-mono text-[var(--text-primary)]">
                      {act.tool_name} ({act.risk_level})
                    </div>
                    <div className="text-[11px] text-[var(--text-muted)]">
                      {act.status}
                      {act.toxic_flow ? " · 毒流预警" : ""}
                    </div>
                  </div>
                  {act.can_undo && (
                    <button
                      type="button"
                      disabled={undoBusyId === act.action_id}
                      onClick={async () => {
                        setUndoBusyId(act.action_id);
                        setUndoError("");
                        try {
                          await onUndoAction(act.action_id);
                        } catch (err) {
                          setUndoError((err as Error).message || "撤销失败");
                        } finally {
                          setUndoBusyId(null);
                        }
                      }}
                      className="inline-flex shrink-0 items-center gap-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium hover:bg-[var(--bg-subtle)] disabled:opacity-50"
                    >
                      <RotateCcw className="h-3 w-3" aria-hidden="true" />
                      {undoBusyId === act.action_id ? "撤销中" : "撤销"}
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
          {undoError && (
            <p role="alert" className="text-[11px]" style={{ color: "var(--status-danger)" }}>
              {undoError}
            </p>
          )}
        </section>

        {/* Registered Read-only Connectors */}
        <section className="space-y-2">
          <h3 className="flex items-center gap-1.5 text-xs font-semibold text-[var(--text-secondary)]">
            <Wrench className="h-3.5 w-3.5 text-[var(--accent)]" aria-hidden="true" />
            已挂载工具 ({snapshot?.tools.length ?? health?.tools.length ?? 0})
          </h3>
          <ul className="space-y-1 text-xs">
            {(snapshot?.tools ?? health?.tools ?? []).map((t) => (
              <li
                key={t.name}
                className="flex items-center justify-between gap-2 rounded-md bg-[var(--bg-canvas)] px-2.5 py-1.5"
              >
                <span className="min-w-0 truncate font-mono text-[11.5px] text-[var(--text-primary)]" title={t.name}>
                  {t.name}
                </span>
                <span className="shrink-0 whitespace-nowrap rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
                  {t.risk_level} · {t.exposure === "on_demand" ? "按需" : t.provenance}
                </span>
              </li>
            ))}
          </ul>

          {health?.model_probes && (
            <div className="space-y-1 pt-2 text-[11px] text-[var(--text-muted)]">
              <div className="flex items-center gap-1 font-medium text-[var(--text-secondary)]">
                <Database className="h-3 w-3" aria-hidden="true" /> 模型网关实测
              </div>
              <div className="flex justify-between tabular-nums">
                <span>主力模型</span>
                <span
                  style={{
                    color: health.model_probes.main?.ok ? "var(--status-ok)" : "var(--status-danger)",
                  }}
                >
                  {health.model_probes.main?.ok
                    ? `在线 (${health.model_probes.main.latency_ms}ms)`
                    : "离线"}
                </span>
              </div>
              <div className="flex justify-between tabular-nums">
                <span>0.6B 决策模型</span>
                <span
                  style={{
                    color: health.model_probes.decision?.ok ? "var(--status-ok)" : "var(--status-warn)",
                  }}
                >
                  {health.model_probes.decision?.ok
                    ? `在线 (${health.model_probes.decision.latency_ms}ms)`
                    : "已降级"}
                </span>
              </div>
            </div>
          )}
        </section>
      </div>
    </aside>
  );
}
