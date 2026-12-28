"""Dashboard: server-rendered HTML in Chronos Atlas's dark/gold style, English and Arabic.

Tabs: Coverage · New run · Agents · Change Sets · Conflicts · Settings.
Runs on 127.0.0.1 by default. Deployed (phase 2), every request must carry a valid Cloudflare
Access token when CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD are set. Approving here does exactly
what the CLI approve does; nothing here merges or writes to main.
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .. import approval, atlas, briefs, events, lessons, settings
from ..package import load as load_cs

STATIC = Path(__file__).parent / "static"
SAFE_ID = re.compile(r"^[A-Za-z0-9_.\-]{1,160}$")
app = FastAPI(title="Chronos Research Lab", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
_threads: dict[str, threading.Thread] = {}

T = {
    "en": {"title": "Chronos Research Lab", "coverage": "Coverage", "new": "New run", "agents": "Agents",
           "changesets": "Change Sets", "conflicts": "Conflicts", "settings": "Settings", "lang": "العربية",
           "start": "Start", "approve": "Approve", "reject": "Reject", "edit": "Edit", "reason": "Reason",
           "name": "Your name", "blockers": "Blockers", "none": "none", "records": "records",
           "click_cell": "Click a cell to create a gap-fill brief. Darker gold = bigger gap.",
           "confirm": "Check the brief, then press Start. Nothing runs before that."},
    "ar": {"title": "مختبر أبحاث أطلس الزمن", "coverage": "التغطية", "new": "تشغيل جديد", "agents": "الوكلاء",
           "changesets": "مجموعات التغيير", "conflicts": "التعارضات", "settings": "الإعدادات", "lang": "English",
           "start": "ابدأ", "approve": "موافقة", "reject": "رفض", "edit": "تعديل", "reason": "السبب",
           "name": "اسمك", "blockers": "موانع الموافقة", "none": "لا شيء", "records": "سجلات",
           "click_cell": "انقر خلية لإنشاء موجز لسد الفجوة. الذهبي الأغمق = فجوة أكبر.",
           "confirm": "راجع الموجز ثم اضغط ابدأ. لا يبدأ شيء قبل ذلك."},
}


# ---------------------------------------------------------------- access control (phase 2)

@lru_cache(maxsize=1)
def _jwks():
    import jwt
    team = os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip()
    return jwt.PyJWKClient(f"https://{team}/cdn-cgi/access/certs")


@app.middleware("http")
async def access_and_cache(request: Request, call_next):
    team, aud = os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip(), os.getenv("CF_ACCESS_AUD", "").strip()
    if team and aud and request.url.path != "/healthz":
        import jwt
        token = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
        try:
            key = _jwks().get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=aud, issuer=f"https://{team}")
            request.state.user = claims.get("email") or "admin"
        except Exception:  # noqa: BLE001
            return HTMLResponse("Forbidden: sign in through Cloudflare Access.", status_code=403)
    else:
        request.state.user = ""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    return response


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.post("/api/import")
async def api_import(request: Request) -> JSONResponse:
    """Receive a pending change set from the nightly runner. It lands in Pending only: a person still approves."""
    import hmac
    from ..package import import_bundle
    want = os.getenv("LAB_IMPORT_TOKEN", "")
    got = request.headers.get("X-Lab-Token", "")
    if not want or not hmac.compare_digest(want, got):
        raise HTTPException(403, "bad or missing X-Lab-Token")
    try:
        folder = import_bundle(await request.json())
    except (ValueError, KeyError) as exc:
        raise HTTPException(400, str(exc)[:300])
    return JSONResponse({"ok": True, "changeset_id": folder.name, "status": "pending"})


# ---------------------------------------------------------------- helpers

def e(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _safe(x: str) -> str:
    if not SAFE_ID.match(x or ""):
        raise HTTPException(400, "Bad id")
    return x


def page(tab: str, body: str, lang: str = "en", refresh: bool = False) -> HTMLResponse:
    t = T[lang]
    tabs = "".join(f'<a class="tab{" on" if k == tab else ""}" href="/{k}?lang={lang}">{t[k]}</a>'
                   for k in ("coverage", "new", "agents", "changesets", "conflicts", "settings"))
    other = "ar" if lang == "en" else "en"
    return HTMLResponse(f"""<!doctype html><html lang="{lang}" dir="{'rtl' if lang == 'ar' else 'ltr'}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t['title']}</title><link rel="stylesheet" href="/static/app.css"></head><body>
