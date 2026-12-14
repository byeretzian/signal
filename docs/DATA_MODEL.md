# Data model

Historical metrics and provider independence are first-class concerns. The Milestone 1 schema is
normalized around artists, releases, credits, external identities, and snapshots.

```text
artists 1 ── * artist_external_ids
   │
   ├── 1 ── * artist_metric_snapshots
   ├── 1 ── 0..1 artist_tracking
   │
   └── * ── * releases (through release_artists)
                  │
                  └── 1 ── * release_external_ids
```

## Tables

### `artists`

Internal UUID, canonical display and sort names, optional ISO country code and disambiguation,
supplemental JSON metadata, and timestamps. Provider metadata is non-authoritative and must not
replace fields that need constraints or indexing.

### `artist_external_ids`

Maps an internal artist to `(provider, external_id)`. That pair is globally unique, making repeated
imports idempotent and allowing MusicBrainz, ListenBrainz, Discogs, and other identities to coexist.

### `releases`

Internal UUID, title, optional normalized date, type, status, supplemental metadata, and timestamps.
MusicBrainz partial dates are normalized to the first valid day while the exact source text remains
in metadata so precision is not silently lost.

### `release_artists`

Many-to-many artist credits with a position. This avoids the false assumption that every release has
one artist.

### `release_external_ids`

Provider identity mapping equivalent to the artist table.

### `artist_metric_snapshots`

One record per artist, calendar date, and source. Metrics are nullable because providers expose
different fields. Counts are constrained nonnegative. The initial fields are listener count, listen
count, provider popularity, and release activity.

`(artist_id, snapshot_date, source)` is unique and `(artist_id, snapshot_date)` is indexed for time
range access.

### `artist_tracking`

One optional watchlist record per artist. The row stores tracking status, refresh cadence, and the
last successful refresh time without conflating user intent with the canonical artist catalog.
Importing a MusicBrainz artist adds it to the watchlist idempotently. The migration backfills
existing MusicBrainz artists so locally collected snapshots remain visible after upgrading.

## Metric provenance

The `source` value is mandatory. `demo` identifies synthetic values and is opt-in. Milestone 2 uses
`listenbrainz` for provider-reported cumulative totals and stores the MusicBrainz artist ID plus
metric semantics in metadata. Repeating a refresh on the same day updates the existing unique row;
Signal does not backfill invented daily history.

## Growth definition

For nonzero starting values:

```text
percentage_change = ((end_value - start_value) / start_value) * 100
```

The function returns the actual snapshots used, which may differ by no more than three days from a
requested endpoint. Missing endpoints yield `insufficient_data`. A zero start yields an absolute
change and `undefined_percentage`; Signal never substitutes an arbitrary denominator.


## Daily collection and workflow records

- `collection_runs` stores the latest attempt for each UTC observation date, including the
  execution identifier, completion time, and per-artist snapshot IDs or errors.
- `workflow_runs` uses the workflow name and UTC date as its key. It retains the triggering
  collection inputs, draft and evidence, tool timings, and model and prompt metadata. The active
  claim has a token and expiry. Attempt history records when work started and ended, queue wait,
  measured execution duration, error class, and retry eligibility. Attempts that expired while
  the worker was unreachable carry no measured execution duration.
- `digest_approvals` records the reviewed draft hash, reviewer identity, and time.
- `digest_publications` retains the exact approved payload and publish and undo timestamps
  and actors. Its foreign key requires the matching approval version.
