#!/usr/bin/env python3
"""Per-thread cost snapshot for the Thread cost widget.

Prices every ContextCaptured call per thread at the dated, served-model rates in
Lucidos's price table, `lucidos model-prices` (same rules as the Token Cost
rollup; TOKEN_COST_PRICE_TABLE names a file holding the same JSON instead), then
writes artifacts/token-cost/threads-cost.json through `lucidos data write`, so
the write is committed and announced. A second file, threads-cost-head.json,
holds the same snapshot minus the long-idle `rest` rows, for the widget's first paint.
The snapshot carries `last_sequence` and
today's rate cards, so the widget prices calls after the cursor live. A thread
whose captures name their agent session (`session`, stamped by the engine) also
carries one row per session; spend from before the stamp is the row `0`.

A call no card prices is kept out of every total and counted, per thread. A
cache write with no lifetime evidence prices at the base write rate, and its
calls are counted per thread and producer in `ttl_unknown`.
It first migrates 0.4.x prices with migrate_prices.py.
"""
import os, sys, json, re, subprocess, datetime, pathlib, hashlib
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import migrate_prices
from cache_usage import write_sql, write_cost
# Resolved before the chdir below, so a relative path means the caller's.
TABLE_FILE=os.path.abspath(os.environ['TOKEN_COST_PRICE_TABLE']) if os.environ.get('TOKEN_COST_PRICE_TABLE') else None
WS = os.environ.get('LUCIDOS_WORKSPACE')
if not WS: raise SystemExit('LUCIDOS_WORKSPACE is not set: run this from a Lucidos trigger, run_python or run_bash')
# The engine sets no PG* vars (ADR 0481); the workspace URL is the only way in.
if not os.environ.get('LUCIDOS_DATABASE_URL'): raise SystemExit('LUCIDOS_DATABASE_URL is not set: run this from a Lucidos trigger, run_python or run_bash')
os.chdir(WS)
def local_tz():
    # Same rule as apps/token-cost/scripts/rollup.py: days are bucketed in the
    # machine's own IANA timezone, read from /etc/localtime, then TZ, then UTC.
    try:
        parts=pathlib.Path('/etc/localtime').resolve().parts
        if 'zoneinfo' in parts:
            i=len(parts)-1-parts[::-1].index('zoneinfo'); name='/'.join(parts[i+1:])
            if name: return name
    except OSError: pass
    return os.environ.get('TZ') or 'UTC'
def psql(sql):
    # On stdin, not argv: seed rows after a long gap could pass ARG_MAX.
    r=subprocess.run(["psql",os.environ["LUCIDOS_DATABASE_URL"],"-X","-A","-t","-v","ON_ERROR_STOP=1","-f","-"],input=sql,capture_output=True,text=True)
    if r.returncode: raise SystemExit(r.stderr)
    return r.stdout
TZ=local_tz()
def price_table():
    if TABLE_FILE: return json.load(open(TABLE_FILE))
    line=migrate_prices.run_quietly(WS)
    if line: print(line)
    r=subprocess.run(['lucidos','model-prices'],capture_output=True,text=True)
    if r.returncode: raise SystemExit('lucidos model-prices failed: '+(r.stderr or r.stdout)[:400])
    return json.loads(r.stdout)
P=price_table()['models']
# Every long-context cut any card names, weakest first: `>= t` before `> t`.
# A prompt meets a prefix of them, so a row groups on how many it meets (its
# band) instead of on its own prompt size, and still prices at its own card's cut.
CUTS=sorted({(lg['threshold_tokens'],lg.get('inclusive') is True) for cards in P.values() for c in cards
             for lg in [c.get('long')] if isinstance(lg,dict) and isinstance(lg.get('threshold_tokens'),(int,float))},
            key=lambda x:(x[0],not x[1]))
