"use client";

import React, { useState } from "react";
import Link from "next/link";
import { ChevronRight, FileText, Package, Paperclip, Receipt, Send, X } from "lucide-react";
import { api } from "@/lib/api";
import { formatDateTime } from "@/lib/datetime";
import { useAppSettings } from "@/lib/AppSettingsContext";

export const STATUS_STYLE: Record<string, { badge: string; label: string }> = {
  OPEN: { badge: "bg-amber-50 text-amber-700 border-amber-200", label: "Waiting for support" },
  ANSWERED: { badge: "bg-brand-50 text-brand-700 border-brand-200", label: "Support replied" },
  RESOLVED: { badge: "bg-emerald-50 text-emerald-700 border-emerald-200", label: "Resolved" },
  CLOSED: { badge: "bg-gray-100 text-slate-600 border-gray-200", label: "Closed" },
};

// Staff read the same labels from the queue's point of view.
export const STAFF_STATUS_LABEL: Record<string, string> = {
  OPEN: "Needs a reply",
  ANSWERED: "Waiting on customer",
  RESOLVED: "Resolved",
  CLOSED: "Closed",
};

export function StatusBadge({ status, staff = false }: { status: string; staff?: boolean }) {
  const style = STATUS_STYLE[status] || STATUS_STYLE.OPEN;
  return (
    <span className={`text-[10px] font-bold px-2 py-0.5 rounded border whitespace-nowrap ${style.badge}`}>
      {staff ? STAFF_STATUS_LABEL[status] || status : style.label}
    </span>
  );
}

function AttachmentChip({ attachment }: { attachment: any }) {
  const [busy, setBusy] = useState(false);
  const open = async () => {
    const token = localStorage.getItem("esim_token");
    if (!token) return;
    setBusy(true);
    try {
      const { url } = await api.getSupportAttachmentUrl(token, attachment.url);
      window.open(url, "_blank", "noopener");
    } catch {
      // Nothing useful to say beyond the file not opening.
    } finally {
      setBusy(false);
    }
  };
  return (
    <button
      type="button"
      onClick={open}
      disabled={busy}
      className="inline-flex items-center gap-1.5 rounded-lg border border-gray-300 bg-white px-2 py-1 text-[11px] text-slate-700 hover:border-brand-500 disabled:opacity-60"
    >
      <FileText className="w-3 h-3 shrink-0" />
      <span className="max-w-[160px] truncate">{attachment.name}</span>
      <span className="text-slate-400">{Math.round(attachment.size_bytes / 1024)}KB</span>
    </button>
  );
}

// author_avatar_url comes straight from User.avatar_url (Rules.md) - never
// a generated-avatar service call for a user with none; initials instead.
function Avatar({ name, url }: { name: string; url?: string | null }) {
  if (url) {
    return <img src={url} alt="" referrerPolicy="no-referrer" className="w-6 h-6 rounded-full object-cover shrink-0" />;
  }
  const initial = (name || "?").trim().charAt(0).toUpperCase() || "?";
  return (
    <span className="w-6 h-6 rounded-full bg-gray-200 text-slate-600 text-[11px] font-bold flex items-center justify-center shrink-0">
      {initial}
    </span>
  );
}

function SharedOrderCard({ order }: { order: any }) {
  const { formatPrice } = useAppSettings();
  if (!order) {
    return (
      <div className="mt-2 rounded-xl border border-gray-200 bg-gray-50 px-3 py-2 text-[11px] text-slate-500">
        This order is no longer available.
      </div>
    );
  }
  // Clickable only once the order has an eSIM to show - the same
  // /my-esims/{id} page esims.py's _load already lets the order's owner
  // OR staff open (see support_svc.serialize_shared_order). Still readable
  // as a plain card, just not a link, while the order is pre-provisioned.
  const content = (
    <>
      <Receipt className="w-4 h-4 text-brand-500 shrink-0" />
      <div className="min-w-0 flex-1">
        <div className="text-[11px] font-bold text-slate-900 truncate">{order.product_title || "Order"}</div>
        <div className="text-[10px] text-slate-400 font-mono">{order.order_no}</div>
      </div>
      <div className="text-[11px] font-bold text-slate-700 shrink-0">
        {formatPrice(Number(order.total_amount))}
      </div>
      {order.esim_profile_id && <ChevronRight className="w-3.5 h-3.5 text-slate-300 shrink-0" />}
    </>
  );
  if (order.esim_profile_id) {
    return (
      <Link
        href={`/my-esims/${order.esim_profile_id}`}
        target="_blank"
        rel="noopener noreferrer"
        className="mt-2 rounded-xl border border-gray-200 bg-white px-3 py-2 flex items-center gap-2 hover:border-brand-300 hover:bg-brand-50/40 transition-colors"
      >
        {content}
      </Link>
    );
  }
  return (
    <div className="mt-2 rounded-xl border border-gray-200 bg-white px-3 py-2 flex items-center gap-2">
      {content}
    </div>
  );
}

