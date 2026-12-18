"use client";

import React, { useCallback, useEffect, useState } from "react";
import { CreditCard, RefreshCw } from "lucide-react";
import { API_BASE } from "@/lib/api";
import { formatDateTime } from "@/lib/datetime";

// FR-A01: eSIM adapter orders from the app and the website. A request
// record: staff call the customer to confirm price and delivery, then move
// the status along and keep a note.

type AdapterOrder = {
  id: string;
  order_no: string;
  full_name: string;
  phone: string;
  email?: string | null;
  address: string;
  quantity: number;
  note?: string | null;
  source: "APP" | "WEB";
  status: string;
  staff_note?: string | null;
  created_at: string;
};

const STATUS_BADGE: Record<string, string> = {
  NEW: "bg-amber-50 text-amber-700 border-amber-200",
  CONFIRMED: "bg-sky-50 text-sky-700 border-sky-200",
  SHIPPED: "bg-indigo-50 text-indigo-700 border-indigo-200",
  DELIVERED: "bg-emerald-50 text-emerald-700 border-emerald-200",
  CANCELLED: "bg-gray-100 text-slate-600 border-gray-200",
};

function getToken() {
  try { return localStorage.getItem("esim_token"); } catch { return null; }
}

export default function AdapterOrdersTab({ onCountChange }: { onCountChange?: (n: number) => void }) {
  const [orders, setOrders] = useState<AdapterOrder[]>([]);
  const [statuses, setStatuses] = useState<string[]>([]);
  const [filter, setFilter] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [savingId, setSavingId] = useState<string | null>(null);

  const load = useCallback(async () => {
    const token = getToken();
    if (!token) return;
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_BASE}/api/v1/admin/adapter-orders${filter ? `?status=${filter}` : ""}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data?.detail || "Couldn't load adapter orders");
      setOrders(data.orders);
      setStatuses(data.statuses);
      onCountChange?.(data.new_count);
    } catch (e: any) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  }, [filter, onCountChange]);

  useEffect(() => { load(); }, [load]);

  async function update(order: AdapterOrder, patch: { status?: string; staff_note?: string }) {
    const token = getToken();
    if (!token) return;
    setSavingId(order.id);
    setError(null);
    try {
      const res = await fetch(`${API_BASE}/api/v1/admin/adapter-orders/${order.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify(patch),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "Couldn't save");
      await load();
    } catch (e: any) {
      setError(e.message);
    } finally {
      setSavingId(null);
    }
  }

  return (
    <div className="glass-panel rounded-2xl border border-gray-200 p-5 space-y-4">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-2">
          <CreditCard className="w-5 h-5 text-admin-600" />
          <h2 className="text-lg font-bold text-slate-900">eSIM adapter orders</h2>
        </div>
        <div className="flex items-center gap-2">
          <select value={filter} onChange={(e) => setFilter(e.target.value)}
                  className="bg-white border border-gray-300 rounded-lg px-3 py-2 text-xs text-slate-900">
            <option value="">All statuses</option>
            {statuses.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
          <button onClick={load} className="p-2 rounded-lg border border-gray-200 hover:bg-gray-50" aria-label="Refresh">
            <RefreshCw className="w-4 h-4 text-slate-600" />
          </button>
        </div>
      </div>
      <p className="text-xs text-slate-500">
        Orders from the app and the website&apos;s /adapter page. No price is charged online: call the customer to confirm
        price and delivery, then update the status.
      </p>
      {error && <p className="text-xs text-rose-600">{error}</p>}
      {loading ? (
        <p className="text-xs text-slate-500">Loading…</p>
      ) : orders.length === 0 ? (
        <p className="text-xs text-slate-500">No adapter orders{filter ? ` with status ${filter}` : " yet"}.</p>
      ) : (
        <div className="space-y-3">
          {orders.map((o) => (
            <div key={o.id} className="rounded-xl border border-gray-200 p-4 bg-white">
              <div className="flex items-start justify-between gap-3 flex-wrap">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-sm font-bold text-slate-900">{o.order_no}</span>
                    <span className={`px-2 py-0.5 rounded-full border text-[10px] font-bold ${STATUS_BADGE[o.status] || STATUS_BADGE.NEW}`}>{o.status}</span>
                    <span className="text-[10px] text-slate-500">{o.source === "APP" ? "App" : "Website"}</span>
                  </div>
                  <p className="text-[11px] text-slate-500 mt-0.5">{formatDateTime(o.created_at)}</p>
                </div>
                <select
                  value={o.status}
                  disabled={savingId === o.id}
                  onChange={(e) => update(o, { status: e.target.value })}
                  className="bg-white border border-gray-300 rounded-lg px-2 py-1.5 text-xs text-slate-900"
                >
                  {statuses.map((s) => <option key={s} value={s}>{s}</option>)}
                </select>
              </div>
              <div className="mt-3 grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-1 text-xs text-slate-700">
                <div><span className="text-slate-500">Name:</span> {o.full_name}</div>
                <div><span className="text-slate-500">Phone:</span> <a className="text-admin-700 hover:underline" href={`tel:${o.phone}`}>{o.phone}</a></div>
                <div><span className="text-slate-500">Email:</span> {o.email || "—"}</div>
                <div><span className="text-slate-500">Quantity:</span> {o.quantity}</div>
                <div className="sm:col-span-2"><span className="text-slate-500">Address:</span> {o.address}</div>
                {o.note && <div className="sm:col-span-2"><span className="text-slate-500">Customer note:</span> {o.note}</div>}
              </div>
              <div className="mt-3 flex gap-2">
                <input
                  className="flex-1 bg-white border border-gray-300 rounded-lg px-3 py-1.5 text-xs text-slate-900"
                  placeholder="Staff note (price agreed, courier, tracking…)"
                  value={notes[o.id] ?? o.staff_note ?? ""}
                  onChange={(e) => setNotes((n) => ({ ...n, [o.id]: e.target.value }))}
                />
                <button
                  disabled={savingId === o.id || (notes[o.id] ?? o.staff_note ?? "") === (o.staff_note ?? "")}
                  onClick={() => update(o, { staff_note: notes[o.id] ?? "" })}
                  className="px-3 py-1.5 rounded-lg bg-admin-600 text-white text-xs font-semibold disabled:opacity-40"
                >
                  Save note
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
