"use client";
import { FormEvent, useState } from "react";
import { api } from "@/lib/api";

export default function Login() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [err, setErr] = useState("");
  async function submit(e: FormEvent) {
    e.preventDefault();
    setErr("");
    try {
      await api("/auth/login", { method: "POST", json: { email, password } });
      location.href = "/";
    } catch (ex: any) {
      setErr(ex.message);
    }
  }
  return (
    <main style={{ maxWidth: 360, margin: "10vh auto" }}>
      <h1>ShopPilot</h1>
      <form onSubmit={submit} className="card">
        <div className="row"><input placeholder="email" value={email} onChange={(e) => setEmail(e.target.value)} style={{ width: "100%" }} /></div>
        <div className="row"><input placeholder="mật khẩu" type="password" value={password} onChange={(e) => setPassword(e.target.value)} style={{ width: "100%" }} /></div>
        <button className="primary" type="submit">Đăng nhập</button>
        {err && <p className="err">{err}</p>}
      </form>
    </main>
  );
}
