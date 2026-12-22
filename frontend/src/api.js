export async function apiWithMeta(path, options = {}) {
  const res = await fetch(`/api${path}`, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body != null ? JSON.stringify(options.body) : undefined,
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    /* 非 JSON 响应 */
  }
  if (!res.ok) {
    const msg = data?.detail || data?.message || `HTTP ${res.status}`;
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return {
    data,
    headers: res.headers,
    cache: res.headers.get("X-Cache") || "",
  };
}

export async function api(path, options = {}) {
  const { data } = await apiWithMeta(path, options);
  return data;
}

export function toEpochSec(v) {
  if (v == null || v === "" || v === 0 || typeof v === "boolean") return null;
  if (typeof v === "number") {
    if (!Number.isFinite(v)) return null;
    return v > 1e12 ? v / 1000 : v;
  }
  const s = String(v).trim();
  if (!s) return null;
  const n = Number(s);
  if (Number.isFinite(n)) {
    if (n === 0) return null;
    return n > 1e12 ? n / 1000 : n;
  }
  const ms = new Date(s).getTime();
  return Number.isNaN(ms) ? null : ms / 1000;
}

export function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString("zh-CN", { hour12: false });
}

export function fmtEpoch(v) {
  const sec = toEpochSec(v);
  if (sec == null) return "-";
  return new Date(sec * 1000).toLocaleString("zh-CN", { hour12: false });
}

// 积分取值：兼容站点字段命名差异
export function getPoints(uc) {
  if (!uc) return null;
  return uc.points ?? uc.pointBalance ?? uc.balance ?? null;
}

export function countConfirmedUnlocks(detail) {
  if (!detail || typeof detail !== "object") return 0;
  if (typeof detail.confirmed_unlocks === "number") return detail.confirmed_unlocks;
  return Array.isArray(detail.unlocks) ? detail.unlocks.filter((u) => u?.ok).length : 0;
}

export const STATUS_LABEL = {
  success: "成功",
  failed: "失败",
  skipped: "跳过",
  partial: "部分成功",
  running: "运行中",
};

export const TRIGGER_LABEL = {
  schedule: "定时",
  startup: "补跑",
  retry: "自动重试",
  manual: "手动",
};
