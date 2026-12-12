"use client";

import { FormEvent, useEffect, useState } from "react";

const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";

type SearchArtist = {
  external_id: string;
  name: string;
  country: string | null;
  disambiguation: string | null;
  score: number | null;
};

type PersistedArtist = {
  id: string;
  name: string;
  country: string | null;
  external_ids: Record<string, string>;
};

type SimilarArtist = {
  musicbrainz_id: string;
  name: string;
  recording_id: string;
};

type MetricSnapshot = {
  id: string;
  artist_id: string;
  snapshot_date: string;
  source: string;
  listen_count: number | null;
  listener_count: number | null;
};

type TrackedArtist = {
  artist: PersistedArtist;
  status: string;
  real_snapshot_count: number;
  last_real_snapshot: MetricSnapshot | null;
};

type CollectionStatus = {
  workflow_failures?: Array<{
    workflow: string; snapshot_date: string; failure_count: number;
    last_error: string; last_failed_at: string; next_retry_at: string | null;
  }>;
  last_successful_collection: string | null;
  artists: Array<{ artist_id: string; stale: boolean; last_run_error: string | null }>;
};

type QueryResult = {
  run_id: string;
  answer: string;
  supporting_data: {
    metric: string;
    source: string;
    start: { actual_date: string | null; value: number | null };
    end: { actual_date: string | null; value: number | null };
    absolute_change: number | null;
    percentage_change: number | null;
    status: string;
  } | null;
  tools: Array<{ tool: string; duration_ms: number; success: boolean }>;
  source_urls?: string[];
  caveats: string[];
};

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, init);
  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as { detail?: string };
    throw new Error(body.detail ?? `Request failed with status ${response.status}`);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export default function Home() {
  const [search, setSearch] = useState("");
  const [candidates, setCandidates] = useState<SearchArtist[]>([]);
  const [collectionStatus, setCollectionStatus] = useState<CollectionStatus | null>(null);
  const [watchlist, setWatchlist] = useState<TrackedArtist[]>([]);
  const [artist, setArtist] = useState<PersistedArtist | null>(null);
  const [preview, setPreview] = useState<SearchArtist | null>(null);
  const [question, setQuestion] = useState("How much has this artist grown over the last 30 days?");
  const [source, setSource] = useState<"listenbrainz" | "demo">("listenbrainz");
  const [result, setResult] = useState<QueryResult | null>(null);
  const [busy, setBusy] = useState<"search" | "import" | "query" | "refresh" | "refresh-all" | "remove" | "similar" | "add-similar" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [discovery, setDiscovery] = useState<{ seedId: string; suggestions: SimilarArtist[] } | null>(null);
  const [selectedSuggestions, setSelectedSuggestions] = useState<string[]>([]);
  const [discoveryMessage, setDiscoveryMessage] = useState<string | null>(null);
  const seedId = artist?.external_ids.musicbrainz ?? preview?.external_id;
  const suggestions = discovery?.seedId === seedId ? discovery?.suggestions : undefined;

  async function loadWatchlist() {
    const [items, collection] = await Promise.all([
      api<TrackedArtist[]>("/watchlist"),
      api<CollectionStatus>("/metrics/collection-status").catch(() => null),
    ]);
    setWatchlist(items);
    setCollectionStatus(collection);
  }

  useEffect(() => {
    let cancelled = false;
    void api<TrackedArtist[]>("/watchlist").then(
      (items) => { if (!cancelled) setWatchlist(items); },
      (caught: unknown) => {
        if (!cancelled) {
          setError(caught instanceof Error ? caught.message : "Could not load the watchlist");
        }
      },
    );
    void api<CollectionStatus>("/metrics/collection-status").then(
      (collection) => { if (!cancelled) setCollectionStatus(collection); },
      () => { if (!cancelled) setCollectionStatus(null); },
    );
    return () => { cancelled = true; };
  }, []);

  async function submitSearch(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setBusy("search");
    try {
      setCandidates(await api<SearchArtist[]>(`/artists/search?q=${encodeURIComponent(search)}`));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Search failed");
    } finally {
      setBusy(null);
    }
  }

  function selectArtist(candidate: SearchArtist) {
    const tracked = watchlist.find((item) => item.artist.external_ids.musicbrainz === candidate.external_id);
    setArtist(tracked?.artist ?? null);
    setPreview(tracked ? null : candidate);
    setCandidates([]);
    setResult(null);
    setError(null);
    setSource("listenbrainz");
  }

  async function addToWatchlist(candidate: SearchArtist) {
    setError(null);
    setBusy("import");
    try {
      const imported = await api<{ artist: PersistedArtist }>(
        `/artists/import/${candidate.external_id}?include_demo_metrics=${source === "demo"}`,
        { method: "POST" },
      );
      setArtist(imported.artist);
      setPreview(null);
      setCandidates([]);
      setResult(null);
      await loadWatchlist();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Import failed");
    } finally {
      setBusy(null);
    }
  }

  async function findSimilarArtists(id: string) {
    setError(null);
    setDiscoveryMessage(null);
    setBusy("similar");
    try {
      const artists = await api<SimilarArtist[]>(`/artists/${id}/similar`);
      setDiscovery({ seedId: id, suggestions: artists });
      setSelectedSuggestions([]);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not find similar artists");
    } finally {
      setBusy(null);
    }
  }

  async function addSelectedArtists() {
    if (!discovery) return;
    setError(null);
    setDiscoveryMessage(null);
    setBusy("add-similar");
    const added: string[] = [];
    const failed: string[] = [];
    try {
      for (const candidate of discovery.suggestions) {
        if (!selectedSuggestions.includes(candidate.musicbrainz_id)) continue;
        try {
          await api(`/artists/import/${candidate.musicbrainz_id}`, { method: "POST" });
          added.push(candidate.musicbrainz_id);
        } catch {
          failed.push(candidate.name);
        }
      }
      setDiscovery({
        ...discovery,
        suggestions: discovery.suggestions.filter((candidate) => !added.includes(candidate.musicbrainz_id)),
      });
      setSelectedSuggestions((selected) => selected.filter((id) => !added.includes(id)));
      if (added.length) {
        setDiscoveryMessage(`Added ${added.length} ${added.length === 1 ? "artist" : "artists"} to the watchlist.`);
        await loadWatchlist();
      }
      if (failed.length) setError(`Could not add ${failed.join(", ")}. You can retry the selected artists.`);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not reload the watchlist");
    } finally {
      setBusy(null);
    }
  }

  async function refreshArtist(target: PersistedArtist) {
    setError(null);
    setBusy("refresh");
    try {
      await api<MetricSnapshot>(`/artists/${target.id}/metrics/refresh`, { method: "POST" });
      setArtist(target);
      setPreview(null);
      await loadWatchlist();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Metric refresh failed");
    } finally {
      setBusy(null);
    }
  }

  async function refreshAll() {
    setError(null);
    setBusy("refresh-all");
    try {
      const response = await api<{ updated: number; failed: number }>("/metrics/refresh-watchlist", {
        method: "POST",
      });
      await loadWatchlist();
      if (response.failed > 0) setError(`${response.failed} artist refreshes failed; ${response.updated} succeeded.`);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Watchlist refresh failed");
    } finally {
      setBusy(null);
    }
  }

  async function removeFromWatchlist(target: PersistedArtist) {
    setError(null);
    setBusy("remove");
    try {
      await api<void>(`/watchlist/${target.id}`, { method: "DELETE" });
      if (artist?.id === target.id) setArtist(null);
      await loadWatchlist();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not remove artist");
    } finally {
      setBusy(null);
    }
  }

  async function askSignal(event: FormEvent) {
    event.preventDefault();
    if (!artist && !preview) {
      setError("Search for and select an artist first.");
      return;
    }
    setError(null);
    setBusy("query");
    try {
      setResult(
        await api<QueryResult>("/query", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            question,
            ...(artist ? { artist_id: artist.id } : { musicbrainz_id: preview?.external_id }),
            source,
          }),
        }),
      );
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Signal could not answer the question");
    } finally {
      setBusy(null);
    }
  }

  return (
    <main>
      <header>
        <a className="brand" href="#top" aria-label="Signal home">
          <span className="mark" aria-hidden="true"><i /><i /><i /><i /></span>
          SIGNAL
        </a>
        <span className="edition">MUSIC INTELLIGENCE / M2</span>
      </header>

      <section className="hero" id="top">
        <p className="eyebrow">Evidence over instinct</p>
        <h1>Find the signal<br />in the <em>noise.</em></h1>
        <p className="intro">
          Investigate artists and growth with normalized catalog data, deterministic analytics,
          and an agent that shows its work.
        </p>
      </section>

      <section className="workspace" aria-label="Signal investigation workspace">
        <div className="step">
          <span>01</span>
          <div>
            <h2>Choose an artist</h2>
            <p>Search MusicBrainz and persist a normalized catalog record.</p>
          </div>
        </div>
        <form className="search-form" onSubmit={submitSearch}>
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search an electronic music artist"
            minLength={2}
            required
            aria-label="Artist search"
          />
          <button disabled={busy !== null}>{busy === "search" ? "Searching…" : "Search"}</button>
        </form>

        {candidates.length > 0 && (
          <div className="results-list">
            {candidates.map((candidate) => (
              <button key={candidate.external_id} onClick={() => selectArtist(candidate)}>
                <span><strong>{candidate.name}</strong><small>{candidate.disambiguation || "Artist"}</small></span>
                <span>{candidate.country ?? "—"} <b>↗</b></span>
              </button>
            ))}
          </div>
        )}

        {artist && (
          <div className="selected">
            <span className="status-dot" />
            <span><small>Selected artist</small><strong>{artist.name}</strong></span>
            <code>{artist.external_ids.musicbrainz?.slice(0, 8)}…</code>
          </div>
        )}

        {preview && (
          <div className="selected">
            <span><small>Selected artist</small><strong>{preview.name}</strong></span>
            <button type="button" disabled={busy !== null} onClick={() => addToWatchlist(preview)}>
              {busy === "import" ? "Adding…" : "Add to watchlist"}
            </button>
          </div>
        )}

        {seedId && (
          <section className="artist-discovery" aria-label="Artist discovery">
            <button type="button" disabled={busy !== null} onClick={() => findSimilarArtists(seedId)}>
              {busy === "similar" ? "Finding artists…" : "Find similar artists"}
            </button>
            {suggestions && (
              <>
                <p role="status">{discoveryMessage || (suggestions.length
                  ? "Similar artists from ListenBrainz"
                  : "ListenBrainz has no more suggestions for this artist.")}</p>
                {suggestions.length > 0 && (
                  <fieldset disabled={busy !== null}>
                    <legend>Choose artists to follow</legend>
                    <div>
                      <label>
                        <input
                          type="checkbox"
                          checked={selectedSuggestions.length === suggestions.length}
                          onChange={(event) => setSelectedSuggestions(event.currentTarget.checked
                            ? suggestions.map((candidate) => candidate.musicbrainz_id)
                            : [])}
                        />
                        Select all
                      </label>
                    </div>
                    {suggestions.map((candidate) => (
                      <div key={candidate.musicbrainz_id}>
                        <label>
                          <input
                            type="checkbox"
                            checked={selectedSuggestions.includes(candidate.musicbrainz_id)}
                            onChange={(event) => {
                              const checked = event.currentTarget.checked;
                              setSelectedSuggestions((selected) => checked
                                ? [...selected, candidate.musicbrainz_id]
                                : selected.filter((id) => id !== candidate.musicbrainz_id));
                            }}
                          />
                          {candidate.name}
                        </label>
                        <a href={`https://musicbrainz.org/recording/${candidate.recording_id}`} target="_blank" rel="noreferrer" aria-label={`Track details for ${candidate.name}`}>
                          Track details ↗
                        </a>
                      </div>
                    ))}
                    <button type="button" onClick={addSelectedArtists} disabled={!selectedSuggestions.length}>
                      {busy === "add-similar" ? "Adding…" : `Add selected (${selectedSuggestions.length})`}
                    </button>
                  </fieldset>
                )}
              </>
            )}
          </section>
        )}

        <div className="watchlist-head">
          <div>
            <small>Real-data watchlist</small>
            <strong>{watchlist.length} artists</strong>
            <small>
              {collectionStatus?.last_successful_collection
                ? `Last successful daily run ${new Date(collectionStatus.last_successful_collection).toISOString().slice(0, 16).replace("T", " ")} UTC`
                : collectionStatus ? "Awaiting first successful daily run" : "Daily collection status unavailable"}
            </small>
          </div>
          <button type="button" disabled={busy !== null || watchlist.length === 0} onClick={refreshAll}>
            {busy === "refresh-all" ? "Refreshing…" : "Refresh all"}
          </button>
        </div>

        {collectionStatus?.workflow_failures?.map((failure) => (
          <p key={failure.workflow + failure.snapshot_date}>
            <strong>{failure.workflow} · {failure.snapshot_date}</strong><br />
            {failure.failure_count} failed {failure.failure_count === 1 ? "attempt" : "attempts"}.
            {" "}Last error: {failure.last_error} at {new Date(failure.last_failed_at).toUTCString()}.
            {" "}{failure.next_retry_at
              ? `Eligible for retry at ${new Date(failure.next_retry_at).toUTCString()}.`
              : "Automatic retries exhausted."}
          </p>
        ))}

        {watchlist.length > 0 && (
          <div className="watchlist">
            {watchlist.map((item) => {
              const collection = collectionStatus?.artists.find(({ artist_id }) => artist_id === item.artist.id);
              return (
              <article className={artist?.id === item.artist.id ? "active" : ""} key={item.artist.id}>
                <button className="watchlist-select" type="button" onClick={() => { setArtist(item.artist); setPreview(null); setResult(null); }}>
                  <strong>{item.artist.name}</strong>
                  <span>{item.real_snapshot_count} real snapshot{item.real_snapshot_count === 1 ? "" : "s"}</span>
                  <small>{item.last_real_snapshot ? `Last collected ${item.last_real_snapshot.snapshot_date}` : "Not collected yet"}</small>
                  {collection?.stale && <small>Collection overdue</small>}
                  {collection?.last_run_error && <small>Daily refresh failed · {collection.last_run_error}</small>}
                </button>
                <div className="watchlist-actions">
                  <button type="button" disabled={busy !== null} onClick={() => refreshArtist(item.artist)}>Refresh</button>
                  <button type="button" disabled={busy !== null} onClick={() => removeFromWatchlist(item.artist)}>Remove</button>
                </div>
              </article>
              );
            })}
          </div>
        )}

        <div className="rule" />

        <div className="step">
          <span>02</span>
          <div>
            <h2>Ask Signal</h2>
            <p>Ask about an artist’s releases, current ListenBrainz totals, or growth over time.</p>
          </div>
        </div>
        <form className="query-form" onSubmit={askSignal}>
          <label className="source-select">
            Growth data source
            <select value={source} onChange={(event) => setSource(event.target.value as "listenbrainz" | "demo")}>
              <option value="listenbrainz">ListenBrainz · real community data</option>
              <option value="demo">Demo · synthetic history</option>
            </select>
          </label>
          <textarea
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
            aria-label="Question for Signal"
            rows={3}
            required
          />
          <button disabled={busy !== null || (!artist && !preview)}>
            {busy === "query" ? "Investigating…" : "Ask Signal"}<span>→</span>
          </button>
        </form>

        {error && <div className="error" role="alert"><strong>Request failed</strong>{error}</div>}

        {result && (
          <article className="answer">
            <div className="answer-head"><span>Answer</span><code>RUN {result.run_id.slice(0, 8)}</code></div>
            <h3>{result.answer}</h3>
            {result.supporting_data && (
              <div className="metrics">
                <div><small>Start</small><strong>{result.supporting_data.start.value?.toLocaleString() ?? "—"}</strong><span>{result.supporting_data.start.actual_date}</span></div>
                <div><small>End</small><strong>{result.supporting_data.end.value?.toLocaleString() ?? "—"}</strong><span>{result.supporting_data.end.actual_date}</span></div>
                <div className="accent"><small>Growth</small><strong>{result.supporting_data.percentage_change?.toFixed(2) ?? "—"}%</strong><span>{result.supporting_data.metric.replace("_", " ")}</span></div>
              </div>
            )}
            <div className="trace">
              <span>Analysis details</span>
              {result.tools.map((tool) => <code key={tool.tool}>✓ {tool.tool} · {tool.duration_ms}ms</code>)}
            </div>
            {result.source_urls?.map((url) => (
              <p className="caveat" key={url}>
                <a href={url}>{new URL(url).hostname}</a>
              </p>
            ))}
            {result.caveats.map((caveat) => <p className="caveat" key={caveat}>Note: {caveat}</p>)}
          </article>
        )}
      </section>

      <footer><span>Signal / Milestone 2</span><span>MusicBrainz catalog · deterministic metrics</span></footer>
    </main>
  );
}