function SharedProductCard({ product }: { product: any }) {
  const { formatPrice } = useAppSettings();
  if (!product) {
    return (
      <div className="mt-2 rounded-xl border border-gray-200 bg-gray-50 px-3 py-2 text-[11px] text-slate-500">
        This package isn&apos;t available any more.
      </div>
    );
  }
  const dataLabel = product.is_unlimited ? "Unlimited" : `${Number(product.data_amount_gb)} GB`;
  // The card opens the package's own page (explore/[slug]/[productId]) -
  // title, description, share - and Buy Now lands on that same page with
  // ?buy=1, which starts the purchase flow straight away (login first if
  // signed out, then it resumes). New tab, so the chat stays open. Public,
  // no auth needed, so it works the same for a customer and for staff.
  const page = product.country_slug ? `/explore/${product.country_slug}/${product.id}` : null;
  const info = (
    <>
      <Package className="w-4 h-4 text-brand-500 shrink-0" />
      <div className="min-w-0 flex-1">
        <div className="text-[11px] font-bold text-slate-900 truncate">{product.title}</div>
        <div className="text-[10px] text-slate-400">{dataLabel} · {product.validity_days} days</div>
      </div>
      <div className="text-[11px] font-bold text-slate-700 shrink-0">
        {formatPrice(Number(product.retail_price))}
      </div>
    </>
  );
  return (
    <div className="mt-2 rounded-xl border border-gray-200 bg-white px-3 py-2 flex items-center gap-2 hover:border-brand-300 transition-colors">
      {page ? (
        <Link href={page} target="_blank" rel="noopener noreferrer" className="flex items-center gap-2 min-w-0 flex-1">
          {info}
        </Link>
      ) : (
        <div className="flex items-center gap-2 min-w-0 flex-1">{info}</div>
      )}
      {page && (
        <Link
          href={`${page}?buy=1`}
          target="_blank"
          rel="noopener noreferrer"
          className="shrink-0 rounded-lg bg-brand-600 hover:bg-brand-500 text-white text-[10px] font-bold px-2.5 py-1.5"
        >
          Buy now
        </Link>
      )}
    </div>
  );
}

const LIST_PREVIEW = 5;

/** FR-C514: a PRODUCT_LIST message - every package the AI found, each a
 * full card with its own Buy Now. Long lists start folded so one answer
 * doesn't push the rest of the conversation off screen. */
function SharedProductList({ products }: { products: any[] }) {
  const [expanded, setExpanded] = useState(false);
  if (!products?.length) {
    return (
      <div className="mt-2 rounded-xl border border-gray-200 bg-gray-50 px-3 py-2 text-[11px] text-slate-500">
        These packages aren&apos;t available any more.
      </div>
    );
  }
  const shown = expanded ? products : products.slice(0, LIST_PREVIEW);
  return (
    <div>
      {shown.map((p) => <SharedProductCard key={p.id} product={p} />)}
      {products.length > LIST_PREVIEW && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="mt-2 text-[11px] font-bold text-brand-600 hover:underline"
        >
          {expanded ? "Show fewer" : `Show all ${products.length} packages`}
        </button>
      )}
    </div>
  );
}

/** Message text with any http(s) link made clickable - the AI sometimes
 * points at a destination's full listing page. */
function LinkedText({ text }: { text: string }) {
  const parts = text.split(/(https?:\/\/[^\s)]+)/g);
  return (
    <p className="text-xs text-slate-700 whitespace-pre-wrap break-words">
      {parts.map((part, i) =>
        /^https?:\/\//.test(part) ? (
          <a key={i} href={part} target="_blank" rel="noopener noreferrer" className="text-brand-600 underline break-all">
            {part}
          </a>
        ) : (
          <React.Fragment key={i}>{part}</React.Fragment>
        ),
      )}
    </p>
  );
}

/** The conversation, shown identically to the customer and to staff. */
export function Thread({ messages }: { messages: any[] }) {
  return (
    <div className="space-y-4">
      {messages.map((m) => {
        // FR-C507: an AI message sits on the "support side" of the
        // conversation (same side as staff, never the viewer's own side -
        // it is never "me") but is never styled identically to a human
        // staff reply (Rules.md's trust/disclosure rule) - a distinct
        // bubble colour and an explicit "AI" badge, not just a different
        // author string.
        const isAi = m.sender_type === "AI";
        const supportSide = m.is_staff || isAi;
        return (
        <div key={m.id} className={`flex items-end gap-2 ${supportSide ? "justify-start" : "justify-end flex-row-reverse"}`}>
          <Avatar name={m.author} url={m.author_avatar_url} />
          <div className={`${m.message_type === "PRODUCT_LIST" ? "w-full max-w-[92%]" : "max-w-[80%]"} rounded-2xl px-4 py-3 border ${
            isAi ? "bg-violet-50 border-violet-200" : m.is_staff ? "bg-white border-gray-200" : "bg-brand-50 border-brand-200"
          }`}>
            <div className="flex items-center gap-2 mb-1">
              <span className="text-[11px] font-bold text-slate-900">{m.author}</span>
              {isAi && (
                <span className="text-[9px] font-bold uppercase tracking-wide text-violet-700 bg-violet-100 rounded px-1.5 py-0.5">
                  AI
                </span>
              )}
              <span className="text-[10px] text-slate-400">{formatDateTime(m.created_at)}</span>
            </div>
            {m.body && m.body !== "(attachment only)" && (
              <LinkedText text={m.body} />
            )}
            {m.message_type === "ORDER_SHARE" && <SharedOrderCard order={m.shared_order} />}
            {m.message_type === "PRODUCT_SHARE" && <SharedProductCard product={m.shared_product} />}
            {m.message_type === "PRODUCT_LIST" && <SharedProductList products={m.shared_products} />}
            {m.attachments?.length > 0 && (
              <div className="flex flex-wrap gap-1.5 mt-2">
                {m.attachments.map((a: any) => <AttachmentChip key={a.id} attachment={a} />)}
              </div>
            )}
          </div>
        </div>
        );
      })}
    </div>
  );
}

