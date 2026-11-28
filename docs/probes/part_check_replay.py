"""Free replay of the part check over stored runs (2026-11-28). See docs/proposals/2026-11-28-part-check.md.
build: every confirmed quote on a question that names an identifier; fetch: each page read again with fetch_source; rule: below."""
# --- build.py ---
import sqlite3,json,glob,re
E="/home/jb/autornd-os/evals/professional/"
Q={}
for f in ["holdout-questions.json","holdout2-questions.json","hard-questions.json","misleading-questions.json","questions.json"]:
    try: d=json.load(open(E+f))
    except Exception: continue
    for q in d["questions"]: Q[q["question"][:80]]=(f.split("-")[0][:8]+":"+q["id"],q)
# an identifier: a token with at least one letter and one digit, 4+ chars, not a year-like or a pure unit
TOK=re.compile(r"(?<![A-Za-z0-9])([A-Za-z]*\d[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*|[A-Za-z]+\d[A-Za-z0-9]*)(?![A-Za-z0-9])")
UNIT=re.compile(r"^\d+(pin|lead|bit|mA|mV|V|W|Hz|kHz|MHz|GHz|nm|mm|cm|m|s|ms|us|ns|h|C|K|kB|MB|GB|st|nd|rd|th|x|g|kg|dB|A|kV|kW|MW)$",re.I)
def idents(req):
    out=set()
    for t in TOK.findall(req):
        if len(t)<4 or UNIT.match(t): continue
        out.add(t)
    return sorted(out)
rows={}
for db in glob.glob("/home/jb/final-runs/**/shard-*.db",recursive=True):
    try:
        c=sqlite3.connect(db); wf={i:r for i,r in c.execute("select id,request from workflows")}
        it=c.execute("select workflow_id,verdict_json from phase_results where phase='sources'").fetchall()
    except Exception: continue
    for wid,vj in it:
        try: v=json.loads(vj)
        except Exception: continue
        req=wf.get(wid,""); m=Q.get(req[:80])
        if not m or not isinstance(v,dict): continue
        ids=idents(req)
        if not ids: continue
        for f in v.get("findings",[]):
            for q in f.get("quotes") or []:
                if q.get("status")!="found": continue
                k=(m[0],q["url"])
                r=rows.setdefault(k,dict(qid=m[0],url=q["url"],ids=ids,quotes=0,units=set()))
                r["quotes"]+=1; r["units"].add(db+":"+str(wid))
for r in rows.values(): r["units"]=len(r["units"])
json.dump(list(rows.values()),open("quotes.json","w"))
print(len(rows),"(question,page) pairs;",len({r['url'] for r in rows.values()}),"pages;",len({r['qid'] for r in rows.values()}),"questions with identifiers")
qs={}
for r in rows.values(): qs[r['qid']]=r['ids']
for k in sorted(qs)[:200]: print(k,qs[k])

# --- fetch_all.py ---
import json,asyncio,sys
sys.path.insert(0,"/home/jb/autornd-os")
from autornd.knowledge.fetch import fetch_source
urls=sorted({r["url"] for r in json.load(open("quotes.json"))})
out={}
async def one(u,sem):
    async with sem:
        s=await fetch_source(u)
        out[u]=dict(status=s.status,reason=s.reason,text=s.text if s.fetched else "")
async def main():
    sem=asyncio.Semaphore(8)
    await asyncio.gather(*(one(u,sem) for u in urls))
asyncio.run(main()); json.dump(out,open("pages.json","w"))
print(len(out),sum(v["status"]=="fetched" for v in out.values()),"fetched")

# --- the rule (narrowed) ---
import re
TOK = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*\d[A-Za-z0-9]*(?![A-Za-z0-9])")
def ident(t): return sum(c.isupper() for c in t) >= 2 and sum(c.isdigit() for c in t) >= 2
def idents(req): return sorted({t for t in TOK.findall(req) if ident(t)})
def norm(s): return re.sub(r"[^a-z0-9]", "", s.lower())
def other_part(request, page_text):
    """True when the request names a part and the page names none of them."""
    ids = idents(request)
    return bool(ids) and not any(norm(i) in norm(page_text) for i in ids)
