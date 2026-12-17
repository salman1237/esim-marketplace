"use client";

import React, { useCallback, useEffect, useState } from "react";
import { BookOpen, Pencil, Plus, Trash2, X } from "lucide-react";
import { api } from "@/lib/api";

/**
 * FR-C501's admin CRUD - plain content, no embedding step (see
 * docs/Architecture.md "AI assistant"). Deliberately simple: a list plus
 * an inline create/edit form, matching this project's existing proportion
 * for a small, staff-curated content set (no bulk import, no versioning).
 */
export default function FaqAdminPanel({ token }: { token: string }) {
  const [articles, setArticles] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<any | null>(null); // null = not composing, {} = new, {...} = editing
  const [form, setForm] = useState({ title: "", body: "", tags: "", is_active: true });
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    try {
      setArticles(await api.getFaqArticles(token));
    } catch (err: any) {
      setError(err.message || "Couldn't load FAQ articles");
    } finally {
      setLoading(false);
    }
  }, [token]);

  useEffect(() => { load(); }, [load]);

  const startNew = () => { setForm({ title: "", body: "", tags: "", is_active: true }); setEditing({}); };
  const startEdit = (a: any) => { setForm({ title: a.title, body: a.body, tags: a.tags, is_active: a.is_active }); setEditing(a); };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      if (editing?.id) await api.updateFaqArticle(token, editing.id, form);
      else await api.createFaqArticle(token, form);
      setEditing(null);
      await load();
    } catch (err: any) {
      setError(err.message || "Couldn't save that article");
    } finally {
      setSaving(false);
    }
  };

  const remove = async (id: string) => {
    try {
      await api.deleteFaqArticle(token, id);
      await load();
    } catch (err: any) {
      setError(err.message || "Couldn't delete that article");
    }
  };

  if (loading) return <div className="h-24 rounded-xl bg-gray-100 animate-pulse" />;

  return (
    <div className="glass-panel rounded-2xl p-6 border border-gray-200 mt-4">
      <div className="flex items-center justify-between mb-1">
        <h3 className="text-base font-bold text-slate-900 flex items-center gap-2">
          <BookOpen className="w-4 h-4 text-admin-600" /> FAQ articles
        </h3>
        {!editing && (
          <button
            type="button" onClick={startNew}
            className="inline-flex items-center gap-1 bg-admin-600 hover:bg-admin-500 text-white text-[11px] font-bold px-3 py-1.5 rounded-lg"
          >
            <Plus className="w-3.5 h-3.5" /> New article
          </button>
        )}
      </div>
      <p className="text-xs text-slate-500 mb-4">
        What the AI assistant can answer from - plain keyword matching, no embedding (see DECISIONS.md).
      </p>

      {error && <p className="text-xs text-rose-600 mb-3">{error}</p>}

      {editing && (
        <form onSubmit={submit} className="rounded-xl border border-gray-200 p-4 mb-4 space-y-3">
          <div className="flex items-center justify-between">
            <h4 className="text-xs font-bold text-slate-900">{editing.id ? "Edit article" : "New article"}</h4>
            <button type="button" onClick={() => setEditing(null)} aria-label="Cancel">
              <X className="w-3.5 h-3.5 text-slate-400 hover:text-rose-600" />
            </button>
          </div>
          <input
            required minLength={3} maxLength={200}
            value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })}
            placeholder="Title (e.g. eSIM not activating)"
            className="w-full bg-white border border-gray-300 rounded-xl px-3 py-2 text-xs text-slate-900"
          />
          <textarea
            required rows={3}
            value={form.body} onChange={(e) => setForm({ ...form, body: e.target.value })}
            placeholder="The answer - what the AI should say."
            className="w-full bg-white border border-gray-300 rounded-xl px-3 py-2 text-xs text-slate-900"
          />
          <input
            value={form.tags} onChange={(e) => setForm({ ...form, tags: e.target.value })}
            placeholder="Tags, comma-separated (optional)"
            className="w-full bg-white border border-gray-300 rounded-xl px-3 py-2 text-xs text-slate-900"
          />
          <label className="flex items-center gap-2 text-xs text-slate-700">
            <input type="checkbox" checked={form.is_active} onChange={(e) => setForm({ ...form, is_active: e.target.checked })} />
            Active (visible to the AI)
          </label>
          <button type="submit" disabled={saving} className="bg-admin-600 hover:bg-admin-500 disabled:opacity-60 text-white text-xs font-bold px-4 py-2 rounded-xl">
            {saving ? "Saving…" : "Save"}
          </button>
        </form>
      )}

      {articles.length === 0 ? (
        <div className="py-8 text-center text-xs text-slate-500">No FAQ articles yet.</div>
      ) : (
        <ul className="divide-y divide-gray-100">
          {articles.map((a) => (
            <li key={a.id} className="py-3 flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="text-xs font-semibold text-slate-900 flex items-center gap-1.5">
                  {a.title}
                  {!a.is_active && <span className="text-[9px] uppercase font-bold text-slate-400 bg-gray-100 rounded px-1.5 py-0.5">inactive</span>}
                </div>
                <div className="text-[11px] text-slate-500 truncate max-w-md">{a.body}</div>
              </div>
              <div className="flex gap-1.5 shrink-0">
                <button type="button" onClick={() => startEdit(a)} aria-label="Edit" className="p-1 rounded hover:bg-gray-100">
                  <Pencil className="w-3.5 h-3.5 text-slate-500" />
                </button>
                <button type="button" onClick={() => remove(a.id)} aria-label="Delete" className="p-1 rounded hover:bg-gray-100">
                  <Trash2 className="w-3.5 h-3.5 text-rose-500" />
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
