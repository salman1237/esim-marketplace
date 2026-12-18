"use client";

import React, { useState } from "react";
import Link from "next/link";
import { CheckCircle2, CreditCard, Mail, MessageCircle, Phone, Smartphone } from "lucide-react";
import { API_BASE } from "@/lib/api";
import { useAppSettings } from "@/lib/AppSettingsContext";

// FR-A01: order the Triptel eSIM adapter from the website (the Flutter app
// posts the same endpoint, FR-G07). No price is shown: the team calls the
// customer to confirm price and delivery.

const inputCls =
  "w-full bg-white border border-gray-300 rounded-xl px-3 py-2.5 text-sm text-slate-900 focus:outline-none focus:ring-2 focus:ring-brand-200";

export default function AdapterOrderPage() {
  const { publicSettings } = useAppSettings();
  const settings = publicSettings || {};
  const whatsappDigits = (settings.support_whatsapp || "").replace(/[^0-9]/g, "");
  const [form, setForm] = useState({ full_name: "", phone: "", email: "", address: "", quantity: 1, note: "" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);

  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
    setForm((f) => ({ ...f, [k]: k === "quantity" ? Number(e.target.value) : e.target.value }));

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    let token: string | null = null;
    try { token = localStorage.getItem("esim_token"); } catch { /* private mode */ }
    try {
      const res = await fetch(`${API_BASE}/api/v1/adapter-orders`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
        body: JSON.stringify({ ...form, email: form.email.trim() || null, note: form.note.trim() || null, source: "WEB" }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const detail = Array.isArray(data?.detail) ? data.detail.map((d: any) => d.msg).join(" ") : data?.detail;
        throw new Error(detail || "Couldn't place the order. Please try again.");
      }
      setDone(data.order_no);
    } catch (err: any) {
      setError(err.message || "Couldn't place the order. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="max-w-3xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
      <div className="flex items-center gap-3 mb-2">
        <div className="w-10 h-10 rounded-xl bg-brand-50 text-brand-600 flex items-center justify-center">
          <CreditCard className="w-5 h-5" />
        </div>
        <h1 className="text-2xl sm:text-3xl font-extrabold text-slate-900">Triptel eSIM adapter</h1>
      </div>
      <p className="text-sm text-slate-500 max-w-2xl">
        Phone doesn&apos;t support eSIM? The Triptel eSIM adapter is a removable eSIM card: put it in your phone&apos;s SIM
        slot, install your Triptel eSIM on it with the app, and travel connected. Order below and our team will call
        you to confirm the price and delivery.
      </p>

      <div className="mt-6 grid grid-cols-1 sm:grid-cols-3 gap-3">
        {[
          { icon: Smartphone, text: "Works in phones without eSIM" },
          { icon: CheckCircle2, text: "Install Triptel eSIMs with the app" },
          { icon: Phone, text: "We call to confirm price & delivery" },
        ].map(({ icon: Icon, text }) => (
          <div key={text} className="glass-panel rounded-2xl border border-gray-200 p-4 flex items-center gap-3">
            <Icon className="w-5 h-5 text-brand-600 shrink-0" />
            <span className="text-xs font-semibold text-slate-700">{text}</span>
          </div>
        ))}
      </div>

      {done ? (
        <div className="mt-8 rounded-2xl border border-emerald-200 bg-emerald-50 p-6" data-testid="adapter-order-done">
          <h2 className="text-lg font-bold text-emerald-900">Order placed: {done}</h2>
          <p className="mt-1 text-sm text-emerald-800">
            Thanks! Our team will call you on {form.phone} to confirm the price and delivery.
          </p>
          <Link href="/" className="mt-4 inline-block text-sm font-semibold text-brand-600 hover:underline">Back to Triptel</Link>
        </div>
      ) : (
        <form onSubmit={submit} className="mt-8 glass-panel rounded-2xl border border-gray-200 p-6 space-y-4">
          <h2 className="text-sm font-bold text-slate-900">Order an adapter</h2>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <label className="text-xs font-semibold text-slate-600 space-y-1">
              <span>Full name</span>
              <input required minLength={2} className={inputCls} value={form.full_name} onChange={set("full_name")} />
            </label>
            <label className="text-xs font-semibold text-slate-600 space-y-1">
              <span>Phone</span>
              <input required minLength={6} type="tel" className={inputCls} value={form.phone} onChange={set("phone")} />
            </label>
            <label className="text-xs font-semibold text-slate-600 space-y-1">
              <span>Email (optional)</span>
              <input type="email" className={inputCls} value={form.email} onChange={set("email")} />
            </label>
            <label className="text-xs font-semibold text-slate-600 space-y-1">
              <span>Quantity</span>
              <input required type="number" min={1} max={10} className={inputCls} value={form.quantity} onChange={set("quantity")} />
            </label>
          </div>
          <label className="block text-xs font-semibold text-slate-600 space-y-1">
            <span>Delivery address</span>
            <textarea required minLength={8} rows={3} className={inputCls} value={form.address} onChange={set("address")} />
          </label>
          <label className="block text-xs font-semibold text-slate-600 space-y-1">
            <span>Note (optional)</span>
            <textarea rows={2} className={inputCls} value={form.note} onChange={set("note")} />
          </label>
          {error && <p className="text-xs text-rose-600">{error}</p>}
          <button
            type="submit"
            disabled={busy}
            className="w-full sm:w-auto px-6 py-3 rounded-full bg-brand-600 text-white text-sm font-bold hover:bg-brand-700 disabled:opacity-50"
          >
            {busy ? "Placing order…" : "Place order"}
          </button>
        </form>
      )}

      <div className="mt-8">
        <h2 className="text-sm font-bold text-slate-900 mb-3">Or order by phone, WhatsApp or email</h2>
        <div className="flex flex-wrap gap-3">
          {whatsappDigits && (
            <a href={`https://wa.me/${whatsappDigits}`} target="_blank" rel="noopener noreferrer"
               className="inline-flex items-center gap-2 px-4 py-2 rounded-full border border-gray-200 text-sm font-semibold text-slate-700 hover:bg-gray-50">
              <MessageCircle className="w-4 h-4 text-emerald-600" /> WhatsApp
            </a>
          )}
          {settings.support_phone && (
            <a href={`tel:${settings.support_phone}`}
               className="inline-flex items-center gap-2 px-4 py-2 rounded-full border border-gray-200 text-sm font-semibold text-slate-700 hover:bg-gray-50">
              <Phone className="w-4 h-4 text-brand-600" /> Call
            </a>
          )}
          {settings.support_email && (
            <a href={`mailto:${settings.support_email}?subject=${encodeURIComponent("eSIM adapter order")}`}
               className="inline-flex items-center gap-2 px-4 py-2 rounded-full border border-gray-200 text-sm font-semibold text-slate-700 hover:bg-gray-50">
              <Mail className="w-4 h-4 text-brand-600" /> Email
            </a>
          )}
        </div>
      </div>
    </div>
  );
}
