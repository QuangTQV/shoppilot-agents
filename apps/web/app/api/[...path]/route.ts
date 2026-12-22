// Same-origin proxy to the API so the httpOnly session cookie works without CORS.
// The target is read at request time (API_INTERNAL_URL), not baked in at build time.
import { NextRequest } from "next/server";

const API = process.env.API_INTERNAL_URL ?? "http://localhost:8000";
const HOP = new Set(["host", "connection", "content-length", "transfer-encoding", "accept-encoding"]);

async function proxy(req: NextRequest, ctx: { params: Promise<{ path: string[] }> }) {
  const { path } = await ctx.params;
  if (path.some((p) => p === ".." || p.includes("/"))) return new Response("bad path", { status: 400 });
  const url = `${API}/${path.map(encodeURIComponent).join("/")}${req.nextUrl.search}`;
  const headers = new Headers();
  req.headers.forEach((v, k) => {
    if (!HOP.has(k.toLowerCase())) headers.set(k, v);
  });
  const init: RequestInit = { method: req.method, headers, redirect: "manual" };
  if (!["GET", "HEAD"].includes(req.method)) init.body = await req.arrayBuffer();
  const res = await fetch(url, init);
  const out = new Headers();
  res.headers.forEach((v, k) => {
    if (!HOP.has(k.toLowerCase()) && k.toLowerCase() !== "content-encoding") out.append(k, v);
  });
  return new Response(res.body, { status: res.status, headers: out });
}

export const GET = proxy;
export const POST = proxy;
export const dynamic = "force-dynamic";
