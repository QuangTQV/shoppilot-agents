"use client";
import { ReactNode, useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";

const LABELS: Record<string, string> = {
  id: "ID", action: "Hành động", actor_id: "Người thực hiện", actor_type: "Loại", attempts: "Số lần",
  buyer_ref: "Người mua", cost_price: "Giá vốn", created_at: "Tạo lúc", currency: "Tiền tệ", date: "Ngày",
  decision: "Kết quả", details: "Chi tiết", entity_id: "Đối tượng", event_type: "Loại sự kiện",
  external_shop_id: "Mã shop trên sàn", flagged_reason: "Lý do gắn cờ", kind: "Loại", last_error: "Lỗi gần nhất",
  last_message_at: "Tin nhắn cuối", last_reconciled_at: "Đối soát lần cuối", last_sync_cursor: "Con trỏ đồng bộ",
  min_price: "Giá sàn", name: "Tên", order_id: "Đơn", oversold: "Bán vượt", payload: "Nội dung",
  platform: "Sàn", platform_listing_id: "Mã listing", platform_order_id: "Mã đơn", platform_updated_at: "Cập nhật trên sàn",
  price: "Giá", processed_at: "Xử lý lúc", product_id: "Sản phẩm", quality_flags: "Cảnh báo chất lượng",
  quantity: "Tồn", received_at: "Nhận lúc", request_id: "Request", resource_id: "Tài nguyên", resource_type: "Loại tài nguyên",
  row_hash: "Hash", sku: "SKU", source: "Nguồn", status: "Trạng thái", status_raw: "Trạng thái gốc",
  stock_pushed: "Đã đẩy tồn", title: "Tiêu đề", token_expires_at: "Token hết hạn", token_status: "Token",
  topic: "Chủ đề", total_amount: "Tổng tiền", ts: "Thời điểm", units: "Số lượng", version: "Phiên bản",
  description: "Mô tả", payload_hash_prefix: "Hash payload", expires_at: "Hết hạn", assigned_to_me: "Giao cho tôi",
  result_summary: "Kết quả", delta: "Thay đổi", reason: "Lý do", balance_after: "Tồn sau", role: "Vai trò",
  permissions: "Quyền", text: "Nội dung", citations: "Trích dẫn", direction: "Chiều", body: "Nội dung",
  sent_at: "Gửi lúc", intent: "Ý định", gmv: "GMV", aov: "Giá trị TB/đơn", orders: "Đơn hàng",
};

export function label(k: string): string {
  return LABELS[k] ?? k.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
}

const MONEY = new Set(["total_amount", "cost_price", "min_price", "price", "gmv", "aov"]);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;
const TONE: Record<string, string> = {
  completed: "ok", delivered: "ok", processed: "ok", executed: "ok", ok: "ok", allow: "ok", active: "ok", valid: "ok",
  pending: "info", open: "info", received: "info", unpaid: "info", ready_to_ship: "info", shipped: "info", processing: "info", confirmed: "info",
  return_requested: "warn", expiring: "warn", rejected: "warn", expired: "warn", untrusted: "warn",
  cancelled: "bad", returned: "bad", refunded: "bad", failed: "bad", dead: "bad", deny: "bad", denied: "bad", error: "bad", invalid: "bad",
};
const BADGE_COLS = new Set(["status", "decision", "token_status", "platform", "kind", "actor_type", "role"]);

export const vnd = (v: unknown) =>
  new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 0 }).format(Number(v)) + " ₫";
export const when = (v: string) =>
  new Intl.DateTimeFormat("vi-VN", { dateStyle: "short", timeStyle: "short", timeZone: "Asia/Ho_Chi_Minh" }).format(new Date(v));