// FR-C204: dots a screen reader doesn't need twice (the aria-live
// announcement already covers it) - aria-hidden here, purely visual.
export function TypingDots() {
  return (
    <span className="inline-flex items-center gap-1" aria-hidden="true">
      <span className="w-1.5 h-1.5 rounded-full bg-slate-400 animate-bounce [animation-delay:-0.3s]" />
      <span className="w-1.5 h-1.5 rounded-full bg-slate-400 animate-bounce [animation-delay:-0.15s]" />
      <span className="w-1.5 h-1.5 rounded-full bg-slate-400 animate-bounce" />
    </span>
  );
}

const TYPING_SEND_THROTTLE_MS = 2_000;

/** Reply box with attachments, shared by both sides. */
export function ReplyBox({
  onSend, disabled, placeholder = "Write a reply…", sending, onTyping,
}: {
  onSend: (body: string, files: File[]) => Promise<void>;
  disabled?: boolean;
  placeholder?: string;
  sending?: boolean;
  /** FR-C204: called at most once every ~2s while the user is actively
   * typing - never a DB write, a pure WS broadcast (Rules.md), so this
   * throttle exists purely to avoid spamming the socket, not to protect
   * any backend write path. */
  onTyping?: () => void;
}) {
  const [body, setBody] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const lastTypingSentRef = React.useRef(0);

  const handleBodyChange = (value: string) => {
    setBody(value);
    if (!onTyping) return;
    const now = Date.now();
    if (now - lastTypingSentRef.current >= TYPING_SEND_THROTTLE_MS) {
      lastTypingSentRef.current = now;
      onTyping();
    }
  };

  const send = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!body.trim() && files.length === 0) return;
    await onSend(body, files);
    setBody("");
    setFiles([]);
  };

  if (disabled) {
    return (
      <p className="text-xs text-slate-500 rounded-xl border border-gray-200 bg-gray-50 px-4 py-3">
        This ticket is closed. Open a new one if you need more help.
      </p>
    );
  }

  return (
    <form onSubmit={send} className="space-y-2">
      <textarea
        rows={3}
        value={body}
        maxLength={5000}
        onChange={(e) => handleBodyChange(e.target.value)}
        placeholder={placeholder}
        className="w-full bg-white border border-gray-300 rounded-xl px-3 py-2 text-xs text-slate-900"
      />
      {files.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {files.map((f, i) => (
            <span key={i} className="inline-flex items-center gap-1.5 rounded-lg bg-gray-100 border border-gray-200 px-2 py-1 text-[11px] text-slate-700">
              <span className="max-w-[160px] truncate">{f.name}</span>
              <button type="button" onClick={() => setFiles(files.filter((_, n) => n !== i))} aria-label={`Remove ${f.name}`}>
                <X className="w-3 h-3 text-slate-400 hover:text-rose-600" />
              </button>
            </span>
          ))}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <label className="inline-flex items-center gap-1.5 cursor-pointer rounded-xl border border-gray-300 bg-white px-3 py-2 text-xs font-semibold text-slate-600 hover:bg-gray-50">
          <Paperclip className="w-3.5 h-3.5" /> Attach
          <input
            type="file"
            multiple
            accept="image/png,image/jpeg,image/webp,image/heic,application/pdf,text/plain"
            className="hidden"
            onChange={(e) => setFiles([...files, ...Array.from(e.target.files || [])].slice(0, 5))}
          />
        </label>
        <span className="text-[11px] text-slate-400">Up to 5 files, 5MB each</span>
        <button
          type="submit"
          disabled={sending || (!body.trim() && files.length === 0)}
          className="ms-auto inline-flex items-center gap-1.5 bg-brand-600 hover:bg-brand-500 disabled:opacity-50 text-white text-xs font-bold px-4 py-2 rounded-xl"
        >
          <Send className="w-3.5 h-3.5" /> {sending ? "Sending…" : "Send"}
        </button>
      </div>
    </form>
  );
}
