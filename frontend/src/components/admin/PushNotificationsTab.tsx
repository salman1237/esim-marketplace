"use client";

import React, { useCallback, useEffect, useState } from "react";
import { Bell, RefreshCw, Send } from "lucide-react";
import { API_BASE } from "@/lib/api";
import { formatDateTime } from "@/lib/datetime";

// FR-N02: send push notifications to the mobile app (Firebase Cloud
// Messaging) and see what was sent: staff announcements, plus the automatic
// package alerts (plan expiring / data running low, FR-N03).

type Sent = {
  id: string;
  kind: "ADMIN" | "EXPIRY" | "LOW_DATA" | string;
  title: string;
  body: string;
  user_email?: string | null;
  sent_count: number;
  failed_count: number;
  created_at: string;
};

const KIND_LABEL: Record<string, string> = {
  ADMIN: "Staff",
  EXPIRY: "Plan expiring",
  LOW_DATA: "Low data",
  SUPPORT_REPLY: "Support reply",
  ESIM_READY: "eSIM ready",
  ORDER_REFUNDED: "Order refunded",
  WALLET_CREDIT: "Wallet",
  WITHDRAWAL: "Withdrawal",
  ESIM_TOPUP: "Data top-up",
};

function getToken() {
  try { return localStorage.getItem("esim_token"); } catch { return null; }
}

export default function PushNotificationsTab() {
  const [items, setItems] = useState<Sent[]>([]);
  const [configured, setConfigured] = useState<boolean | null>(null);
  const [devices, setDevices] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [target, setTarget] = useState<"ALL" | "USER">("ALL");
  const [email, setEmail] = useState("");

  const load = useCallback(async () => {
    const token = getToken();
    if (!token) return;
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_BASE}/api/v1/admin/push-notifications`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data?.detail || "Couldn't load notifications");
      setItems(data.items);
      setConfigured(data.configured);
      setDevices(data.devices);
    } catch (e: any) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  async function send(e: React.FormEvent) {
    e.preventDefault();
    const token = getToken();
    if (!token) return;
    const who = target === "ALL" ? `everyone (${devices} devices)` : email;
    if (!window.confirm(`Send "${title}" to ${who}?`)) return;
    setSending(true);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch(`${API_BASE}/api/v1/admin/push-notifications`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ title, body, target, user_email: target === "USER" ? email : null }),
      });
      const data = await res.json();
      if (!res.ok) {
        const detail = typeof data?.detail === "string" ? data.detail : "Couldn't send";
        throw new Error(detail);
      }
      setNotice(
        data.configured
          ? `Sent to ${data.sent_count} device(s)${data.failed_count ? `, ${data.failed_count} failed` : ""}. It's also in the app's inbox.`
          : "Saved to the app's inbox. Firebase isn't configured on the server yet, so no phone was buzzed.",
      );
      setTitle("");
      setBody("");
      await load();
    } catch (e: any) {
      setError(e.message);
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="space-y-4">
      <div className="glass-panel rounded-2xl border border-gray-200 p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Bell className="w-5 h-5 text-admin-600" />
          <h2 className="text-lg font-bold text-slate-900">Push notifications</h2>
        </div>
        <p className="text-xs text-slate-500">
          Goes to the Triptel mobile app: a phone notification, and an entry in the app&apos;s inbox. The app also
          sends automatic alerts when a customer&apos;s plan is about to expire (3 days and 1 day before) or has 20 %
          data left.
        </p>
        {configured === false && (
          <p className="text-xs rounded-lg border border-amber-200 bg-amber-50 text-amber-800 px-3 py-2">
            Firebase isn&apos;t configured on the server (FIREBASE_SERVICE_ACCOUNT_JSON). Notifications are saved to the
            app inbox but not pushed to phones.
          </p>
        )}
        <form onSubmit={send} className="space-y-3">
          <div className="flex gap-3 flex-wrap text-xs text-slate-700">
            <label className="flex items-center gap-1.5">
              <input type="radio" checked={target === "ALL"} onChange={() => setTarget("ALL")} />
              Everyone ({devices} device{devices === 1 ? "" : "s"})
            </label>
            <label className="flex items-center gap-1.5">
              <input type="radio" checked={target === "USER"} onChange={() => setTarget("USER")} />
              One customer
            </label>
          </div>
          {target === "USER" && (
            <input
              type="email" required value={email} onChange={(e) => setEmail(e.target.value)}
              placeholder="Customer's email"
              className="w-full bg-white border border-gray-300 rounded-lg px-3 py-2 text-sm text-slate-900"
            />
          )}
          <input
            required maxLength={120} value={title} onChange={(e) => setTitle(e.target.value)}
            placeholder="Title (e.g. Eid offer: 20 % off)"
            className="w-full bg-white border border-gray-300 rounded-lg px-3 py-2 text-sm text-slate-900"
          />
          <textarea
            required maxLength={1000} rows={3} value={body} onChange={(e) => setBody(e.target.value)}
            placeholder="Message"
            className="w-full bg-white border border-gray-300 rounded-lg px-3 py-2 text-sm text-slate-900"
          />
          <div className="flex items-center gap-3">
            <button
              type="submit" disabled={sending}
              className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-admin-600 text-white text-sm font-semibold disabled:opacity-40"
            >
              <Send className="w-4 h-4" /> {sending ? "Sending…" : "Send"}
            </button>
            {notice && <p className="text-xs text-emerald-700">{notice}</p>}
            {error && <p className="text-xs text-rose-600">{error}</p>}
          </div>
        </form>
      </div>

      <div className="glass-panel rounded-2xl border border-gray-200 p-5 space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-bold text-slate-900">Sent</h3>
          <button onClick={load} className="p-2 rounded-lg border border-gray-200 hover:bg-gray-50" aria-label="Refresh">
            <RefreshCw className="w-4 h-4 text-slate-600" />
          </button>
        </div>
        {loading ? (
          <p className="text-xs text-slate-500">Loading…</p>
        ) : items.length === 0 ? (
          <p className="text-xs text-slate-500">Nothing sent yet.</p>
        ) : (
          <div className="divide-y divide-gray-100">
            {items.map((n) => (
              <div key={n.id} className="py-3 text-xs">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="px-2 py-0.5 rounded-full border border-gray-200 bg-gray-50 text-[10px] font-bold text-slate-600">
                    {KIND_LABEL[n.kind] || n.kind}
                  </span>
                  <span className="font-semibold text-slate-900">{n.title}</span>
                  <span className="text-slate-500">→ {n.user_email || "Everyone"}</span>
                </div>
                <p className="text-slate-700 mt-1">{n.body}</p>
                <p className="text-[11px] text-slate-500 mt-1">
                  {formatDateTime(n.created_at)} · delivered to {n.sent_count} device(s)
                  {n.failed_count ? `, ${n.failed_count} failed` : ""}
                </p>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
