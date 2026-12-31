"use client";

import React, { useEffect, useState } from "react";
import { Bot, CheckCircle2, Eye, EyeOff, PlugZap, RotateCcw, XCircle } from "lucide-react";
import { api, type AiAssistantForm } from "@/lib/api";
import ConfirmDialog from "@/components/ConfirmDialog";

function getToken() {
  try {
    return localStorage.getItem("esim_token");
  } catch {
    return null;
  }
}

const inputCls = "w-full bg-white border border-gray-300 rounded-lg px-3 py-2 text-xs text-slate-900";

/** FR-C517: the support chat's AI assistant connection (Super Admin only). */
export default function AiAssistantCard() {
  const [config, setConfig] = useState<any | null>(null);
  const [enabled, setEnabled] = useState(true);
  const [useCustom, setUseCustom] = useState(false);
  const [endpoint, setEndpoint] = useState("");
  const [deployment, setDeployment] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [showKey, setShowKey] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [resetOpen, setResetOpen] = useState(false);
  const [test, setTest] = useState<{ ok: boolean; message: string } | null>(null);
  const [notice, setNotice] = useState<{ kind: "ok" | "error"; text: string } | null>(null);

  const apply = (c: any) => {
    setConfig(c);
    setEnabled(!!c.enabled);
    setUseCustom(c.source === "admin");
    setEndpoint(c.source === "admin" ? c.endpoint || "" : "");
    setDeployment(c.source === "admin" ? c.deployment || "" : c.environment?.deployment || "");
    setApiKey("");
  };

  useEffect(() => {
    const token = getToken();
    if (!token) return;
    api.getAiAssistantConfig(token).then(apply).catch((err: any) => setNotice({ kind: "error", text: err.message || "Couldn't load the AI assistant settings" }));
  }, []);

  const savedHere = config?.source === "admin";
  const normalized = (u: string) => u.trim().replace(/\/+$/, "").toLowerCase();
  // A saved key only ever goes to the endpoint it was saved with.
  const keyKeptForThisEndpoint = savedHere && normalized(endpoint) === normalized(config?.endpoint || "");
  const needsKey = useCustom && !apiKey && !keyKeptForThisEndpoint;
  const canSubmit = !useCustom || (endpoint.trim() && deployment.trim() && !needsKey);

  const form = (): AiAssistantForm => ({
    enabled,
    use_custom: useCustom,
    ...(useCustom ? { endpoint: endpoint.trim(), deployment: deployment.trim(), ...(apiKey ? { api_key: apiKey.trim() } : {}) } : {}),
  });

  const save = async () => {
    const token = getToken();
    if (!token || !canSubmit) return;
    setSaving(true);
    setNotice(null);
    try {
      const c = await api.updateAiAssistantConfig(token, form());
      apply(c);
      setNotice({
        kind: "ok",
        text: !c.enabled
          ? "Saved — the AI assistant is off. Every chat now waits for staff."
          : c.active
            ? "Saved — the next customer message uses these settings."
            : "Saved, but the assistant has no complete connection, so it won't reply.",
      });
    } catch (err: any) {
      setNotice({ kind: "error", text: err.message || "Couldn't save" });
    } finally {
      setSaving(false);
    }
  };

  const runTest = async () => {
    const token = getToken();
    if (!token) return;
    setTesting(true);
    setTest(null);
    try {
      // Tests what's in the form when it's a custom connection; otherwise the connection in use.
      const res = await api.testAiAssistantConfig(token, useCustom && canSubmit ? form() : undefined);
      setTest({ ok: res.ok, message: res.message });
    } catch (err: any) {
      setTest({ ok: false, message: err.message || "Test failed" });
    } finally {
      setTesting(false);
    }
  };

  const reset = async () => {
    const token = getToken();
    if (!token) return;
    setSaving(true);
    try {
      apply(await api.resetAiAssistantConfig(token));
      setNotice({ kind: "ok", text: "Removed — the server's own AI settings are used again, switched on." });
    } catch (err: any) {
      setNotice({ kind: "error", text: err.message || "Couldn't reset" });
    } finally {
      setSaving(false);
      setResetOpen(false);
    }
  };

  const env = config?.environment;
  const status = !config
    ? null
    : !config.enabled
      ? { cls: "bg-slate-100 text-slate-700 border-slate-300", text: "Off" }
      : config.active
        ? { cls: "bg-emerald-50 text-emerald-700 border-emerald-200", text: `On · ${savedHere ? "set here" : "server settings"}` }
        : { cls: "bg-rose-50 text-rose-700 border-rose-200", text: "On, but not configured" };

  return (
    <div className="glass-panel rounded-2xl p-6 border border-gray-200">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-base font-bold text-slate-900 flex items-center gap-2">
            <Bot className="w-4 h-4 text-admin-600" /> AI assistant (support chat)
          </h3>
          <p className="text-xs text-slate-500 mt-1 max-w-2xl">
            The model that answers customers in support chat. Changes apply to the next customer message — no redeploy.
            The API key is stored encrypted and never shown again.
          </p>
        </div>
        {status && <span className={`text-[11px] font-bold px-2.5 py-1 rounded-full border ${status.cls}`}>{status.text}</span>}
      </div>

      {config?.saved_key_unreadable && (
        <p className="mt-3 text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
          The saved API key can no longer be read (the server&apos;s secret key changed). The server settings are in use until you enter it again and save.
        </p>
      )}

      <label className="mt-4 flex items-center justify-between gap-3 rounded-xl border border-gray-200 px-3 py-2.5 cursor-pointer">
        <span>
          <span className="block text-xs font-bold text-slate-900">AI replies</span>
          <span className="block text-[11px] text-slate-500">Off: no chat gets an AI answer; every ticket waits for staff.</span>
        </span>
        <input type="checkbox" role="switch" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} className="w-5 h-5 accent-admin-600" aria-label="AI replies on" />
      </label>

      <div className="mt-4">
        <div className="text-[11px] text-slate-700 font-semibold mb-1">Connection</div>
        <div className="flex flex-col sm:flex-row gap-2">
          {[
            { v: false, title: "Server settings", sub: env?.endpoint ? `${env.endpoint} · ${env.deployment || "?"}${env.api_key_last4 ? ` · key …${env.api_key_last4}` : ""}` : "not set on the server" },
            { v: true, title: "Custom", sub: "an endpoint, model and key entered here" },
          ].map((o) => (
            <button
              key={String(o.v)}
              type="button"
              onClick={() => setUseCustom(o.v)}
              className={`flex-1 text-start rounded-lg border px-3 py-2 ${useCustom === o.v ? "border-admin-500 bg-admin-50" : "border-gray-300 bg-white hover:bg-gray-50"}`}
            >
              <div className="text-xs font-bold text-slate-900">{o.title}</div>
              <div className="text-[10px] font-mono text-slate-500 break-all">{o.sub}</div>
            </button>
          ))}
        </div>
      </div>

      {useCustom && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3 mt-3">
          <div className="md:col-span-2">
            <label htmlFor="ai-endpoint" className="text-[11px] text-slate-700 font-semibold block mb-1">Endpoint URL (Azure OpenAI resource)</label>
            <input id="ai-endpoint" className={`${inputCls} font-mono`} value={endpoint} autoComplete="off" spellCheck={false} onChange={(e) => setEndpoint(e.target.value)} placeholder="https://your-resource.openai.azure.com" />
          </div>
          <div>
            <label htmlFor="ai-deployment" className="text-[11px] text-slate-700 font-semibold block mb-1">Model (deployment name)</label>
            <input id="ai-deployment" className={`${inputCls} font-mono`} value={deployment} autoComplete="off" spellCheck={false} onChange={(e) => setDeployment(e.target.value)} placeholder="gpt-5-mini" />
          </div>
          <div>
            <label htmlFor="ai-key" className="text-[11px] text-slate-700 font-semibold block mb-1">API key</label>
            <div className="relative">
              <input
                id="ai-key"
                className={`${inputCls} pe-9 font-mono`}
                type={showKey ? "text" : "password"}
                autoComplete="new-password"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder={keyKeptForThisEndpoint ? `saved …${config?.api_key_last4 || ""} — leave blank to keep` : "Required"}
              />
              <button type="button" onClick={() => setShowKey(!showKey)} className="absolute end-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-700" aria-label={showKey ? "Hide API key" : "Show API key"}>
                {showKey ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
              </button>
            </div>
            {savedHere && !keyKeptForThisEndpoint && endpoint.trim() && (
              <p className="text-[11px] text-amber-700 mt-1">A new endpoint needs the key again — a saved key is only ever sent to the endpoint it was saved with.</p>
            )}
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3 mt-4">
        <button type="button" onClick={save} disabled={!canSubmit || saving} className="bg-admin-600 hover:bg-admin-500 disabled:opacity-50 text-white text-xs font-bold px-4 py-2.5 rounded-xl">
          {saving ? "Saving…" : "Save AI settings"}
        </button>
        <button type="button" onClick={runTest} disabled={testing || (useCustom && !canSubmit)} className="flex items-center gap-1.5 bg-white hover:bg-gray-50 border border-gray-300 text-slate-700 text-xs font-bold px-4 py-2.5 rounded-xl disabled:opacity-60">
          <PlugZap className="w-3.5 h-3.5" /> {testing ? "Testing…" : useCustom ? "Test this connection" : "Test current connection"}
        </button>
        {config?.updated_at && (
          <button type="button" onClick={() => setResetOpen(true)} className="flex items-center gap-1 text-xs text-slate-600 hover:text-rose-600">
            <RotateCcw className="w-3.5 h-3.5" /> Back to server settings
          </button>
        )}
      </div>
      {test && (
        <p role="status" className={`mt-3 text-xs font-medium flex items-center gap-1.5 ${test.ok ? "text-emerald-700" : "text-rose-700"}`}>
          {test.ok ? <CheckCircle2 className="w-4 h-4" /> : <XCircle className="w-4 h-4" />} {test.message}
        </p>
      )}
      {notice && <p role="status" className={`text-xs font-medium mt-3 ${notice.kind === "ok" ? "text-emerald-600" : "text-rose-600"}`}>{notice.text}</p>}

      <ConfirmDialog
        open={resetOpen}
        title="Remove the AI settings saved here?"
        tone="danger"
        icon={<RotateCcw className="w-5 h-5" />}
        confirmLabel="Remove"
        busy={saving}
        onConfirm={reset}
        onCancel={() => setResetOpen(false)}
      >
        <p>
          The assistant goes back to the server&apos;s own settings and is switched on
          {env?.endpoint ? <> — <strong>{env.endpoint}</strong> ({env.deployment})</> : <> — but the server has none, so it won&apos;t reply</>}.
        </p>
      </ConfirmDialog>
    </div>
  );
}
