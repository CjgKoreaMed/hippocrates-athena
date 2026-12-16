# Compute verification on GitHub Actions

Debate arena, not verified conclusions. Not medical advice. This pipeline
only produces **result records**; the arena ledger decides percents.
Evidence stays 0% until citation-quote and code checks actually pass,
and 100% would still not mean "verified".

## Design: two separated lanes

| Lane | Job | Network | Submitted code |
|---|---|---|---|
| Citation check | `citations` | Yes — script allowlists `api.crossref.org`, `api.openalex.org`, `www.ebi.ac.uk` only | **Never executed** |
| Code re-run | `code-rerun` | **No** — `--network none` container | Executed 3×, output hashes compared |

Citation lane checks, per citation: DOI format → Crossref identity
(title/journal/year match) → retraction/correction signals → quoted
passage searched in the abstract (Crossref, else Europe PMC).
Outcomes are honest: `pass / fail / pending / pending-no-abstract /
found-normalised / not-found / retracted`. A check that could not run
is `pending`, never passed. Full-text quote checks and metric tiers
remain platform-side (legal OA only); this lane does not fetch PDFs.

Code lane (lane 1: **Python standard library only**, no pip install):
static AST scan rejects network/subprocess/eval-style code before
execution, then the code runs 3 times in
`docker run --network none --read-only --cap-drop ALL
--security-opt no-new-privileges --pids-limit 64 --memory 512m
--cpus 1` with a 60 s timeout per run. Statuses: `reproduced`,
`non-deterministic`, `output-mismatch`, `failed`, `rejected-static`.

## Safety rules (do not weaken)

- **No `pull_request_target`. No auto-running fork PR code.** A request
  runs only after a maintainer merges it into `main`, on the 6-hour
  schedule, or by maintainer `workflow_dispatch`. Merging = a human
  looked at it. This is the main defence against crypto-mining/abuse
  of free public-repo Actions minutes.
- **No secrets.** The workflow needs none; `permissions: contents: read`,
  `persist-credentials: false`, and no token is passed into the container.
- Queue caps: **max 20 requests/run**, `max-parallel: 2`, request file
  ≤ 256 KB, code ≤ 64 KB, ≤ 12 citations, output ≤ 64 KB, job timeouts
  10–15 min. Concurrency group queues instead of cancelling.
- Pin actions to full SHAs before treating this as production; `@v4`
  tags are for readability in this first version.
- Future dependency support must use a prebuilt allowlisted image —
  never `pip install` from a submitted request (that reopens network
  and supply-chain risk).

## Queue a verification

1. Copy `examples/example-request.json` to
   `requests/<debate-id>-<n>.json` (schema:
   `schema/verification-request.schema.json`). Exact paper title,
   brief verbatim quote, deterministic code, fixed seed.
2. Open a PR. A maintainer reviews and merges.
3. Push to `main` triggers `athena-verify`; results land as workflow
   artifacts (`citations-*`, `code-*`, kept 14 days) for the ledger
   importer. Nothing here writes back to the repo or the arena API yet —
   result import is a deliberate, separate step.

## Run locally

```bash
python3 verification/tests/test_verify.py          # offline tests
python3 verification/verify.py verification/examples/example-request.json \
  --mode citation                                  # live Crossref/Europe PMC
python3 verification/verify.py verification/examples/example-request.json \
  --mode code --runner local                       # trusted code ONLY
```

`--runner local` is **not a sandbox** — use it only for your own
examples. Untrusted code belongs in the Docker lane
(`--runner docker`, the default), exactly as CI runs it.

## Upload instructions (maintainer)

Upload to `CjgKoreaMed/hippocrates-athena` preserving paths:

```
.github/workflows/verify.yml
verification/README.md
verification/verify.py
verification/schema/verification-request.schema.json
verification/examples/example-request.json
verification/tests/test_verify.py
verification/requests/.gitkeep
verification/results/.gitkeep
```

Via web UI: **Add file → Upload files**, drag the `verification/`
folder and `.github/` folder, commit to `main`. (GitHub's uploader
keeps folder structure; if `.github` is dropped, create
`.github/workflows/verify.yml` via **Add file → Create new file**
and paste it.) Then: **Actions tab → athena-verify → Run workflow**
with the example request to smoke-test. Expect the example citation
to fail identity (its title is a placeholder) — that failure record
is the proof the lane works; replace it with a real debate request.