BAND='+'.join(f"(CASE WHEN i{'>=' if inc else '>'}{int(t)} THEN 1 ELSE 0 END)" for t,inc in CUTS) or '0'
# Incremental (2026-12-05): the full recompute over every ContextCaptured row
# outgrew the 300 s trigger ceiling. The grouped rows, the cursor and each
# (thread, session) partition's last usage live in a state file under
# .lucidos/tmp/; a run reads only the calls after the cursor and merges them.
# The frame dedupe stays exact across the cursor: each partition's last usage
# before it is fed back in as a seed row, so LAG sees the same predecessor a
# full recompute would. A changed query, cut set or timezone (the signature),
# a missing or unreadable state, a cursor ahead of the database, or
# THREAD_COST_REBUILD=1 rebuilds from scratch.
STATE_VERSION=1
STATE=pathlib.Path(WS)/'.lucidos'/'tmp'/'thread-cost-snapshot'/'state.json'
KEYS=('tid','dy','mdl','producer','sess','band','tier','unknown_ttl')
SUMS=('calls','i','cr','cw','o','cache_write_known','cache_write_1h','cache_write_12h')
def lit(v): return 'NULL' if v is None else "'"+str(v).replace("'","''")+"'"
RANGE="event_type='ContextCaptured' AND payload->'usage' IS NOT NULL AND sequence>{lo} AND sequence<={hi}"
def base_cte(lo,hi,seeds=()):
    seed=''
    if seeds:
        # VALUES columns are column1.. in Postgres and sqlite alike.
        vals=','.join(f"({lit(t)}::uuid,{lit(k)},{lit(u if isinstance(u,str) else json.dumps(u,separators=(',',':')))}::jsonb)" for t,k,u in seeds)
        seed=f" UNION ALL SELECT column1, column2, 0, NULL, NULL, column3, 1 FROM (VALUES {vals}) v"
    return (f"base AS (SELECT thread_id, CAST(payload->>'session' AS TEXT) AS skey, sequence, created, payload, "
            f"payload->'usage' AS u, 0 AS seed FROM events WHERE {RANGE.format(lo=lo,hi=hi)}{seed})")
def rows_sql(lo,hi,seeds=()):
    return f"""WITH {base_cte(lo,hi,seeds)}
SELECT coalesce(json_agg(t),'[]') FROM (
SELECT thread_id::text AS tid, dy, mdl, producer, sess, count(*) AS calls,
 sum(i) AS i, sum(cr) AS cr, sum(cw) AS cw, sum(o) AS o, band, tier, unknown_ttl,
 sum(wk) AS cache_write_known, sum(wh) AS cache_write_1h, sum(wt) AS cache_write_12h
FROM (SELECT *, {BAND} AS band, wk < cw AS unknown_ttl FROM (SELECT thread_id, seed, ((created AT TIME ZONE '{TZ}')::date)::text AS dy,
  lower(coalesce(nullif(payload->>'served_model',''), payload->>'model')) AS mdl, payload->>'producer' AS producer,
  coalesce((payload->>'session')::int, 0) AS sess,
  (payload->'usage'->>'input_tokens')::bigint AS i,
  coalesce((payload->'usage'->>'cache_read_tokens')::bigint,0) AS cr,
  coalesce((payload->'usage'->>'cache_creation_tokens')::bigint,0) AS cw,
  (payload->'usage'->>'output_tokens')::bigint AS o,
  coalesce(payload->'usage'->>'service_tier', '') AS tier,
  {', '.join(expr + ' AS ' + alias for expr, alias in zip(write_sql().values(), ('wk', 'wh', 'wt')))},
  (u IS NOT DISTINCT FROM LAG(u) OVER (PARTITION BY thread_id, skey ORDER BY sequence)
    AND payload->>'producer'='claude_code') AS dup
 FROM base) s0) s
WHERE NOT dup AND seed=0 GROUP BY 1,2,3,4,5,band,tier,unknown_ttl) t"""
def tails_sql(lo,hi):
    # Each partition's last call in the range: the next run's dedupe seed, and
    # (max over a thread's partitions) the thread's last call time.
    return (f"WITH {base_cte(lo,hi)} SELECT coalesce(json_agg(u),'[]') FROM (SELECT thread_id::text AS tid, skey, u AS usage, created "
            f"FROM (SELECT thread_id, skey, u, created, ROW_NUMBER() OVER (PARTITION BY thread_id, skey ORDER BY sequence DESC) AS rn "
            f"FROM base WHERE seed=0) x WHERE rn=1) u")
SIG=hashlib.sha256(f"{STATE_VERSION}|{TZ}|{rows_sql('{lo}','{hi}')}|{tails_sql('{lo}','{hi}')}".encode()).hexdigest()
# A transaction can commit a lower sequence after a higher one is visible; a
# call it carries would fall behind the cursor for good. Stop a minute short.
max_seq=int(psql("SELECT coalesce(max(sequence),0) FROM (SELECT sequence FROM events WHERE event_type='ContextCaptured' "
                 "AND created < now() - interval '1 minute' ORDER BY created DESC LIMIT 1000) x").strip())