const VALUE_VI: Record<string, string> = {
  unpaid: "Chưa thanh toán", ready_to_ship: "Chờ giao", processing: "Đang xử lý", shipped: "Đang giao",
  delivered: "Đã giao", completed: "Hoàn tất", cancelled: "Đã hủy", return_requested: "Yêu cầu trả",
  returned: "Đã trả hàng", refunded: "Đã hoàn tiền", pending: "Chờ duyệt", executed: "Đã thực hiện",
  rejected: "Đã từ chối", expired: "Hết hạn", failed: "Lỗi", received: "Chờ xử lý", processed: "Đã xử lý",
  dead: "Dead letter", allow: "Cho phép", deny: "Từ chối", ok: "OK", error: "Lỗi", active: "Hoạt động",
  expiring: "Sắp hết hạn", invalid: "Không hợp lệ", valid: "Hợp lệ", mock_shopee: "Shopee (mock)",
  mock_tiktok: "TikTok (mock)", shopee: "Shopee", tiktok: "TikTok", user: "Người dùng", agent: "Agent", system: "Hệ thống",
  open: "Đang mở", closed: "Đã đóng", owner: "Chủ shop", operator: "Vận hành", cs_agent: "CSKH", viewer: "Chỉ xem", cs_reply: "Trả lời khách",
  price_change: "Đổi giá", stock_adjust: "Điều chỉnh tồn", listing_update: "Sửa listing",
};

export const vi = (v: string) => VALUE_VI[v] ?? v.replace(/_/g, " ");

export function Badge({ value }: { value: string }) {
  return <span className={`badge ${TONE[value.toLowerCase()] ?? ""}`} title={value}>{vi(value)}</span>;
}

export function cell(v: unknown, col = ""): ReactNode {
  if (v === null || v === undefined || v === "") return <span className="muted">—</span>;
  if (typeof v === "boolean") return v ? <span className="yes">✓</span> : <span className="muted">—</span>;
  if (Array.isArray(v) && v.every((x) => typeof x !== "object")) {
    return v.length ? <span className="tags">{v.map((x, i) => <span className="badge" key={i}>{String(x)}</span>)}</span> : <span className="muted">—</span>;
  }
  if (typeof v === "object") return <pre>{JSON.stringify(v, null, 1)}</pre>;
  const s = String(v);
  if (MONEY.has(col) && s !== "" && !isNaN(Number(s))) return <span className="num">{vnd(s)}</span>;
  if (UUID.test(s)) return <code className="id" title={s}>{s.slice(0, 8)}</code>;
  if (ISO.test(s)) return <span className="nowrap" title={s}>{when(s)}</span>;
  if (BADGE_COLS.has(col)) return <Badge value={s} />;
  if (typeof v === "number") return <span className="num">{new Intl.NumberFormat("vi-VN").format(v)}</span>;
  return s.length <= 24 && !s.includes(" ") ? <span className="nowrap">{s}</span> : s;
}

export function Table({
  rows,
  columns,
  actions,
}: {
  rows: Record<string, any>[];
  columns?: string[];
  actions?: (row: Record<string, any>) => ReactNode;
}) {
  if (!rows.length) return <p className="empty">Không có dữ liệu.</p>;
  const cols = columns ?? Object.keys(rows[0]);
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {cols.map((c) => <th key={c} className={MONEY.has(c) ? "num" : ""}>{label(c)}</th>)}
            {actions && <th />}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={r.id ?? i}>
              {cols.map((c) => <td key={c} className={MONEY.has(c) ? "num" : ""}>{cell(r[c], c)}</td>)}
              {actions && <td className="actions">{actions(r)}</td>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Stats({ items }: { items: { label: string; value: ReactNode; hint?: string }[] }) {
  return (
    <div className="stats">
      {items.map((it) => (
        <div className="stat" key={it.label}>
          <div className="stat-label">{it.label}</div>
          <div className="stat-value">{it.value}</div>
          {it.hint && <div className="stat-hint">{it.hint}</div>}
        </div>
      ))}
    </div>
  );
}

export function useLoad<T>(path: string | null) {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState("");
  const reload = useCallback(() => {
    if (!path) return;
    setErr("");
    api<T>(path).then(setData).catch((e) => setErr(e.message));
  }, [path]);
  useEffect(reload, [reload]);
  return { data, err, reload };
}
