// Keep local calendar boundaries independent of UTC offsets and changes to daylight saving time.
export function localDate(iso?: string | null) {
  if (!iso) return "";
  const date = new Date(iso);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

export function filterDefaults(initial: string) {
  const query = new URLSearchParams(initial);
  const start = query.get("start");
  const end = query.get("end");
  return {
    q: query.get("q") ?? "",
    start: start ? localDate(start).slice(0, 10) : "",
    end: end ? localDate(new Date(Date.parse(end) - 1).toISOString()).slice(0, 10) : "",
  };
}

export function searchParams(form: FormData) {
  const params = new URLSearchParams();
  for (const [key, entry] of form.entries()) {
    if (typeof entry !== "string" || !entry.trim()) continue;
    if (key === "start" || key === "end") {
      const date = new Date(entry + "T00:00:00");
      if (key === "end") {
        date.setDate(date.getDate() + 1);
      }
      params.set(key, date.toISOString());
    } else {
      params.set(key, entry.trim());
    }
  }
  if (params.has("start") && params.has("end") && params.get("start")! >= params.get("end")!) {
    throw new Error("结束日期不能早于开始日期。");
  }
  return params;
}

export function offsetTime(ms: number) {
  const seconds = Math.floor(ms / 1000);
  const h = Math.floor(seconds / 3600);
  return [h, Math.floor(seconds / 60) % 60, seconds % 60]
    .map((x) => String(x).padStart(2, "0")).join(":");
}

export function noteFields(form: FormData) {
  const value = (key: string) => String(form.get(key) ?? "").trim();
  if (!value("content")) throw new Error("请填写记事内容。");
  const tags = [...new Set(value("tags").split(/[,，、\s]+/).filter(Boolean))];
  const expires = value("expires_at");
  return {
    content: value("content"),
    title: value("title") || undefined,
    category: value("category"),
    tags,
    expires_at: expires ? new Date(expires).toISOString() : null,
  };
}

export function formatBudget(form: FormData) {
  const unit = form.get("unit");
  const amount = String(form.get("value"));
  if ((unit !== "每晚" && unit !== "整次住宿") || !Number.isSafeInteger(Number(amount)) || Number(amount) < 1 || Number(amount) > 999999) {
    throw new Error("请选择预算范围并填写有效金额。");
  }
  return unit + amount + "元";
}
