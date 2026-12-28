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

## Run locally

Stage 1 runs on your own computer only. Everything the crew writes goes under one folder,
`CREW_DATA_DIR` (default `./data`, git-ignored): briefs, runs, change sets, page snapshots, the fetch
cache, lessons, demoted domains and eval history. Copy or move that folder and the crew's state moves with it.

1. **Install** (Python 3.11–3.13):
   ```powershell
   cd chronos-research-crew
   python -m venv .venv
   .venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
   pip install -e ".[dev]"
   ```
2. **Keys**: `copy .env.example .env` (macOS/Linux: `cp`) and fill in at least one free LLM key
   (Groq, Gemini, OpenRouter or Cerebras) and `SERPER_API_KEY`. Add `GITHUB_TOKEN` only when you
   want approved change sets to open PRs (see [GitHub token](#github-token)).
3. **Check the computer**: `python -m chronos_research doctor` (Python, keys by name only, provider
   reachability, GitHub token scope, free disk and RAM). On a machine with little free RAM, set
   `RESEARCH_PARALLEL=1` in `.env`.
4. **Check the models**: `python -m chronos_research check-llm`
5. **Run the test set**: `python -m chronos_research eval` (accuracy and traps per provider/model).
6. **Open the dashboard**: `python -m chronos_research web` → http://127.0.0.1:8765
7. **Run a brief** from the dashboard (Coverage → click a cell → Start), or from the terminal:
   ```powershell
   python -m chronos_research run briefs/pilot-mesopotamia-750-950.yaml
   ```
   It stops at a pending change set; review and approve it on the Change Sets tab.

Chronos Atlas data is read from a local clone (`CHRONOS_ATLAS_DIR`, default `~/chronos-atlas`) or, if
there is none, from GitHub. Run `git pull` in the clone first so coverage and dedupe use current data.

### Optional: a nightly run with Windows Task Scheduler

`python -m chronos_research nightly` picks the top gap cell, writes a brief and runs it to a pending
change set (it never opens a PR unless `AUTO_PR=true`). To run it every night at 02:30, in PowerShell:

```powershell
$dir = "$HOME\chronos-research-crew"
$action = New-ScheduledTaskAction -Execute "$dir\.venv\Scripts\python.exe" `
  -Argument "-m chronos_research nightly" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -Daily -At 2:30am
$opts = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName "Chronos Research Crew nightly" -Action $action -Trigger $trigger -Settings $opts
```

It runs while you are signed in; `-StartWhenAvailable` catches up after the computer was off.
Progress is in `data/runs/<run_id>/events.jsonl` and on the Agents tab. Test it now with
`Start-ScheduledTask "Chronos Research Crew nightly"`; remove it with
`Unregister-ScheduledTask "Chronos Research Crew nightly"`.

## CLI

| Command | What it does |
|---|---|
| `web` | Dashboard: Coverage, New run, Agents, Change Sets, Conflicts, Settings (EN/AR) |
| `coverage` | Print the gap ranking per cell |
| `brief --region Mesopotamia --period 750–950` | Write a gap-fill brief (also `--question "…"`, `--issue <url>`, `--record figures/<id>`) |
| `run briefs/<id>.yaml` | Run a brief to a pending change set |
| `resume <run_id>` | Continue a stopped run from `data/runs/<run_id>/state.json` |
| `list` | Pending / approved / rejected change sets |
| `approve <id> --by NAME` | Approve and open the PR (`--no-pr` to only approve) |
| `reject <id> --by NAME --reason "…"` | Reject; the reason becomes a lesson (`--record table/id` for one record) |
| `open-pr <id>` | Retry the PR of an approved change set |
| `eval` | Run the test set (below) per provider/model |
| `nightly` | Top gap cell → brief → run → pending |
| `doctor` | Check Python, keys (names only), providers, GitHub token scope, disk and RAM (`--no-llm` to skip model calls) |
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
requests and cost per provider/model, appends to `data/evals/history.jsonl` (shown on Settings) and writes
per-case details to `data/evals/runs/`. Run it whenever a model, prompt or provider changes.

## Learning from rejections

Rejection reasons become short rules in `data/lessons.yaml` (seeded from `knowledge/lessons.yaml`), fed to the Planner, Researchers and
Verifier. Settings shows approval rates per agent, model and source domain, and suggests demoting
low-rate domains; a demotion only happens when you confirm it, and is kept in `data/demoted_domains.yaml`.

## Costs

Default chain: free providers (`LLM_PROVIDERS=groq,gemini,openrouter,cerebras,anthropic,ollama`, paid ones
skipped while the budget is 0). When a provider hits its daily limit mid-run the next one takes over.
`LLM_MAX_RPM` throttles requests. `VERIFIER_PROVIDER` can put your strongest model first for the Verifier
and Resolver. `AGENT_RUN_BUDGET_USD` (default 0) caps paid spend per run. Every fetch and search is cached.

## Later: moving off this computer

Not built yet, by decision (stage 1 is local only). Because all state is in `CREW_DATA_DIR` and no path
is hard-coded, a GitHub Actions worker or a hosted dashboard later mainly needs somewhere to keep that
folder between runs. The dashboard already checks a Cloudflare Access token when `CF_ACCESS_TEAM_DOMAIN`
and `CF_ACCESS_AUD` are set; leave them empty locally.

## GitHub token

Fine-grained token, **only** for `ahmadabuadas2025/Chronos-Atlas`, permissions **Contents: read and write**
and **Pull requests: read and write**. Put it in `.env` as `GITHUB_TOKEN` (never committed). The code that
uses it (`github_pr.py`) refuses deletes, merges, auto-merge, force updates, any ref outside
`refs/heads/agents/research-crew-*` and any PR base other than `main`; `tests/test_no_push.py` checks this.

## Tests

`pytest -q` runs offline with no keys: unit tests for every deterministic check, a dry run of the whole
Flow with fixture pages and scripted agents, the no-push/no-merge guard, provider fallback, AUTO_PR
paths, the data-folder layout, the doctor and token check, and the eval scorer against the trap pages.