state=None
try: state=json.loads(STATE.read_text())
except (OSError,ValueError): pass
why=('THREAD_COST_REBUILD set' if os.environ.get('THREAD_COST_REBUILD') else
     'no state' if not isinstance(state,dict) else
     'state version changed' if state.get('version')!=STATE_VERSION else
     'query, cuts or timezone changed' if state.get('sig')!=SIG else
     'cursor ahead of the database' if state.get('cursor',0)>max_seq else None)
if why:
    print('rebuild:',why); lo=0; acc={}; tails={}
else:
    lo=state['cursor']; tails=state['tails']
    acc={json.dumps([r[k] for k in KEYS]):r for r in state['rows']}
if max_seq>lo:
    seeds=()
    if tails:
        parts=json.loads(psql(f"SELECT coalesce(json_agg(p),'[]') FROM (SELECT DISTINCT thread_id::text AS tid, "
                              f"CAST(payload->>'session' AS TEXT) AS skey FROM events WHERE {RANGE.format(lo=lo,hi=max_seq)}) p"))
        seeds=[(p['tid'],p['skey'],tails[k]['usage']) for p in parts for k in [json.dumps([p['tid'],p['skey']])] if k in tails]
    for r in json.loads(psql(rows_sql(lo,max_seq,seeds))):
        k=json.dumps([r.get(x) for x in KEYS]); a=acc.get(k)
        if a is None: acc[k]={**{x:r.get(x) for x in KEYS},**{x:r.get(x) or 0 for x in SUMS}}
        else:
            for x in SUMS: a[x]+=r.get(x) or 0
    for t in json.loads(psql(tails_sql(lo,max_seq))):
        tails[json.dumps([t['tid'],t['skey']])]={'usage':t['usage'],'created':t['created']}
else:
    max_seq=lo
print('calls read after cursor',lo,'up to',max_seq)
rows=list(acc.values())
def key(m):
    m=re.sub(r'@[^\[]*','',m); m=m.replace('[1m]','')
    if m in P: return m
    m=re.sub(r'^(?:[a-z]{2,6}\.)?anthropic\.','',m)
    if m not in P: m=re.sub(r'^(?:[a-z0-9_-]+/)+','',m)
    m=re.sub(r'-v\d+(?::\d+)?$','',m)
    if m.startswith('claude-'): m=re.sub(r'(\d)\.(\d)',r'\1-\2',m)
    if m not in P: m=re.sub(r'-\d{3,}(-\d+)*$','',m)
    return m if m in P else None
def card(k,day):
    best=None
    for c in P[k]:
        if c.get('from','0000')<=day: best=c
    return best
unpriced={}; per={}; ttl_unknown={}
def price(r, cc):
    write = write_cost(r['cw'], r.get('cache_write_known', 0), r.get('cache_write_1h', 0), r.get('cache_write_12h', 0), cc)
    return (max(0,r['i']-r['cr']-r['cw'])*cc.get('uncached_in',0)+r['cr']*(cc.get('cache_read') or 0)+r['o']*cc.get('out',0))/1e6 + write
def is_long(r, lg):
    cut=(lg['threshold_tokens'],lg.get('inclusive') is True)
    return cut in CUTS and r.get('band',0) > CUTS.index(cut)
for r in rows:
    m=r['mdl'] or ''
    k=key(m); c=card(k,r['dy']) if k else None
    priced=bool(c and isinstance(c.get('uncached_in'),(int,float)) and isinstance(c.get('out'),(int,float)))
    cost=None
    if priced:
        lg=c.get('long')
        # A long card's blank rate falls back to the standard one.
        if isinstance(lg,dict) and lg.get('threshold_tokens') and is_long(r,lg): rates={**c,**lg}
        elif r.get('tier') == 'flex' and isinstance(c.get('flex'),dict): rates=c['flex']
        else: rates=c
        cost=price(r,rates)
    if not priced:
        unpriced[m]=unpriced.get(m,0)+r['calls']; cost=0
    t=per.setdefault(r['tid'],{'cost':0,'calls':0,'models':{},'first':r['dy'],'last':r['dy'],'producers':set(),'today':0,'sessions':{},'unpriced':0})
    # Priced with the write at the base rate: counted, so the widget can say why.
    if priced and r.get('unknown_ttl') and r['cw']:
        u=ttl_unknown.setdefault(r['tid'],{}); u[r['producer'] or '']=u.get(r['producer'] or '',0)+r['calls']
    ss=t['sessions'].setdefault(r.get('sess',0),{'cost':0,'calls':0,'models':{},'producers':set()})
    ss['cost']+=cost; ss['calls']+=r['calls']; ss['producers'].add(r['producer'])
    ss['models'][k or m]=ss['models'].get(k or m,0)+cost
    t['cost']+=cost; t['calls']+=r['calls']
    if not priced: t['unpriced']+=r['calls']
    tm=t['models'].setdefault(k or m,{'all':0,'today':0,'calls':0}); tm['all']+=cost; tm['calls']+=r['calls']
    t['first']=min(t['first'],r['dy']); t['last']=max(t['last'],r['dy']); t['producers'].add(r['producer'])
    if r['dy']==datetime.date.today().isoformat(): t['today']+=cost; tm['today']+=cost
