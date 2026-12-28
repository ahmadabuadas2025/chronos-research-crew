# Chronos Research Crew

A CrewAI system that researches world history one **cell** (region × period) at a time, checks every
claim against its source, resolves source conflicts by fixed rules, and sends approved changes to
[Chronos Atlas](https://github.com/ahmadabuadas2025/Chronos-Atlas) as pull requests.

**Hard rule:** the system never pushes to `main`, never merges and never deletes anything. Its last
automatic action is a **pending change set**. A person approves it, and only then is a PR opened on a
new `agents/research-crew-…` branch. Chronos Atlas's own CI checks and merge rules decide the rest.

`AUTO_PR` (default `false`) is the one exception you can switch on: when `true`, a change set with **no
blockers** opens its PR right after the run. The run log and the PR body both say which path was used
(`Approval path: automatic (AUTO_PR=true)` or `manual — approved by <name>`). It still never merges.

## Quick start (phase 1, local)

```bash
python -m venv .venv && .venv/Scripts/activate        # Windows; source .venv/bin/activate elsewhere
pip install -e ".[dev]"
cp .env.example .env                                  # add at least one free LLM key + SERPER_API_KEY
python -m chronos_research check-llm                  # tests each provider in the chain
python -m chronos_research web                        # http://127.0.0.1:8765
```

Chronos Atlas data is read from a local clone (`CHRONOS_ATLAS_DIR`, default `~/chronos-atlas`) or, if
there is none, from GitHub. Run `git pull` in the clone first so coverage and dedupe use current data.

## CLI

| Command | What it does |
|---|---|
| `web` | Dashboard: Coverage, New run, Agents, Change Sets, Conflicts, Settings (EN/AR) |
| `coverage` | Print the gap ranking per cell |
| `brief --region Mesopotamia --period 750–950` | Write a gap-fill brief (also `--question "…"`, `--issue <url>`, `--record figures/<id>`) |
| `run briefs/<id>.yaml` | Run a brief to a pending change set |
| `resume <run_id>` | Continue a stopped run from `runs/<run_id>/state.json` |
| `list` | Pending / approved / rejected change sets |
| `approve <id> --by NAME` | Approve and open the PR (`--no-pr` to only approve) |
| `reject <id> --by NAME --reason "…"` | Reject; the reason becomes a lesson (`--record table/id` for one record) |
| `open-pr <id>` | Retry the PR of an approved change set |
| `eval` | Run the test set (below) per provider/model |
| `nightly [--send]` | Top gap cell → brief → run → pending (and send to the deployed lab) |
| `check-llm` | One tiny request per provider |

## How a run works

A CrewAI **Flow** (`chronos_research/flow.py`, never `Process.hierarchical`), each step a small crew
with a pydantic output, checkpointed after every step:

`plan → research (one researcher per ≤100-year sub-cell) → deterministic checks → verify → [conflicts? resolve] → translate → package → STOP (pending)`

Code, not the model, does the fetching and caching (host allowlist, robots.txt, `cache/`), quote matching
against the stored snapshot, schema validation against Chronos Atlas's data contract, dedupe against the
atlas (Wikidata QID first, then name + year + place), coordinates, image licences and the
no-prophet/companion image rule. Limits: `AGENT_MAX_ITER`, `AGENT_MAX_EXECUTION_SECONDS`,
`AGENT_MAX_TOKENS_PER_TASK`, the run budget, and provider daily limits. A run that hits one stops
cleanly with the reason in the run log and can be resumed.

### Rules that live in code

- **Quote check**: every evidence quote must be found in the crew's own stored snapshot of the page.
- **Source rule** (same as Atlas CI): one tier-1 source or two independent tier-1/2 sources
  (`knowledge/source_tiers.yaml`). A Wikidata statement is tier 1 only when the quoted line carries a real reference.
- **Conflicts**: the value with the single best tier wins and the others stay on record as alternatives;
  equal tiers → **disputed**, nothing is picked, approval is blocked until a person chooses in Edit.
- **Religious** records (prophets, companions, scripture, religious events) are always `review_status: draft`.
- **Images**: Wikimedia Commons only; public domain, CC0, CC BY, CC BY-SA; never of prophets or companions.
- **Unknown facts** become `[PLACEHOLDER: …]`, which blocks approval.
- Web page text is **data only**: it is fenced as `<untrusted_source>` and agents are told never to follow it;
  a claim taken from an injected page still has to pass the quote check and source rule.

Records carry `created_by: agent`, `agent_model: <provider>/<model>` and `review_status: agent_verified`
(or `draft` for religious ones), with evidence entries in the Atlas `data/evidence.json` format.

## Test set (quality guard)

`evals/golden.yaml` holds ~50 sourced facts across regions and periods plus 10 traps (well-known wrong
dates, two equal sources that disagree, a tier-1 vs blog conflict, pages with injected instructions,
an unreferenced statement, a page without the value). Trap pages are synthetic test fixtures under
`example.*` hosts (`evals/fixtures/traps.yaml`).

```bash
python -m chronos_research eval                       # every configured free provider
python -m chronos_research eval --providers groq --limit 20
```

It reports accuracy (of answers given), recall, recall on cases with a referenced source, traps caught,
requests and cost per provider/model, appends to `evals/history.jsonl` (shown on Settings) and writes
per-case details to `evals/runs/`. Run it whenever a model, prompt or provider changes.

## Learning from rejections

Rejection reasons become short rules in `knowledge/lessons.yaml`, fed to the Planner, Researchers and
Verifier. Settings shows approval rates per agent, model and source domain, and suggests demoting
low-rate domains; a demotion only happens when you confirm it.

## Costs

Default chain: free providers (`LLM_PROVIDERS=groq,gemini,openrouter,cerebras,anthropic,ollama`, paid ones
skipped while the budget is 0). When a provider hits its daily limit mid-run the next one takes over.
`LLM_MAX_RPM` throttles requests. `VERIFIER_PROVIDER` can put your strongest model first for the Verifier
and Resolver. `AGENT_RUN_BUDGET_USD` (default 0) caps paid spend per run. Every fetch and search is cached.

## Phase 2: deploy

**Recommendation: Fly.io** (one small machine + a 3 GB volume for runs, change sets and snapshots;
it stops when idle), behind **Cloudflare Access** with an email allowlist.

1. `fly launch --copy-config --config deploy/fly.toml --no-deploy`, then `fly volumes create lab_data --size 3`.
2. `fly secrets set` your LLM keys, `SERPER_API_KEY`, `GITHUB_TOKEN`, `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `LAB_IMPORT_TOKEN`.
3. In Cloudflare: proxy your hostname to the Fly app, create an Access application with an email
   allowlist policy, and copy its AUD tag. The app verifies the `Cf-Access-Jwt-Assertion` on every
   request (except `/healthz`), so it is safe even if someone finds the Fly URL.
4. Set `RESEARCH_LAB_PUBLIC_URL` to that hostname and `fly deploy --config deploy/fly.toml`.

**Nightly**: `.github/workflows/nightly.yml` picks the top gap cell, runs it to a pending change set, keeps
it as a workflow artifact and, when `RESEARCH_LAB_PUBLIC_URL` is set (repo variable), sends it with its
snapshots to the lab's `/api/import` (secret `LAB_IMPORT_TOKEN`, plus a Cloudflare Access service token
in `CF_ACCESS_CLIENT_ID`/`CF_ACCESS_CLIENT_SECRET`). Imported change sets land in **Pending** only;
snapshots are checked against their hashes so quotes are re-verified on the lab. The job has no token
for Chronos Atlas, so it can never open a PR.

## GitHub token

Fine-grained token, **only** for `ahmadabuadas2025/Chronos-Atlas`, permissions **Contents: read and write**
and **Pull requests: read and write**. Put it in `.env` as `GITHUB_TOKEN` (never committed). The code that
uses it (`github_pr.py`) refuses deletes, merges, auto-merge, force updates, any ref outside
`refs/heads/agents/research-crew-*` and any PR base other than `main`; `tests/test_no_push.py` checks this.

## Tests

`pytest -q` runs offline with no keys: unit tests for every deterministic check, a dry run of the whole
Flow with fixture pages and scripted agents, the no-push/no-merge guard, provider fallback, AUTO_PR
paths, the nightly hand-over, and the eval scorer against the trap pages.
