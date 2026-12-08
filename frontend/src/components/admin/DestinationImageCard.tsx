"use client";

import React, { useEffect, useState } from "react";
import { ImageIcon, Upload } from "lucide-react";
import { api } from "@/lib/api";

type Country = { id: number; iso2: string; name_en: string; image_url: string | null };

function getToken() {
  try {
    return localStorage.getItem("esim_token");
  } catch {
    return null;
  }
}

function formatBytes(n: number) {
  return n >= 1024 * 1024 ? `${(n / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;
}

/**
 * FR-M01: set or clear a destination's photo (Country.image_url), shown as
 * the header on the app's destination screen. Upload a photo (the server
 * compresses it) or paste an https URL; with no photo the app keeps its
 * plain header.
 */
export default function DestinationImageCard() {
  const [search, setSearch] = useState("");
  const [results, setResults] = useState<Country[]>([]);
  const [selected, setSelected] = useState<Country | null>(null);
  const [url, setUrl] = useState("");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ kind: "ok" | "error"; text: string } | null>(null);

  useEffect(() => {
    const token = getToken();
    if (!token) return;
    const handle = setTimeout(async () => {
      try {
        const res = await api.getAdminCountries(token, search.trim() || undefined);
        setResults(res.countries.slice(0, 30));
      } catch (err: any) {
        setNotice({ kind: "error", text: err.message || "Couldn't load destinations" });
      }
    }, 300);
    return () => clearTimeout(handle);
  }, [search]);

  const pick = (c: Country) => {
    setSelected(c);
    setUrl(c.image_url || "");
    setNotice(null);
  };

  const applySaved = (imageUrl: string | null) => {
    if (!selected) return;
    setSelected({ ...selected, image_url: imageUrl });
    setUrl(imageUrl || "");
    setResults((prev) => prev.map((c) => (c.id === selected.id ? { ...c, image_url: imageUrl } : c)));
  };

  const upload = async (file: File | undefined) => {
    const token = getToken();
    if (!token || !selected || !file) return;
    setSaving(true);
    setNotice(null);
    try {
      const res = await api.uploadCountryImage(token, selected.id, file);
      applySaved(res.image_url);
      setNotice({
        kind: "ok",
        text: `Photo uploaded: ${formatBytes(res.original_bytes)} → ${formatBytes(res.stored_bytes)}, ${res.width}×${res.height}.`,
      });
    } catch (err: any) {
      setNotice({ kind: "error", text: err.message || "Couldn't upload the photo" });
    } finally {
      setSaving(false);
    }
  };

  const save = async (value: string | null) => {
    const token = getToken();
    if (!token || !selected) return;
    setSaving(true);
    setNotice(null);
    try {
      const res = await api.updateCountryImage(token, selected.id, value);
      applySaved(res.image_url);
      setNotice({ kind: "ok", text: res.image_url ? "Photo saved." : "Photo removed." });
    } catch (err: any) {
      setNotice({ kind: "error", text: err.message || "Couldn't save the photo" });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="glass-panel rounded-2xl p-6 border border-gray-200">
      <h3 className="text-base font-bold text-slate-900 flex items-center gap-2">
        <ImageIcon className="w-4 h-4 text-admin-600" /> Destination photos
      </h3>
      <p className="text-xs text-slate-500 mt-1 max-w-2xl">
        The photo at the top of a destination&apos;s screen in the app. Upload a JPEG, PNG or WebP (up to 10 MB;
        it&apos;s compressed automatically) or paste a full https:// image URL. With no photo, the app shows its
        plain header.
      </p>

      <div className="mt-4 grid gap-4 md:grid-cols-2 max-w-4xl">
        <div>
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search destinations…"
            className="w-full bg-white border border-gray-300 rounded-xl px-3 py-2 text-xs text-slate-900"
          />
          <div className="mt-2 max-h-56 overflow-y-auto flex flex-col gap-1 pr-1">
            {results.map((c) => (
              <button
                key={c.id}
                type="button"
                onClick={() => pick(c)}
                className={`flex items-center gap-2 rounded-lg px-2 py-1.5 text-start text-xs hover:bg-gray-50 ${
                  selected?.id === c.id ? "bg-admin-50 font-semibold" : ""
                }`}
              >
                <span className="text-slate-700 flex-1">{c.name_en}</span>
                {c.image_url && <span className="text-[10px] text-emerald-600">has photo</span>}
                <span className="text-[10px] text-slate-400">{c.iso2}</span>
              </button>
            ))}
            {results.length === 0 && <p className="text-[11px] text-slate-400 px-2 py-1.5">No destinations match.</p>}
          </div>
        </div>

        <div>
          {selected ? (
            <div className="space-y-3">
              <div className="text-xs font-bold text-slate-900">{selected.name_en}</div>
              {url.startsWith("https://") ? (
                <img src={url} alt={selected.name_en} className="w-full h-32 object-cover rounded-xl border border-gray-200" />
              ) : (
                <div className="w-full h-32 rounded-xl border border-dashed border-gray-300 flex items-center justify-center text-[11px] text-slate-400">
                  No photo
                </div>
              )}
              <label
                className={`flex items-center justify-center gap-2 w-full rounded-xl border border-dashed border-admin-300 bg-admin-50 hover:bg-admin-100 px-3 py-2 text-xs font-bold text-admin-700 cursor-pointer ${
                  saving ? "opacity-50 pointer-events-none" : ""
                }`}
              >
                <Upload className="w-3.5 h-3.5" />
                {saving ? "Uploading…" : "Upload photo"}
                <input
                  type="file"
                  accept="image/jpeg,image/png,image/webp"
                  className="sr-only"
                  disabled={saving}
                  onChange={(e) => {
                    upload(e.target.files?.[0]);
                    e.target.value = "";
                  }}
                />
              </label>
              <div className="text-[10px] text-slate-400 text-center">or paste an image URL</div>
              <input
                value={url}
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://…"
                maxLength={500}
                className="w-full bg-white border border-gray-300 rounded-xl px-3 py-2 text-xs text-slate-900"
              />
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={() => save(url.trim() || null)}
                  disabled={saving}
                  className="bg-admin-600 hover:bg-admin-500 disabled:opacity-50 text-white text-xs font-bold px-4 py-2 rounded-lg"
                >
                  {saving ? "Saving…" : "Save photo"}
                </button>
                {selected.image_url && (
                  <button
                    type="button"
                    onClick={() => save(null)}
                    disabled={saving}
                    className="px-4 py-2 rounded-lg bg-gray-100 hover:bg-gray-200 text-slate-700 text-xs font-bold disabled:opacity-50"
                  >
                    Remove photo
                  </button>
                )}
              </div>
            </div>
          ) : (
            <p className="text-xs text-slate-400">Pick a destination on the left.</p>
          )}
          {notice && (
            <p className={`text-xs font-medium mt-3 ${notice.kind === "ok" ? "text-emerald-600" : "text-rose-600"}`}>{notice.text}</p>
          )}
        </div>
      </div>
    </div>
  );
}
