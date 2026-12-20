"use client";

// FR-U01: the public "delete your account" page Google Play links to. It must
// work without the app: anyone can read what happens, a signed-in customer can
// delete right here, and everyone else gets the sign-in link or the email
// route.
import React, { useEffect, useState } from "react";
import Link from "next/link";
import { AlertTriangle, CheckCircle2, Mail, Trash2 } from "lucide-react";
import { API_BASE } from "@/lib/api";
import { useAppSettings } from "@/lib/AppSettingsContext";

type Blocker = { code: string; message: string };
type Check = { can_delete: boolean; blockers: Blocker[]; requires_password: boolean; confirm_word: string };

export default function DeleteAccountPage() {
  const { publicSettings } = useAppSettings();
  const supportEmail: string | undefined = publicSettings?.support_email;
  const [token, setToken] = useState<string | null>(null);
  const [check, setCheck] = useState<Check | null>(null);
  const [loading, setLoading] = useState(true);
  const [confirm, setConfirm] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(false);

  useEffect(() => {
    const t = localStorage.getItem("esim_token");
    setToken(t);
    if (!t) {
      setLoading(false);
      return;
    }
    fetch(`${API_BASE}/api/v1/auth/me/deletion`, { headers: { Authorization: `Bearer ${t}` } })
      .then(async (r) => {
        if (r.status === 401) {
          localStorage.removeItem("esim_token");
          setToken(null);
          return;
        }
        if (r.ok) setCheck(await r.json());
      })
      .catch(() => setError("We couldn't reach Triptel. Please try again."))
      .finally(() => setLoading(false));
  }, []);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!token || !check) return;
    setSubmitting(true);
    setError(null);
    try {
      const r = await fetch(`${API_BASE}/api/v1/auth/me/delete`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ confirm, password: check.requires_password ? password : undefined }),
      });
      const body = await r.json().catch(() => ({}));
      if (r.ok) {
        localStorage.removeItem("esim_token");
        localStorage.removeItem("esim_role");
        setDone(true);
        return;
      }
      if (r.status === 409 && body?.detail?.blockers) {
        setCheck({ ...check, can_delete: false, blockers: body.detail.blockers });
        return;
      }
      setError(typeof body?.detail === "string" ? body.detail : "Your account couldn't be deleted. Please try again.");
    } catch {
      setError("We couldn't reach Triptel. Please try again.");
    } finally {
      setSubmitting(false);
    }
  };

  const word = check?.confirm_word || "DELETE";
  const ready = confirm.trim().toUpperCase() === word && (!check?.requires_password || password.length > 0);

  return (
    <div className="max-w-2xl mx-auto px-4 sm:px-6 lg:px-8 py-12">
      <h1 className="text-3xl font-extrabold text-slate-900">Delete your Triptel account</h1>
      <p className="text-sm text-slate-600 mt-2">
        You can delete your account in the Triptel app (Account &rarr; Delete account) or on this page.
      </p>

      <div className="glass-panel rounded-2xl p-6 border border-gray-200 mt-6 space-y-3 text-sm text-slate-700">
        <h2 className="text-base font-bold text-slate-900">What happens</h2>
        <p><strong>Deleted straight away:</strong> your name, email, phone number, username, profile picture and
          Google sign-in link; identity-verification documents; saved bank and mobile-wallet payout accounts;
          support conversations; notifications and the devices registered for them; your password.</p>
        <p><strong>Kept, without your contact details:</strong> records of orders, payments and withdrawals, which we
          must keep for accounting and legal reasons.</p>
        <p><strong>eSIMs already on your phone</strong> keep working until their plan ends, but you can no longer see,
          top up or get support for them in Triptel. Unused promo (reward) credit is lost.</p>
        <p>You can&apos;t delete while your wallet still holds money, a withdrawal is waiting to be paid, or an order is
          still being prepared. Deleting can&apos;t be undone; you can sign up again later with the same email.</p>
      </div>

      <div className="glass-panel rounded-2xl p-6 border border-gray-200 mt-6">
        {loading ? (
          <p className="text-sm text-slate-500">Loading&hellip;</p>
        ) : done ? (
          <div className="flex items-start gap-3 text-sm text-slate-700" role="status">
            <CheckCircle2 className="w-5 h-5 text-green-600 shrink-0" />
            <p>Your account has been deleted. Thank you for travelling with Triptel.</p>
          </div>
        ) : !token ? (
          <div className="space-y-3 text-sm text-slate-700">
            <p>To delete your account here, sign in first, then open this page again.</p>
            <Link href="/auth/login" className="inline-flex px-4 py-2 rounded-full bg-brand-600 text-white font-semibold">
              Sign in
            </Link>
            {supportEmail && (
              <p>
                Can&apos;t sign in? Email{" "}
                <a className="text-brand-600 font-semibold inline-flex items-center gap-1"
                   href={`mailto:${supportEmail}?subject=${encodeURIComponent("Delete my Triptel account")}`}>
                  <Mail className="w-4 h-4" /> {supportEmail}
                </a>{" "}
                from the address on your account and we&apos;ll delete it for you.
              </p>
            )}
          </div>
        ) : check && !check.can_delete ? (
          <div className="space-y-2 text-sm text-slate-700">
            <p className="font-semibold text-slate-900">Your account can&apos;t be deleted yet:</p>
            <ul className="list-disc pl-5 space-y-1">
              {check.blockers.map((b) => <li key={b.code}>{b.message}</li>)}
            </ul>
          </div>
        ) : check ? (
          <form onSubmit={submit} className="space-y-4 text-sm">
            <div className="flex items-start gap-2 text-amber-700">
              <AlertTriangle className="w-5 h-5 shrink-0" />
              <p>This permanently deletes your Triptel account.</p>
            </div>
            {check.requires_password && (
              <label className="block">
                <span className="font-semibold text-slate-800">Your password</span>
                <input type="password" autoComplete="current-password" value={password}
                       onChange={(e) => setPassword(e.target.value)}
                       className="mt-1 w-full rounded-xl border border-gray-300 px-3 py-2" />
              </label>
            )}
            <label className="block">
              <span className="font-semibold text-slate-800">Type {word} to confirm</span>
              <input value={confirm} onChange={(e) => setConfirm(e.target.value)} autoCapitalize="characters"
                     className="mt-1 w-full rounded-xl border border-gray-300 px-3 py-2" />
            </label>
            {error && <p className="text-red-600" role="alert">{error}</p>}
            <button type="submit" disabled={!ready || submitting}
                    className="inline-flex items-center gap-2 px-4 py-2 rounded-full bg-red-600 text-white font-semibold disabled:opacity-50">
              <Trash2 className="w-4 h-4" /> {submitting ? "Deleting…" : "Delete my account"}
            </button>
          </form>
        ) : (
          error && <p className="text-sm text-red-600" role="alert">{error}</p>
        )}
      </div>
    </div>
  );
}
