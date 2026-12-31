import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Search } from "lucide-react";
import { apiFetch } from "../../api";
import { ConfirmDialog } from "../ConfirmDialog";
import { filterDefaults, searchParams } from "./filters";

export const stamp = (iso: string) => new Date(iso).toLocaleString("zh-CN", {
  year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});

export function change(path: string, method: "POST" | "PATCH" | "PUT" | "DELETE", body?: unknown) {
  return apiFetch("/api/memory/" + path, { method, body: JSON.stringify(body) });
}

// Invalidate data immediately on a new request. Never show a previous meeting while loading the next one.
export function useRead<T>(path: string | null) {
  const [version, setVersion] = useState(0);
  const [result, setResult] = useState<{ key: string; data?: T; error?: string }>();
  const key = version + ":" + path;
  const refresh = () => setVersion(v => v + 1);
  useEffect(() => {
    if (!path) { setResult(undefined); return; }
    const ctrl = new AbortController();
    apiFetch<T>("/api/" + path, { signal: ctrl.signal, cache: "no-store" })
      .then(data => { if (!ctrl.signal.aborted) setResult({ key, data }); })
      .catch(err => { if (!ctrl.signal.aborted) setResult({ key, error: err.message }); });
    return () => ctrl.abort();
  }, [path, key]);

  const current = result?.key === key ? result : undefined;
  const feedback = !path ? null : current?.error ? (
    <div role="alert" className="m-row m-error">
      <span>{current.error}</span><button className="m-btn" type="button" onClick={refresh}>重试</button>
    </div>
  ) : !current ? <p role="status" className="m-sub">正在读取…</p> : null;
  return { data: current?.data, refresh, feedback };
}

type Question = { title: string; description: string; run: () => void };

export function useAction() {
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [question, setQuestion] = useState<Question>();
  const clear = () => { setMessage(""); setError(""); };
  const run = async (fn: () => Promise<string | void>) => {
    if (saving) return;
    setSaving(true);
    clear();
    try {
      setMessage((await fn()) || "");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  const feedback = (
    <>
      {error && <p className="m-error" role="alert">{error}</p>}
      {(saving || message) && <p role="status" className="m-status">{saving ? "处理中…" : message}</p>}
      {question && (
        <ConfirmDialog
          open title={question.title} description={question.description} danger
          confirmLabel="删除" onCancel={() => setQuestion(undefined)}
          onConfirm={() => { setQuestion(undefined); question.run(); }}
        />
      )}
    </>
  );
  return { saving, feedback, run, clear, confirm: setQuestion };
}

export function SearchForm({ label, children, initial = "", submit }: {
  initial?: string;
  label: string;
  children?: ReactNode;
  submit: (filters: URLSearchParams) => void;
}) {
  const [error, setError] = useState("");
  const values = filterDefaults(initial);
  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError("");
    try {
      submit(searchParams(new FormData(event.currentTarget)));
    } catch (e) {
      setError((e as Error).message);
    }
  }
  return (
    <form className="m-stack" key={initial} onSubmit={search}
      onReset={() => { setError(""); submit(new URLSearchParams()); }}>
      <div className="m-row">
        <input aria-label={label} className="m-grow" name="q" type="search" placeholder={label} defaultValue={values.q} maxLength={120} />
        {children}
        <button className="m-btn primary"><Search size={14} />搜索</button>
        <button className="m-btn flat" type="reset">重置</button>
      </div>
      <details open={!!(values.start || values.end)}>
        <summary>按日期筛选</summary>
        <div className="m-row mt-2">
          <label>开始日期<input type="date" name="start" defaultValue={values.start} /></label>
          <label>结束日期<input type="date" name="end" defaultValue={values.end} /></label>
        </div>
      </details>
      {error && <p role="alert" className="m-error">{error}</p>}
    </form>
  );
}

export function Paging({ offset, total, step, onPage }: {
  offset: number; total: number; step: number; onPage: (n: number) => void;
}) {
  if (offset === 0 && total <= step) return null;
  return (
    <div className="m-row justify-center">
      <button className="m-btn" disabled={!offset} onClick={() => onPage(Math.max(0, offset - step))}>上一页</button>
      <span className="m-sub">第 {Math.floor(offset / step) + 1} 页 · 共 {total} 条</span>
      <button className="m-btn" disabled={offset + step >= total} onClick={() => onPage(offset + step)}>下一页</button>
    </div>
  );
}