def sessions_of(t):
    # One row per agent session, [session, all, top model, producer], or none
    # while no capture names its session. They sum to the thread's total.
    ss=t['sessions']
    if not any(n for n in ss): return None
    rows=[]
    for n,v in sorted(ss.items()):
        top=max(v['models'],key=lambda mk:v['models'][mk]) if v['models'] else None
        rows.append([n,round(v['cost'],4),top,next((p for p in sorted(v['producers']) if p),None)])
    return rows
titles={}
try: titles=json.loads(psql("SELECT json_object_agg(thread_id::text, coalesce(title,'')) FROM thread_summaries")) or {}
except SystemExit as e: print('titles err',str(e)[:200])
total=sum(t['cost'] for t in per.values()); today=sum(t['today'] for t in per.values())
lst=[{'thread_id':tid,'title':titles.get(tid,''),'cost_usd':round(t['cost'],2),'today_usd':round(t['today'],2),'calls':t['calls'],'first':t['first'],'last':t['last'],
      'producers':sorted(p for p in t['producers'] if p),'top_model':max(t['models'],key=lambda mk:t['models'][mk]['all']),
      'models':{mk:{'all':round(v['all'],4),'today':round(v['today'],4),'calls':v['calls']} for mk,v in t['models'].items()},
      'unpriced':t['unpriced'], 'sessions':sessions_of(t)} for tid,t in per.items()]
lst.sort(key=lambda x:-x['cost_usd'])
json.dump({'generated':datetime.datetime.now(datetime.UTC).isoformat(),'total_usd':round(total,2),'today_usd':round(today,2),'threads':len(lst),'unpriced_calls':unpriced,'items':lst},open(os.path.join(os.environ.get('LUCIDOS_WORKSPACE','.'),'.lucidos/tmp/threads-cost-full.json'),'w'),indent=1)
print('total',round(total,2),'today',round(today,2),'threads',len(lst))
print('unpriced',sorted(unpriced.items(),key=lambda x:-x[1])[:10])
for x in lst[:20]: print(f"{x['cost_usd']:>9.2f} {x['calls']:>6} {x['first']}..{x['last']} {x['top_model'][:18]:18} {','.join(x['producers'])[:20]:20} {x['title'][:55]} {x['thread_id']}")
# A fresh workspace has no priced calls yet, and that still writes a snapshot.
if total: print('top20 share', round(sum(x['cost_usd'] for x in lst[:20])/total*100,1))
td=sorted(lst,key=lambda x:-x['today_usd'])[:10]
print('TODAY'); [print(f"{x['today_usd']:>8.2f} {x['title'][:60]} {x['thread_id']}") for x in td]
bands=[(1000,1e9),(100,1000),(10,100),(1,10),(0,1)]
for a,b in bands: s=[x for x in lst if a<=x['cost_usd']<b]; print(a,b,len(s),round(sum(x['cost_usd'] for x in s),2))

lastts={}
for k,v in tails.items():
    tid=json.loads(k)[0]
    if tid and (tid not in lastts or str(v['created'])>str(lastts[tid])): lastts[tid]=v['created']
def slim(x):
    r={'id':x['thread_id'],'title':x['title'] or 'Untitled','all':x['cost_usd'],'today':x['today_usd'],'calls':x['calls'],'models':x['models'],'last':lastts.get(x['thread_id'])}
    # Calls no card prices: in `calls`, kept out of `all` and `today`.
    if x['unpriced']: r['unpriced']=x['unpriced']
    if x['sessions']: r['sessions']=x['sessions']
    return r
