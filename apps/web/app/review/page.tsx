"use client";

import Link from "next/link";
import { FormEvent, useState } from "react";

const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

type Observation = { actual_date: string | null; value: number | null };

type ReviewDraft = {
  snapshot_date: string;
  draft_hash: string;
  status: "draft" | "approved" | "published" | "undone";
  draft: {
    trigger: { execution: string };
    results: Array<{
      artist_name: string;
      answer: string;
      evidence: { artist_id: string; start: Observation; end: Observation };
    }>;
  };
};

function observation(value: Observation) {
  return value.actual_date && value.value !== null
    ? `${value.value.toLocaleString()} listeners on ${value.actual_date} UTC`
    : "No observation";
}

export default function ReviewPage() {
  const [token, setToken] = useState("");
  const [date, setDate] = useState("");
  const [draft, setDraft] = useState<ReviewDraft | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function request<T>(path: string, init?: RequestInit): Promise<T> {
    const response = await fetch(`${API_BASE}/review/digests${path}`, {
      ...init,
      cache: "no-store",
      headers: { Authorization: `Bearer ${token}`, ...init?.headers },
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      throw new Error(typeof body?.detail === "string" ? body.detail : "Review request failed");
    }
    return response.json() as Promise<T>;
  }

  async function load(event: FormEvent) {
    event.preventDefault();
    setDraft(null);
    setError("");
    setBusy(true);
    try {
      setDraft(await request<ReviewDraft>(date ? `?snapshot_date=${date}` : ""));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not load draft");
    } finally {
      setBusy(false);
    }
  }

  async function approve() {
    if (!draft || busy) return;
    setError("");
    setBusy(true);
    try {
      await request(`/${draft.snapshot_date}/approval`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ draft_hash: draft.draft_hash }),
      });
      setDraft({ ...draft, status: "approved" });
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not approve draft");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main>
      <header><Link className="brand" href="/">SIGNAL</Link></header>
      <section className="workspace" aria-labelledby="review-title">
        <h2 id="review-title">Artist growth digest</h2>
        <form className="query-form" onSubmit={load}>
          <label className="source-select">
            Reviewer token
            <input type="password" autoComplete="off" required disabled={busy} value={token}
              onChange={(event) => { setToken(event.target.value); setDraft(null); }} />
          </label>
          <label className="source-select">
            Snapshot date (UTC, optional)
            <input type="date" disabled={busy} value={date}
              onChange={(event) => { setDate(event.target.value); setDraft(null); }} />
          </label>
          <button disabled={busy}>{busy ? "Working…" : "Load draft"}</button>
        </form>
        {error && <p className="error" role="alert">{error}</p>}
        {draft && (
          <article className="answer">
            <div className="answer-head">
              <span>{draft.snapshot_date} UTC · {draft.status}</span>
              <code title={draft.draft_hash}>{draft.draft_hash.slice(0, 12)}</code>
            </div>
            <p>Collection {draft.draft.trigger.execution}</p>
            <ul>
              {draft.draft.results.map(({ artist_name, answer, evidence }) => (
                <li key={evidence.artist_id}>
                  <h4>{artist_name}</h4>
                  <p>{answer}</p>
                  <p>Start · {observation(evidence.start)}</p>
                  <p>End · {observation(evidence.end)}</p>
                </li>
              ))}
            </ul>
            {draft.status === "draft" && (
              <div className="query-form">
                <button type="button" disabled={busy} onClick={approve}>Approve this draft</button>
              </div>
            )}
          </article>
        )}
      </section>
    </main>
  );
}
