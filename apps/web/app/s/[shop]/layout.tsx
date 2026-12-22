"use client";
import { ReactNode, useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { api, Me, Shop } from "@/lib/api";
import { SECTIONS } from "./sections";

export default function ShopLayout({ children }: { children: ReactNode }) {
  const { shop, section } = useParams<{ shop: string; section?: string }>();
  const [me, setMe] = useState<Me | null>(null);
  useEffect(() => {
    api<Me>("/me").then(setMe).catch(() => undefined);
  }, []);
  const current: Shop | undefined = me?.shops.find((s) => s.id === shop);
  const perms = new Set(current?.permissions ?? []);
  async function logout() {
    await api("/auth/logout", { method: "POST" });
    location.href = "/login";
  }
  return (
    <div className="layout">
      <nav className="side">
        <div className="brand">◆ ShopPilot</div>
        <select
          value={shop}
          onChange={(e) => (location.href = `/s/${e.target.value}/${section ?? "orders"}`)}
          style={{ width: "100%", marginBottom: 12 }}
        >
          {me?.shops.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
        </select>
        {SECTIONS.filter((s) => !s.perm || perms.has(s.perm)).map((s) => (
          <a key={s.key} href={`/s/${shop}/${s.key}`} className={s.key === section ? "on" : ""}>{s.label}</a>
        ))}
        <div className="me">
          <div className="me-email" title={me?.email}>{me?.email}</div>
          <span className="badge">{current?.role}</span>
          <button onClick={logout} style={{ width: "100%", marginTop: 10 }}>Đăng xuất</button>
        </div>
      </nav>
      <main>{children}</main>
    </div>
  );
}