<header><h1>{t['title']}</h1><nav>{tabs}</nav><a class="lang" href="/{tab}?lang={other}">{t['lang']}</a></header>
<main>{body}</main><script src="/static/app.js"></script></body></html>""")


def _lang(request: Request) -> str:
    return "ar" if request.query_params.get("lang") == "ar" else "en"


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/coverage")


# ---------------------------------------------------------------- Coverage

@app.get("/coverage", response_class=HTMLResponse)
def coverage_tab(request: Request):
    lang = _lang(request)
    c = atlas.coverage()
    cells = {(x["region"], x["period"]): x for x in c["cells"]}
    mx = max((x["gap"] for x in c["cells"]), default=1) or 1
    reg_ar = {r["name"]: r.get("ar", r["name"]) for r in atlas.regions()}
    head = "".join(f"<th class='p'>{e(p)}</th>" for p in c["periods"])
    rows = []
    for r in c["regions"]:
        tds = []
        for p in c["periods"]:
            x = cells[(r, p)]
            n = x["counts"]
            a = round(0.08 + 0.85 * x["gap"] / mx, 2)
            tip = (f"{r} × {p} · rank {x['rank']} · events {n['events']}, figures {n['figures']}, documents "
                   f"{n['documents']}, images {n['images']}, borders {n['border_snapshots']}")
            tds.append(f"<td><form method='post' action='/brief/cell?lang={lang}'><input type='hidden' name='region' value='{e(r)}'>"
                       f"<input type='hidden' name='period' value='{e(p)}'><button class='cell' style='--a:{a}' title='{e(tip)}'>"
                       f"{n['events'] + n['figures'] + n['documents']}</button></form></td>")
        rows.append(f"<tr><th>{e(reg_ar[r] if lang == 'ar' else r)}</th>{''.join(tds)}</tr>")
    top = "".join(f"<li>{e(x['region'])} × {e(x['period'])} — gap {x['gap']}</li>" for x in c["cells"][:8])
    body = (f"<p class='muted'>{T[lang]['click_cell']} (atlas read from {e(c['source'])}; the number = events + figures + documents)</p>"
            f"<div class='scroll'><table class='heat'><tr><th></th>{head}</tr>{''.join(rows)}</table></div>"
            f"<h3>Top gaps</h3><ol>{top}</ol>")
    return page("coverage", body, lang)


@app.post("/brief/cell")
def brief_cell(request: Request, region: str = Form(...), period: str = Form(...)):
    b = briefs.from_cell(region, period)
    briefs.save(b)
    return RedirectResponse(f"/new?brief={quote(b.id)}&lang={_lang(request)}", status_code=303)


# ---------------------------------------------------------------- New run

def _brief_form(b, lang: str) -> str:
    y = briefs.yaml.safe_dump(b.model_dump(mode="json", exclude_none=True), allow_unicode=True, sort_keys=False)
    return (f"<div class='card'><h3>Brief {e(b.id)}</h3><p class='muted'>{T[lang]['confirm']}</p>"
            f"<form method='post' action='/run?lang={lang}'><textarea name='brief_yaml' rows='18'>{e(y)}</textarea>"
            f"<button class='gold'>{T[lang]['start']}</button></form></div>")


@app.get("/new", response_class=HTMLResponse)
def new_tab(request: Request, brief: str = "", problems: str = ""):
    lang = _lang(request)
    regions = "".join(f"<option>{e(r['name'])}</option>" for r in atlas.regions())
    form = (f"<div class='grid2'><div class='card'><h3>Research brief</h3><form method='post' action='/brief/form?lang={lang}'>"
            f"<label>Mode <select name='mode'><option>gap-fill</option><option>deep-dive</option></select></label>"
            f"<label>Region <select name='region'>{regions}</select></label>"
            f"<label>Period <input name='period' value='750–950'></label>"
            f"<label>Focus <select name='focus'><option>all</option><option>islamic</option><option>prophets</option></select></label>"
            f"<label>Want <input name='want' value='events, figures, cities, documents, images'></label>"
            f"<label>Max records <input name='max_records' type='number' value='50' min='1' max='50'></label>"
            f"<label>Budget USD (0 = free only) <input name='budget_usd' type='number' step='0.01' value='0'></label>"
            f"<label>Prefer sources <input name='sources_prefer' value='wikidata, iranica, openiti, pleiades'></label>"
            f"<label>Exclude sources <input name='sources_exclude' value=''></label>"
            f"<button>Prepare brief</button></form></div>"
            f"<div class='card'><h3>Ask a question</h3><form method='post' action='/brief/question?lang={lang}'>"
            f"<textarea name='question' rows='4' placeholder='Add the scholars of Baghdad 800–900'></textarea>"
            f"<button>Turn into a brief</button></form>"
            f"<h3>Verify-fix</h3><form method='post' action='/brief/fix?lang={lang}'>"
            f"<input name='target' placeholder='figures/al-mansur  or  https://github.com/…/issues/12'>"
            f"<button>Re-check these records</button></form></div></div>")
    shown = ""
    if problems:
        shown += f"<p class='warn'>{e(problems)}</p>"
    if brief:
        try:
            shown += _brief_form(briefs.load(_safe(brief)), lang)
        except FileNotFoundError:
            shown += "<p class='warn'>Brief not found.</p>"
    return page("new", shown + form, lang)


@app.post("/brief/form")
def brief_form(request: Request, mode: str = Form("gap-fill"), region: str = Form(...), period: str = Form(...),
               focus: str = Form("all"), want: str = Form(""), max_records: int = Form(50), budget_usd: float = Form(0),
               sources_prefer: str = Form(""), sources_exclude: str = Form("")):
    split = lambda s: [x.strip() for x in s.split(",") if x.strip()]  # noqa: E731
    try:
        b = briefs.from_cell(region, period, mode=mode, focus=focus, want=split(want) or None, max_records=max_records,
                             budget_usd=budget_usd, sources_prefer=split(sources_prefer) or None,
                             sources_exclude=split(sources_exclude), origin="form")
    except Exception as ex:  # noqa: BLE001
        return RedirectResponse(f"/new?{urlencode({'problems': str(ex)[:300], 'lang': _lang(request)})}", status_code=303)
    briefs.save(b)
    return RedirectResponse(f"/new?brief={quote(b.id)}&lang={_lang(request)}", status_code=303)


@app.post("/brief/question")
def brief_question(request: Request, question: str = Form(...)):
    b, problems = briefs.from_question(question)
    if b is None:
        return RedirectResponse(f"/new?{urlencode({'problems': '; '.join(problems), 'lang': _lang(request)})}", status_code=303)
    briefs.save(b)
    q = {"brief": b.id, "lang": _lang(request)}
    if problems:
        q["problems"] = "; ".join(problems)
    return RedirectResponse(f"/new?{urlencode(q)}", status_code=303)


@app.post("/brief/fix")
def brief_fix(request: Request, target: str = Form(...)):
    try:
        b = briefs.from_issue(target) if target.startswith("https://") else briefs.from_records(target.split())
    except Exception as ex:  # noqa: BLE001
        return RedirectResponse(f"/new?{urlencode({'problems': str(ex)[:300], 'lang': _lang(request)})}", status_code=303)
    briefs.save(b)
    return RedirectResponse(f"/new?brief={quote(b.id)}&lang={_lang(request)}", status_code=303)


@app.post("/run")
def start_run(request: Request, brief_yaml: str = Form(...)):
    """Only the Start button begins a run."""
    from ..flow import run_brief
    from ..schemas import ResearchBrief
    try:
        b = ResearchBrief.model_validate(briefs.yaml.safe_load(brief_yaml))
    except Exception as ex:  # noqa: BLE001
        return RedirectResponse(f"/new?{urlencode({'problems': str(ex)[:300], 'lang': _lang(request)})}", status_code=303)
    briefs.save(b)
    run = events.RunLog("research", label=b.cell)

    def work():
        try:
            run_brief(b, run)
        except Exception:  # noqa: BLE001 - logged in the run's events
            pass
    th = threading.Thread(target=work, daemon=True)
    _threads[run.run_id] = th
    th.start()
    return RedirectResponse(f"/agents?run={run.run_id}&lang={_lang(request)}", status_code=303)


# ---------------------------------------------------------------- Agents (live)

@app.get("/agents", response_class=HTMLResponse)
def agents_tab(request: Request, run: str = ""):
    lang = _lang(request)
    runs = events.list_runs()
    run = run or (runs[0]["run_id"] if runs else "")
    items = "".join(f"<li><a href='/agents?run={e(r['run_id'])}&lang={lang}'>{e(r['run_id'])}</a> "
                    f"<span class='badge {e(r['status'])}'>{e(r['status'])}</span> {e(r.get('label', ''))}</li>" for r in runs)
    resume = ""
    st = settings.RUNS / run / "state.json" if run else None
    if st and st.exists():
        s = json.loads(st.read_text(encoding="utf-8"))
        led = s.get("ledger") or {}
        rows = "".join(f"<tr><td>{e(k)}</td><td>{v['requests']}</td><td>{v['prompt_tokens'] + v['completion_tokens']}</td>"
                       f"<td>${v['cost_usd']:.4f}</td></tr>" for k, v in (led.get("by_model") or {}).items())
        resume = (f"<div class='card'><b>Steps done:</b> {e(', '.join(s.get('done', [])))} · status {e(s.get('status'))} · "
                  f"cost ${led.get('cost_usd', 0):.4f}<table><tr><th>Provider/model</th><th>Requests</th><th>Tokens</th>"
                  f"<th>Cost</th></tr>{rows}</table>"
                  + (f"<form method='post' action='/resume?lang={lang}'><input type='hidden' name='run_id' value='{e(run)}'>"
                     f"<button>Resume</button></form>" if s.get("status") == "error" else "") + "</div>")
    body = (f"<div class='grid2'><div><h3>Runs</h3><ul class='runs'>{items or '<li>none yet</li>'}</ul></div>"
            f"<div><h3>{e(run)}</h3>{resume}<div id='events' data-run='{e(run)}' class='events'></div></div></div>")
    return page("agents", body, lang)


@app.get("/api/events/{run_id}")
def api_events(run_id: str, after: int = 0) -> JSONResponse:
    return JSONResponse(events.read_events(_safe(run_id), after))


@app.post("/resume")
def resume_run(request: Request, run_id: str = Form(...)):
    from ..flow import resume
    _safe(run_id)
    th = threading.Thread(target=lambda: _quiet(resume, run_id), daemon=True)
    th.start()
    return RedirectResponse(f"/agents?run={run_id}&lang={_lang(request)}", status_code=303)


def _quiet(fn, *a):
    try:
        fn(*a)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- Change Sets

def _rec_name(r: dict) -> str:
    v = r.get("name") or r.get("title") or r.get("alt") or {}
    return v.get("en", "") + (f" · <span dir='rtl'>{e(v.get('ar'))}</span>" if v.get("ar") else "")


@app.get("/changesets", response_class=HTMLResponse)
def changesets_tab(request: Request, id: str = "", msg: str = ""):
    lang = _lang(request)
    t = T[lang]
    lists = ""
    for status in ("pending", "approved", "rejected"):
        rows = approval.list_changesets(status)
        lists += (f"<h3>{status.capitalize()} ({len(rows)})</h3><ul>" + "".join(
            f"<li><a href='/changesets?id={e(r['id'])}&lang={lang}'>{e(r['cell'])}</a> · {r['records']} {t['records']} · "
            f"{r['blockers']} blockers · risk {r['risk']}" + (f" · <a href='{e(r['pr_url'])}'>PR</a>" if r.get("pr_url") else "")
            + "</li>" for r in rows) + "</ul>")
    detail = ""
    if id:
        status, folder = approval.find(_safe(id))
        cs = load_cs(folder)
        blockers = approval.approval_blockers(folder) if status == "pending" else cs.blockers
        recs = []
        for c in cs.changes:
            ev = "".join(f"<li><b>{e(x['field'])} = {e(x['value'])}</b> ({e(x['verdict'])}, {e(x['certainty'])})"
                         + "".join(f"<div class='src'><a href='{e(s['url'])}' rel='noreferrer'>{e(s['source_id'])}</a> "
                                   f"“{e(s['quote'][:400])}”" + (f" · <a href='{e(s['archive_url'])}'>archive</a>" if s.get('archive_url') else "")
                                   + "</div>" for s in x["sources"])
                         + (f"<div class='muted'>conflict: {e(x['conflict']['note'])}</div>" if x.get("conflict") else "")
                         + "</li>" for x in c.evidence)
            verd = "".join(f"<li class='muted'>{e(v.get('field', ''))}: {e(v.get('verdict', ''))} — {e(v.get('note', ''))} "
                           f"({e(v.get('model', ''))})</li>" for v in c.verdicts)
            disp = ""
            for d in c.disputed:
                if d.get("status") == "disputed" and status == "pending":
                    opts = "".join(f"<option>{e(v['value'])}</option>" for v in d["values"])
                    disp += (f"<form method='post' action='/changesets/{e(cs.id)}/edit?lang={lang}' class='inline'>"
                             f"<input type='hidden' name='table' value='{e(c.table)}'><input type='hidden' name='record_id' value='{e(c.record['id'])}'>"
                             f"<input type='hidden' name='field' value='{e(d['field'])}'>Disputed {e(d['field'])}: "
                             + "; ".join(f"{e(v['value'])} ({e(', '.join(v['urls'][:2]))}, tier {v['best_tier']})" for v in d["values"])
                             + f" <select name='value'>{opts}</select><input name='by' placeholder='{t['name']}' required>"
                             f"<button>Choose</button></form>")
                else:
                    disp += f"<div class='muted'>Alternatives for {e(d['field'])}: " + "; ".join(
                        f"{e(v['value'])} (tier {v['best_tier']})" for v in d["values"]) + f" → {e(d.get('chosen'))}</div>"
            img = f"<img src='{e(c.record['thumb_url'])}' alt='' loading='lazy'>" if c.table == "images" else ""
            before = ""
            if c.before:
                diff = [k for k in c.record if c.record.get(k) != c.before.get(k) and k != "updated_at"]
                before = "<div class='diff'>" + "".join(
                    f"<div>{e(k)}: <del>{e(json.dumps(c.before.get(k), ensure_ascii=False))}</del> → "
                    f"<ins>{e(json.dumps(c.record.get(k), ensure_ascii=False))}</ins></div>" for k in diff) + "</div>"
            actions = ""
            if status == "pending" and c.table != "sources":
                actions = (f"<details><summary>{t['edit']} / {t['reject']}</summary>"
                           f"<form method='post' action='/changesets/{e(cs.id)}/patch?lang={lang}'>"
                           f"<input type='hidden' name='table' value='{e(c.table)}'><input type='hidden' name='record_id' value='{e(c.record['id'])}'>"
                           f"<textarea name='patch' rows='3'>{e(json.dumps({k: c.record[k] for k in ('name', 'title', 'summary', 'alt') if k in c.record}, ensure_ascii=False))}</textarea>"
                           f"<input name='by' placeholder='{t['name']}' required><button>{t['edit']}</button></form>"
                           f"<form method='post' action='/changesets/{e(cs.id)}/reject?lang={lang}'>"
                           f"<input type='hidden' name='record' value='{e(c.table)}/{e(c.record['id'])}'>"
                           f"<input name='reason' placeholder='{t['reason']}' required><input name='by' placeholder='{t['name']}' required>"
                           f"<button class='danger'>{t['reject']} record</button></form></details>")
            recs.append(f"<div class='rec'><h4>{e(c.op)} {e(c.table)}/{e(c.record['id'])}: {_rec_name(c.record)}</h4>"
                        f"<div class='muted'>{e(c.record.get('review_status'))} · certainty {e(c.record.get('certainty'))} · "
                        f"{e(c.record.get('agent_model'))}</div>{img}{before}<ul>{ev}{verd}</ul>{disp}"
                        + "".join(f"<div class='warn'>{e(b)}</div>" for b in c.blockers) + actions + "</div>")
        held = "".join(f"<li>{e(h['table'])}/{e(h['id'])} ({e(h.get('name'))}): {e('; '.join(h['reasons']))}</li>" for h in cs.held_back)
        conf = "".join(f"<li>{e(x.subject)} / {e(x.field)}: " + "; ".join(f"{e(v.value)} (tier {v.best_tier})" for v in x.values)
                       + f" → {e(x.chosen or 'disputed')} {e(x.rationale)}</li>" for x in cs.conflicts)
        buttons = ""
        if status == "pending":
            buttons = (f"<div class='card'><form method='post' action='/changesets/{e(cs.id)}/approve?lang={lang}' class='inline'>"
                       f"<input name='by' placeholder='{t['name']}' required><input name='note' placeholder='note'>"
                       f"<button class='gold' {'disabled' if blockers else ''}>{t['approve']}</button></form>"
                       f"<form method='post' action='/changesets/{e(cs.id)}/reject?lang={lang}' class='inline'>"
                       f"<input name='reason' placeholder='{t['reason']}' required><input name='by' placeholder='{t['name']}' required>"
                       f"<button class='danger'>{t['reject']}</button></form></div>")
        detail = (f"<h2>{e(cs.cell)} <small>{e(cs.id)}</small></h2>"
                  + (f"<p class='ok'>{e(msg)}</p>" if msg else "")
                  + f"<p>{e(cs.summary)}</p><p class='muted'>risk {cs.risk_score}/100 · cost ${cs.cost_usd:.4f} · "
                  f"models: {e(', '.join(cs.providers_used))} · status {status}</p>{buttons}"
                  f"<h3>{t['blockers']} ({len(blockers)})</h3><ul>" + ("".join(f"<li class='warn'>{e(b)}</li>" for b in blockers[:80]) or f"<li>{t['none']}</li>")
                  + f"</ul><h3>Records</h3>{''.join(recs)}<h3>Conflicts</h3><ul>{conf or '<li>none</li>'}</ul>"
                  f"<h3>Held back by the checks ({len(cs.held_back)})</h3><ul>{held or '<li>none</li>'}</ul>")
    return page("changesets", f"<div class='grid2 wide'><div>{lists}</div><div>{detail}</div></div>", lang)


def _back(cs_id: str, request: Request, msg: str) -> RedirectResponse:
    return RedirectResponse(f"/changesets?{urlencode({'id': cs_id, 'msg': msg, 'lang': _lang(request)})}", status_code=303)


@app.post("/changesets/{cs_id}/approve")
def cs_approve(cs_id: str, request: Request, by: str = Form(...), note: str = Form("")):
    try:
        res = approval.approve(_safe(cs_id), by=request.state.user or by, note=note, path="manual")
    except approval.ApprovalError as ex:
        return _back(cs_id, request, "Not approved: " + "; ".join(ex.reasons[:5]))
    msg = f"Approved. PR: {res['pr_url']}" if res.get("pr_url") else f"Approved. PR not opened: {res.get('pr_error')}"
    return _back(cs_id, request, msg)


@app.post("/changesets/{cs_id}/reject")
def cs_reject(cs_id: str, request: Request, by: str = Form(...), reason: str = Form(...), record: str = Form("")):
    try:
        res = approval.reject(_safe(cs_id), by=request.state.user or by, reason=reason, record=record or None)
    except approval.ApprovalError as ex:
        return _back(cs_id, request, str(ex))
    return _back(cs_id, request, "Rejected." + (f" Lesson saved: {res['lesson']['rule']}" if res.get("lesson") else ""))


@app.post("/changesets/{cs_id}/patch")
def cs_patch(cs_id: str, request: Request, table: str = Form(...), record_id: str = Form(...), patch: str = Form(...),
             by: str = Form(...)):
    try:
        approval.edit(_safe(cs_id), request.state.user or by, table, record_id, patch=json.loads(patch))
    except (approval.ApprovalError, json.JSONDecodeError) as ex:
        return _back(cs_id, request, f"Not saved: {ex}")
    return _back(cs_id, request, "Saved. The checks run again at approval.")


@app.post("/changesets/{cs_id}/edit")
def cs_resolve(cs_id: str, request: Request, table: str = Form(...), record_id: str = Form(...), field: str = Form(...),
               value: str = Form(...), by: str = Form(...)):
    try:
        approval.edit(_safe(cs_id), request.state.user or by, table, record_id, resolve={"field": field, "value": value})
    except approval.ApprovalError as ex:
        return _back(cs_id, request, str(ex))
    return _back(cs_id, request, f"{field} set to {value}.")


# ---------------------------------------------------------------- Conflicts

@app.get("/conflicts", response_class=HTMLResponse)
def conflicts_tab(request: Request):
    lang = _lang(request)
    rows = []
    for status in ("pending", "approved", "rejected"):
        for meta in approval.list_changesets(status):
            _, folder = approval.find(meta["id"])
            cs = load_cs(folder)
            for x in cs.conflicts:
                rows.append(f"<tr><td><a href='/changesets?id={e(cs.id)}&lang={lang}'>{e(cs.cell)}</a></td><td>{e(x.subject)}</td>"
                            f"<td>{e(x.field)}</td><td>" + "<br>".join(f"{e(v.value)} (tier {v.best_tier}) {e(', '.join(v.urls[:2]))}" for v in x.values)
                            + f"</td><td>{e(x.chosen or 'disputed')}</td><td>{e(x.resolved_by or '—')}</td><td>{e(x.rationale)}</td></tr>")
    body = ("<table><tr><th>Change set</th><th>Subject</th><th>Field</th><th>Values</th><th>Chosen</th><th>Resolved by</th>"
            f"<th>Rationale</th></tr>{''.join(rows) or '<tr><td colspan=7>No conflicts yet.</td></tr>'}</table>")
    return page("conflicts", body, lang)


# ---------------------------------------------------------------- Settings

@app.get("/settings", response_class=HTMLResponse)
def settings_tab(request: Request, check: int = 0):
    lang = _lang(request)
    chain = settings.llm_candidates(budget_usd=1.0)
    status = {}
    if check:
        from ..llm import check_providers
        status = {r["provider"]: r for r in check_providers()}
    used = _usage_today()
    rows = "".join(f"<tr><td>{e(c['provider'])}</td><td>{e(c['model'])}</td><td>{'paid' if settings.is_paid(c) else 'free'}</td>"
                   f"<td>{e(status.get(c['provider'], {}).get('message', '—'))}</td><td>{used.get(c['provider'], 0)}</td>"
                   f"<td>{e(QUOTA.get(c['provider'], '?'))}</td></tr>" for c in chain)
    hist = []
    hp = settings.EVALS / "history.jsonl"
    if hp.exists():
        for line in hp.read_text(encoding="utf-8").splitlines()[-30:]:
            try:
                h = json.loads(line)
            except json.JSONDecodeError:
                continue
            acc = "-" if h.get("accuracy") is None else f"{h['accuracy']:.0%}"
            hist.append(f"<tr><td>{e(h['at'][:16])}</td><td>{e(h['model'])}</td><td>{h['cases']}</td><td>{acc}</td>"
                        f"<td>{h['recall']:.0%}</td><td>{h['traps_caught']}/{h['traps']}</td><td>${h['cost_usd']:.4f}</td></tr>")
    st = lessons.load_stats()
    sugg = "".join(f"<li>{e(s['suggestion'])} <form method='post' action='/settings/demote?lang={lang}' class='inline'>"
                   f"<input type='hidden' name='domain' value='{e(s['domain'])}'><input name='by' placeholder='name' required>"
                   f"<button>Confirm</button></form></li>" for s in st.get("demotion_suggestions", []))
    rates = "".join(f"<h4>{k}</h4><table>" + "".join(f"<tr><td>{e(r['name'])}</td><td>{r['approved']}✓ {r['rejected']}✗</td>"
                                                     f"<td>{'-' if r['rate'] is None else str(int(r['rate'] * 100)) + '%'}</td></tr>"
                                                     for r in st.get(k, [])) + "</table>" for k in ("agent", "model", "domain"))
    les = "".join(f"<li>{e(l['rule'])} <span class='muted'>({e(', '.join(l.get('applies_to', [])))})</span></li>" for l in lessons.load())
    body = (f"<div class='grid2'><div class='card'><h3>Provider chain</h3><table><tr><th>Provider</th><th>Model</th><th></th>"
            f"<th>check-llm</th><th>Requests today</th><th>Daily free quota</th></tr>{rows}</table>"
            f"<p><a href='/settings?check=1&lang={lang}'>Run check-llm</a> (one tiny request per provider)</p>"
            f"<p>Budget cap AGENT_RUN_BUDGET_USD = ${settings.run_budget_usd():.2f} (0 = free providers only) · "
            f"LLM_MAX_RPM = {settings.max_rpm()} · VERIFIER_PROVIDER = {e(os.getenv('VERIFIER_PROVIDER') or 'chain')} · "
            f"AUTO_PR = {'on' if settings.auto_pr() else 'off'}</p>"
            f"<p>Schedule: nightly GitHub Actions run (.github/workflows/nightly.yml, 02:30 UTC) picks the top gap cell, "
            f"stops at a pending change set and sends it here ({'import on' if os.getenv('LAB_IMPORT_TOKEN') else 'LAB_IMPORT_TOKEN not set: import off'}).</p></div>"
            f"<div class='card'><h3>Eval history</h3><table><tr><th>When</th><th>Model</th><th>Cases</th><th>Accuracy</th>"
            f"<th>Recall</th><th>Traps</th><th>Cost</th></tr>{''.join(hist) or '<tr><td colspan=7>No eval yet</td></tr>'}</table></div></div>"
            f"<div class='grid2'><div class='card'><h3>Approval rates</h3>{rates}<h4>Suggested demotions</h4><ul>{sugg or '<li>none</li>'}</ul></div>"
            f"<div class='card'><h3>Lessons (knowledge/lessons.yaml)</h3><ul>{les}</ul></div></div>")
    return page("settings", body, lang)


QUOTA = {"groq": "~1,000 req / 200k tokens (gpt-oss-120b)", "gemini": "~1,000 req (flash-lite)",
         "openrouter": "~50 req (1,000 after a one-time $10 credit)", "cerebras": "~1M tokens", "anthropic": "paid",
         "ollama": "unlimited (local)"}


def _usage_today() -> dict[str, int]:
    from datetime import date
    out: dict[str, int] = {}
    today = date.today().isoformat()
    if not settings.RUNS.exists():
        return out
    for d in settings.RUNS.iterdir():
        if not d.name.startswith(today.replace("-", "")):
            continue
        for ev in events.read_events(d.name):
            if ev["type"] == "usage":
                p = ev["data"].get("provider")
                out[p] = out.get(p, 0) + int(ev["data"].get("requests") or 0)
    return out


@app.post("/settings/demote")
def demote(request: Request, domain: str = Form(...), by: str = Form(...)):
    lessons.confirm_demotion(domain, request.state.user or by)
    lessons.rebuild_stats()
    return RedirectResponse(f"/settings?lang={_lang(request)}", status_code=303)