day=datetime.date.today().isoformat()
rates={}
for k in P:
    c=card(k,day)
    if c and isinstance(c.get('uncached_in'),(int,float)) and isinstance(c.get('out'),(int,float)):
        e={'in':c['uncached_in'],'cr':c.get('cache_read') or 0,'cw':c.get('cache_write') or 0,'out':c['out'],
           'cw1h':c.get('cache_write_1h',c.get('cache_write') or 0), 'cw12h':c.get('cache_write_12h',c.get('cache_write') or 0)}
        lg=c.get('long')
        if isinstance(lg,dict) and lg.get('threshold_tokens'):
            e['long']={'t':lg['threshold_tokens'],'inclusive':lg.get('inclusive') is True,'in':lg.get('uncached_in',e['in']),'cr':lg.get('cache_read',e['cr']) or 0,'cw':lg.get('cache_write',e['cw']) or 0,'out':lg.get('out',e['out']),
                       'cw1h':lg.get('cache_write_1h',lg.get('cache_write',e['cw']) or 0), 'cw12h':lg.get('cache_write_12h',lg.get('cache_write',e['cw']) or 0)}
        if c.get('flex'):
            f=c['flex']; e['flex']={'in':f.get('uncached_in',0),'cr':f.get('cache_read') or 0,'cw':f.get('cache_write') or 0,'out':f.get('out',0),
                                   'cw1h':f.get('cache_write_1h',f.get('cache_write') or 0),'cw12h':f.get('cache_write_12h',f.get('cache_write') or 0)}
        rates[k]=e
top_all=[slim(x) for x in lst[:300]]
top_today=[slim(x) for x in sorted(lst,key=lambda x:-x['today_usd'])[:400] if x['today_usd']>0]
listed={r['id'] for r in top_all+top_today}
# Every other thread, compact: [title, all, today, calls, last, {model: [all, today, calls]}, unpriced, sessions],
# Trailing fields are omitted when empty; sessions always follow an unpriced count.
# The widget looks a thread up here when it is in neither list, so it never reads $0.
rest={x['thread_id']:[x['title'],x['cost_usd'],x['today_usd'],x['calls'],lastts.get(x['thread_id']),{mk:[v['all'],v['today'],v['calls']] for mk,v in x['models'].items()}]
      +([x['unpriced'],x['sessions']] if x['sessions'] else ([x['unpriced']] if x['unpriced'] else []))
      for x in lst if x['thread_id'] not in listed}
out={'ttl_pricing':1,'generated':datetime.datetime.now(datetime.UTC).isoformat(timespec='seconds'),'day':day,'last_sequence':max_seq,
 'total_all':round(total,2),'total_today':round(today,2),'threads':len(lst),'rates':rates,
 'unpriced_calls':sum(unpriced.values()),'unpriced_models':unpriced,
 # Per thread and producer, the priced calls whose cache write had no lifetime
 # evidence: their writes are in the totals at the base write rate.
 'ttl_unknown':ttl_unknown,
 'top_all':top_all,'top_today':top_today,'rest':rest}
def write(path,doc):
    w=subprocess.run(['lucidos','data','write',path,'--from','-'],input=json.dumps(doc),capture_output=True,text=True)
    if w.returncode: raise SystemExit('lucidos data write failed: '+w.stderr[:400])
# The head is what the widget reads first: the full snapshot minus the threads
# idle for a week, unless a thread it lists is their ancestor. `closed` names
# every thread whose whole sub-thread tree is in the head, so the widget knows
# an absent sub-thread has no spend. Written before the full file, so the
# widget's reload on the full file finds a head at least as new.
HEAD_DAYS=7
cutoff=(datetime.date.today()-datetime.timedelta(days=HEAD_DAYS)).isoformat()
kids={}
for line in psql("SELECT thread_id::text||','||parent_thread_id::text FROM thread_summaries WHERE parent_thread_id IS NOT NULL").splitlines():
    if line: child,parent=line.split(','); kids.setdefault(parent,[]).append(child)
closed={x['thread_id'] for x in lst if x['last']>=cutoff}|listed
kept=set(closed); stack=list(closed)
while stack:
    for child in kids.get(stack.pop(),()):
        if child not in kept: kept.add(child); stack.append(child)
head={**out,'closed':sorted(closed),'rest':{tid:row for tid,row in rest.items() if tid in kept},
      'ttl_unknown':{tid:v for tid,v in ttl_unknown.items() if tid in kept}}
write('artifacts/token-cost/threads-cost-head.json',head)
write('artifacts/token-cost/threads-cost.json',out)
print('wrote snapshot, cursor',max_seq,'head rest rows',len(head['rest']),'of',len(rest))
# Saved only after both files are written, so a failed write re-reads the delta.
STATE.parent.mkdir(parents=True,exist_ok=True)
tmp=STATE.with_suffix('.tmp')
tmp.write_text(json.dumps({'version':STATE_VERSION,'sig':SIG,'cursor':max_seq,'rows':rows,'tails':tails},separators=(',',':')))
tmp.replace(STATE)
