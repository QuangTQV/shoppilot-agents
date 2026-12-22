"use client";
import { FormEvent, JSX, useState } from "react";
import { useParams } from "next/navigation";
import { api } from "@/lib/api";
import { Stats, Table, cell, useLoad, vi, vnd } from "@/lib/ui";

type Items = { items: Record<string, any>[]; next_cursor?: string | null };

export default function Section() {
  const { shop, section } = useParams<{ shop: string; section: string }>();
  const base = `/shops/${shop}`;
  const View = VIEWS[section] ?? NotFound;
  return <View base={base} />;
}

type P = { base: string };

function Err({ msg }: { msg: string }) {
  return msg ? <p className="err">{msg}</p> : null;
}

function Orders({ base }: P) {
  const [cursor, setCursor] = useState<string | null>(null);
  const { data, err } = useLoad<Items>(`${base}/orders${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
  return (
    <>
      <h1>Đơn hàng</h1>
      <Err msg={err} />
      <Table
        rows={data?.items ?? []}
        columns={["platform_order_id", "platform", "status", "buyer_ref", "total_amount", "platform_updated_at", "flagged_reason", "id"]}
      />
      <div className="row" style={{ marginTop: 12 }}>
        {cursor && <button onClick={() => setCursor(null)}>Trang đầu</button>}
        {data?.next_cursor && <button onClick={() => setCursor(data.next_cursor!)}>Trang sau</button>}
      </div>
    </>
  );
}

function Inventory({ base }: P) {
  const { data, err, reload } = useLoad<Items>(`${base}/inventory`);
  const [ledger, setLedger] = useState<Items | null>(null);
  const [form, setForm] = useState({ sku: "", delta: "", note: "" });
  const [msg, setMsg] = useState("");
  async function adjust(e: FormEvent) {
    e.preventDefault();
    try {
      const r = await api(`${base}/inventory/adjust`, {
        method: "POST",
        json: { sku: form.sku, delta: Number(form.delta), note: form.note },
      });
      setMsg(`Đã tạo bản nháp chờ xác nhận: ${JSON.stringify(r)}`);
      reload();
    } catch (ex: any) {
      setMsg(ex.message);
    }
  }
  return (
    <>
      <h1>Tồn kho</h1>
      <form onSubmit={adjust} className="row card">
        <b>Điều chỉnh (tạo bản nháp)</b>
        <input placeholder="SKU" value={form.sku} onChange={(e) => setForm({ ...form, sku: e.target.value })} />
        <input placeholder="+/- số lượng" value={form.delta} onChange={(e) => setForm({ ...form, delta: e.target.value })} />
        <input placeholder="ghi chú" value={form.note} onChange={(e) => setForm({ ...form, note: e.target.value })} />
        <button type="submit">Tạo bản nháp</button>
        <span className="muted">{msg}</span>
      </form>
      <Err msg={err} />
      <Table
        rows={data?.items ?? []}
        actions={(r) => (
          <button onClick={() => api<Items>(`${base}/inventory/${r.product_id ?? r.id}/ledger`).then(setLedger)}>Sổ cái</button>
        )}
      />
      {ledger && (
        <div className="card" style={{ marginTop: 16 }}>
          <h1>Sổ cái tồn kho</h1>
          <Table rows={ledger.items} />
        </div>
      )}
    </>
  );
}

function Listings({ base }: P) {
  const { data, err } = useLoad<Items>(`${base}/listings`);
  const [msg, setMsg] = useState("");
  async function optimise(sku: string, platform: string) {
    try {
      const r = await api(`${base}/listings/optimise`, { method: "POST", json: { sku, platform } });
      setMsg(JSON.stringify(r, null, 1));
    } catch (ex: any) {
      setMsg(ex.message);
    }
  }
  return (
    <>
      <h1>Listing</h1>
      <Err msg={err} />
      {msg && <pre className="card">{msg}</pre>}
      <Table rows={data?.items ?? []} actions={(r) => <button onClick={() => optimise(r.sku, r.platform)}>Tối ưu</button>} />
    </>
  );
}

function Inbox({ base }: P) {
  const { data, err } = useLoad<Items>(`${base}/conversations`);
  const [open, setOpen] = useState<string | null>(null);
  return (
    <>
      <h1>Hộp thư CSKH</h1>
      <Err msg={err} />
      <Table rows={data?.items ?? []} actions={(r) => <button onClick={() => setOpen(r.id)}>Mở</button>} />
      {open && <Conversation base={base} id={open} />}
    </>
  );
}

function Conversation({ base, id }: P & { id: string }) {
  const { data, err, reload } = useLoad<any>(`${base}/conversations/${id}`);
  const [msg, setMsg] = useState("");
  async function draft() {
    try {
      const r = await api(`${base}/conversations/${id}/draft`, { method: "POST" });
      setMsg(JSON.stringify(r));
      reload();
    } catch (ex: any) {
      setMsg(ex.message);
    }
  }
  return (
    <div className="card" style={{ marginTop: 16 }}>
      <Err msg={err} />
      {data && (
        <>
          <div className="row">
            <b>{data.platform}</b> <span className="muted">{data.buyer_ref}</span>
            <button onClick={draft}>Soạn trả lời (AI)</button> <span className="muted">{msg}</span>
          </div>
          {data.messages.map((m: any, i: number) => (
            <p key={i} className="chat">
              {m.direction === "inbound" ? <span className="badge untrusted">khách · dữ liệu không tin cậy</span> : <span className="badge">{m.sent_by}</span>}{" "}
              {m.text}
            </p>
          ))}
          <h1 style={{ marginTop: 16 }}>Bản nháp</h1>
          <Table rows={data.drafts} columns={["status", "text", "citations", "payload_hash_prefix", "expires_at"]} />
        </>
      )}
    </div>
  );
}

function Drafts({ base }: P) {
  const [status, setStatus] = useState("pending");
  const { data, err, reload } = useLoad<Items>(`${base}/actions?status=${status}`);
  const [codes, setCodes] = useState<Record<string, string>>({});
  const [msg, setMsg] = useState("");
  async function run(fn: () => Promise<any>) {
    setMsg("");
    try {
      const r = await fn();
      setMsg(JSON.stringify(r));
      reload();
    } catch (ex: any) {
      setMsg(ex.message);
    }
  }
  return (
    <>
      <h1>Bản nháp chờ duyệt</h1>
      <div className="row">
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          {["pending", "executed", "rejected", "expired", "failed"].map((s) => <option key={s} value={s}>{vi(s)}</option>)}
        </select>
        <span className="muted">
          Mã xác nhận chỉ hiển thị cho người được giao duyệt. Hệ thống chỉ thực thi đúng payload đã lưu (kiểm tra hash).
        </span>
      </div>
      <Err msg={err || msg} />
      <Table
        rows={data?.items ?? []}
        columns={["kind", "description", "status", "payload_hash_prefix", "expires_at", "assigned_to_me", "result_summary"]}
        actions={(r) =>
          r.status === "pending" && (
            <div className="row">
              <button onClick={() => run(async () => {
                const c = await api<{ confirmation_code: string }>(`${base}/actions/${r.id}/issue-code`, { method: "POST" });
                setCodes({ ...codes, [r.id]: c.confirmation_code });
                return { code_issued: true };
              })}>Lấy mã</button>
              <input
                placeholder="mã 8 ký tự"
                size={10}
                value={codes[r.id] ?? ""}
                onChange={(e) => setCodes({ ...codes, [r.id]: e.target.value.toUpperCase() })}
              />
              <button className="primary" onClick={() => run(() => api(`${base}/actions/${r.id}/confirm`, { method: "POST", json: { code: codes[r.id] } }))}>
                Xác nhận
              </button>
              <button onClick={() => run(() => api(`${base}/actions/${r.id}/reject`, { method: "POST" }))}>Từ chối</button>
            </div>
          )
        }
      />
    </>
  );
}

function Chat({ base }: P) {
  const [input, setInput] = useState("");
  const [log, setLog] = useState<{ who: string; text: string }[]>([]);
  const [busy, setBusy] = useState(false);
  function send(e: FormEvent) {
    e.preventDefault();
    if (!input.trim()) return;
    const q = input;
    setInput("");
    setLog((l) => [...l, { who: "bạn", text: q }, { who: "trợ lý", text: "" }]);
    setBusy(true);
    const es = new EventSource(`/api${base}/chat/stream?message=${encodeURIComponent(q)}`);
    es.addEventListener("token", (ev) => {
      const t = JSON.parse((ev as MessageEvent).data).text as string;
      setLog((l) => {
        const prev = l[l.length - 1].text;
        return [...l.slice(0, -1), { who: "trợ lý", text: (prev.startsWith("(đang tra cứu") ? "" : prev) + t }];
      });
    });
    const setLast = (text: string) => setLog((l) => [...l.slice(0, -1), { who: "trợ lý", text }]);
    es.addEventListener("discard", () => setLast("")); // text that preceded a tool call
    es.addEventListener("tool", (ev) => {
      const name = JSON.parse((ev as MessageEvent).data).name as string;
      setLast(`(đang tra cứu: ${name}…)`);
    });
    es.addEventListener("done", (ev) => {
      const d = JSON.parse((ev as MessageEvent).data);
      setLast(d.reply ?? "");
      if (d.drafts?.length) setLog((l) => [...l, { who: "hệ thống", text: `Đã tạo ${d.drafts.length} bản nháp — xem mục "Bản nháp chờ duyệt".` }]);
      es.close();
      setBusy(false);
    });
    es.addEventListener("error", (ev) => {
      const data = (ev as MessageEvent).data;
      if (data) setLast(`Lỗi: ${JSON.parse(data).message}`);
    });
    es.onerror = () => {
      es.close();
      setBusy(false);
    };
  }
  return (
    <>
      <h1>Trợ lý vận hành</h1>
      <div className="card">
        {log.map((m, i) => <p key={i} className="chat"><b>{m.who}:</b> {m.text}</p>)}
        {!log.length && <p className="muted">Ví dụ: “sản phẩm nào sắp hết hàng?”, “tăng giá SA-0001 lên 210000”. Xác nhận bằng “/confirm MÃ”.</p>}
      </div>
      <form onSubmit={send} className="row">
        <input value={input} onChange={(e) => setInput(e.target.value)} style={{ flex: 1 }} disabled={busy} />
        <button className="primary" disabled={busy}>Gửi</button>
      </form>
    </>
  );
}

function Suggestions({ base }: P) {
  const { data, err, reload } = useLoad<Items>(`${base}/suggestions`);
  const [msg, setMsg] = useState("");
  return (
    <>
      <h1>Gợi ý</h1>
      <Err msg={err || msg} />
      <Table
        rows={data?.items ?? []}
        actions={(r) => (
          <button onClick={() => api(`${base}/suggestions/${r.id}/draft`, { method: "POST", json: {} }).then((x) => { setMsg(JSON.stringify(x)); reload(); }).catch((e) => setMsg(e.message))}>
            Tạo bản nháp
          </button>
        )}
      />
    </>
  );
}

function Reports({ base }: P) {
  const { data, err, reload } = useLoad<Items>(`${base}/reports`);
  const [msg, setMsg] = useState("");
  const [day, setDay] = useState(() => new Date().toISOString().slice(0, 10));
  return (
    <>
      <h1>Báo cáo ngày</h1>
      <div className="row">
        <input type="date" aria-label="ngày báo cáo" value={day} onChange={(e) => setDay(e.target.value)} />
        <button onClick={() => api(`${base}/reports/generate?day=${encodeURIComponent(day)}`, { method: "POST" }).then(() => reload()).catch((e) => setMsg(e.message))}>Tạo báo cáo</button>
        <span className="muted">Số liệu tính bằng SQL; câu chữ AI bị loại nếu chứa số không có trong số liệu.</span>
      </div>
      <Err msg={err || msg} />
      {(data?.items ?? []).map((r, i) => (
        <div className="card" key={i}>
          <div className="row" style={{ justifyContent: "space-between" }}>
            <b>Ngày {r.date}</b>
            <span className="badge" title="Nguồn câu tóm tắt">{r.source === "llm" ? "AI tóm tắt" : "Mẫu cố định"}</span>
          </div>
          <p className="chat">{r.narrative}</p>
          <ReportMetrics m={r.metrics ?? {}} />
        </div>
      ))}
    </>
  );
}

const STATUS_VI: Record<string, string> = {
  processed: "Đã xử lý", received: "Chờ xử lý", processing: "Đang xử lý", failed: "Lỗi (sẽ thử lại)", dead: "Dead letter",
};

const pct = (v: unknown) => (v === null || v === undefined ? "—" : `${Number(v).toLocaleString("vi-VN")}%`);

function ReportMetrics({ m }: { m: Record<string, any> }) {
  const skus = (xs: any[] | undefined) =>
    xs?.length ? xs.map((x) => `${x.sku} (${x.units})`).join(", ") : "—";
  return (
    <>
      <Stats
        items={[
          { label: "Đơn hàng", value: cell(m.orders), hint: m.orders_dod_pct != null ? `${pct(m.orders_dod_pct)} so với ngày trước` : undefined },
          { label: "GMV", value: vnd(m.gmv ?? 0), hint: m.gmv_dod_pct != null ? `${pct(m.gmv_dod_pct)} so với ngày trước` : undefined },
          { label: "Giá trị TB/đơn", value: vnd(m.aov ?? 0) },
          { label: "Sản phẩm bán ra", value: cell(m.units) },
          { label: "Tỷ lệ hủy", value: pct(m.cancel_rate_pct), hint: `${m.cancelled ?? 0} đơn` },
          { label: "Tỷ lệ trả hàng", value: pct(m.return_rate_pct), hint: `${m.returned ?? 0} đơn` },
        ]}
      />
      <p className="muted">Bán chạy: {skus(m.top_skus)} · Bán chậm: {skus(m.bottom_skus)}</p>
    </>
  );
}

function Kb({ base }: P) {
  const { data, err, reload } = useLoad<Items>(`${base}/kb`);
  const [f, setF] = useState({ title: "", topic: "returns", body: "" });
  const [msg, setMsg] = useState("");
  async function add(e: FormEvent) {
    e.preventDefault();
    try {
      setMsg(JSON.stringify(await api(`${base}/kb`, { method: "POST", json: f })));
      reload();
    } catch (ex: any) {
      setMsg(ex.message);
    }
  }
  return (
    <>
      <h1>Chính sách (KB)</h1>
      <p className="muted">Tài liệu mâu thuẫn được đưa vào “conflict_review”; chỉ chủ shop chọn bản có hiệu lực.</p>
      <Err msg={err || msg} />
      <Table
        rows={data?.items ?? []}
        actions={(r) => r.status !== "active" && (
          <button onClick={() => api(`${base}/kb/${r.id}/activate`, { method: "POST" }).then(() => reload()).catch((e) => setMsg(e.message))}>Đặt hiệu lực</button>
        )}
      />
      <form onSubmit={add} className="card" style={{ marginTop: 16 }}>
        <div className="row">
          <input placeholder="tiêu đề" value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} />
          <select value={f.topic} onChange={(e) => setF({ ...f, topic: e.target.value })}>
            {["returns", "shipping", "warranty", "other"].map((t) => <option key={t}>{t}</option>)}
          </select>
        </div>
        <textarea rows={6} style={{ width: "100%" }} value={f.body} onChange={(e) => setF({ ...f, body: e.target.value })} />
        <button type="submit">Thêm tài liệu</button>
      </form>
    </>
  );
}

function Connections({ base }: P) {
  const { data, err } = useLoad<Items>(`${base}/connections`);
  return (
    <>
      <h1>Kết nối sàn</h1>
      <p className="muted">Chỉ sàn mock được kiểm chứng; Shopee/TikTok thật chưa xác minh (xem README).</p>
      <Err msg={err} />
      <Table rows={data?.items ?? []} />
    </>
  );
}

function Sync({ base }: P) {
  const { data, err, reload } = useLoad<any>(`${base}/sync`);
  return (
    <>
      <h1>Sức khỏe đồng bộ</h1>
      <Err msg={err} />
      {data && (
        <>
          <Stats
            items={Object.entries(data.counts ?? {}).map(([k, v]) => ({ label: STATUS_VI[k] ?? k, value: cell(v) }))}
          />
          <h1>Dead letter</h1>
          <Table
            rows={data.dead}
            actions={(r) => <button onClick={() => api(`${base}/sync/events/${r.id}/retry`, { method: "POST" }).then(reload)}>Thử lại</button>}
          />
          <h1 style={{ marginTop: 16 }}>Sự kiện gần đây</h1>
          <Table rows={data.recent} />
          <h1 style={{ marginTop: 16 }}>Kết nối</h1>
          <Table rows={data.connections} />
        </>
      )}
    </>
  );
}

function Audit({ base }: P) {
  const { data, err } = useLoad<Items>(`${base}/audit?limit=200`);
  const [verify, setVerify] = useState("");
  return (
    <>
      <h1>Nhật ký kiểm toán</h1>
      <div className="row">
        <button onClick={() => api(`${base}/audit/verify`).then((r) => setVerify(JSON.stringify(r))).catch((e) => setVerify(e.message))}>Kiểm tra chuỗi hash</button>
        <span className="muted">{verify}</span>
      </div>
      <Err msg={err} />
      <Table rows={data?.items ?? []} />
    </>
  );
}

function Settings() {
  const { data } = useLoad<any>("/me");
  return (
    <>
      <h1>Cài đặt</h1>
      <div className="card">
        <p>Vai trò và quyền của bạn trên từng cửa hàng (chỉ đọc; thay đổi do chủ shop thực hiện).</p>
        <Table rows={data?.shops ?? []} columns={["name", "role", "currency", "permissions"]} />
      </div>
      <div className="card muted">Hồ sơ LLM, ngưỡng guardrail và giá token cấu hình qua config/*.yaml và biến môi trường.</div>
    </>
  );
}

function NotFound() {
  return <p>Không tìm thấy mục này.</p>;
}

const VIEWS: Record<string, (p: P) => JSX.Element> = {
  orders: Orders,
  inventory: Inventory,
  listings: Listings,
  inbox: Inbox,
  drafts: Drafts,
  chat: Chat,
  suggestions: Suggestions,
  reports: Reports,
  kb: Kb,
  connections: Connections,
  sync: Sync,
  audit: Audit,
  settings: Settings,
};
