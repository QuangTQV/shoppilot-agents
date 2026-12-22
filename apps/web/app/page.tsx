"use client";
import { useEffect, useState } from "react";
import { api, Me } from "@/lib/api";

export default function Home() {
  const [me, setMe] = useState<Me | null>(null);
  const [err, setErr] = useState("");
  useEffect(() => {
    api<Me>("/me").then(setMe).catch((e) => setErr(String(e.message)));
  }, []);
  if (err) return <main className="err">{err}</main>;
  if (!me) return <main className="muted">Đang tải…</main>;
  return (
    <main>
      <h1>Chọn cửa hàng</h1>
      <p className="muted">{me.email}</p>
      {me.shops.map((s) => (
        <div className="card" key={s.id}>
          <a href={`/s/${s.id}/orders`}>{s.name}</a> <span className="badge">{s.role}</span>
        </div>
      ))}
    </main>
  );
}
