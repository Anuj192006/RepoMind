# ADR 0003: Ship the tree-sitter chunker as the default

- Status: accepted
- Date: 2026-12-24
- Supersedes: the chunker half of ADR 0001

## Context

ADR 0001 shipped `REPOMIND_CHUNKER=legacy`, because the `ast` chunker reached the
512 MB limit on large uploads. It set a condition for reversing that: `ast` peaking at
or below 442 MiB, previous production's figure, on fastapi then django in a 512 MB
container.

After the chunk slimming in ADR 0002, `ast` + `bm25_only` peaks at 367–368 MiB on that
sequence (three runs) and 328–329 MiB on django alone. That is below the old
`legacy` peak (392–413 MiB on django) and below previous production.

On the eval set, `ast` + `bm25_only` scores 0.756 hit@5 and 0.562 MRR, against 0.523
and 0.416 for `legacy` + `bm25_only`. The live demo is what a reviewer actually
uses.

## Decision

`SHIPPED_CHUNKER` becomes `ast`. `SHIPPED_RETRIEVAL_CONFIG` stays `bm25_only` for the
reasons in ADR 0001: torch does not fit, and the hashing fallback makes `hybrid`
worse.

`ast` degrades without an error. If a grammar fails to load, its files are chunked
by `legacy`. A host where the tree-sitter wheels did not install would therefore claim
`ast` and serve `legacy` quality. `/api/health` now reports `chunker.grammars`, one
boolean per grammar. If the chunker is `ast` and any grammar is missing, `status` is
`degraded`. That makes the fallback visible from outside, which is the only view of
the Render instance available.

## Consequences

- The live demo's expected quality moves from 0.523 to 0.756 hit@5. This holds on the
  eval repos. Those are small (requests, flask, express), so it may not hold on
  django-sized repositories.
- **Less headroom than `legacy`.** The worst measured sequence leaves about 144 MiB
  under the limit, against about 164 MiB for `legacy` after slimming. A repository
  much larger than django can still exhaust it. There is no upload size cap yet, so
  that is a known gap, not a guarantee.
- **The amd64 check happens after the deploy.** The memory figures are from arm64 Docker; Render is amd64 and runs the native Python runtime. After the deploy, `/api/health` must show all four grammars loaded, and Render's memory graph after an upload should be checked against the arm64 figures.
- **Rollback is one environment variable.** Setting `REPOMIND_CHUNKER=legacy` restores the previous behaviour.

## Update, 2026-12-24: amd64 measured

The live figures, measured from `/api/health` (ADR 0005), give a projected worst case of
380–394 MiB on fastapi then django, with a pessimistic bound of 443 MiB. The decision
stands. The headroom to quote for amd64 is about 120 MiB, not 144 MiB. The method and
figures are in DESIGN.md, under "Live amd64 memory, measured".
