"""Summarise local Codex child outcomes and OpenCodex routing metadata. Never submit requests."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

HOME=Path.home()
REVIEWERS=json.loads(Path(__file__).with_name('reviewers.json').read_text(encoding='utf-8'))
DIRECTION=REVIEWERS['direction']
VERIFIER=REVIEWERS['verification']
VERIFIER_FALLBACK=REVIEWERS['verification_fallback']
LITERATURE=json.loads(Path(__file__).with_name('literature.json').read_text(encoding='utf-8'))
MODEL=LITERATURE['reading']['model']
SONNET=LITERATURE['survey']['model']
# Include past runs in policy checks and family totals, but keep exact IDs for
# route matching, duplicate detection and per-model reporting.
OPUS_MODELS=frozenset((MODEL,DIRECTION['O']['model'],'anthropic/claude-opus-5-5'))
SONNET_MODELS=frozenset((SONNET,'anthropic/claude-sonnet-5-5'))
# Recognize previous panel compositions when reading saved receipts.
PANEL_THIRDS=OPUS_MODELS | {'gpt-6.2-sol','antigravity-acp/gemini-4-neon'}
PANEL_MODELS={frozenset((DIRECTION['F']['model'],DIRECTION['A']['model'],m)) for m in PANEL_THIRDS}
LINK=re.compile(rb'"conversationId"\s*:\s*"([0-9a-f]{32})"')
def digest(s):
    return sha256(s.encode()).hexdigest()
def classify(event):
    if event is None:return 'unconfirmed'
    err=event.get('error')
    if not err:
        return 'answered' if str(event.get('last_agent_message') or '').strip() else 'empty'
    msg=str(err.get('message','') if isinstance(err,dict) else err).lower()
    info=err.get('codex_error_info') if isinstance(err,dict) else None
    # An HTTP 400 or an invalid_prompt alone is not a refusal.
    if re.search(r"""stop_reason\s*[:=]?\s*["'](?:refusal|content_filter)["']""",msg) or 'the upstream model refused this request' in msg:
        return 'refused'
    if info=='invalid_prompt':return 'invalid_request'
    if info=='usage_limit_exceeded':return 'quota'
    if re.search('quota exceeded|quota exhausted|insufficient.quota|credits exhausted|billing|usage limit reached',msg):return 'quota'
    if re.search(r'\b429\b',str(info)) or re.search(r'\b429\b|rate.limit|too many requests',msg):
        return 'throttled'
    if re.search('quota|credits exhausted|billing',msg):return 'quota'
    if re.search(r'\b529\b|overloaded',msg):return 'overloaded'
    if re.search(r'\b50[234]\b|timed out|connection reset',msg):return 'transport'
    return 'error'

def switch_action(target):
    family = {'gpt-6.3-astra': 'astra', 'anthropic/claude-fable-5-2': 'fable'}[target['model']]
    return f"switch_to_{family}_{target['reasoning_effort']}"

def action(s, model=None, purpose='review'):
    if purpose=='verification' and s not in ('answered','unconfirmed'):
        if model==VERIFIER['model']:
            return switch_action(VERIFIER_FALLBACK)
        return 'record_missing_do_not_resend'
    if model in SONNET_MODELS and s not in ('answered','unconfirmed'):
        return switch_action(LITERATURE['survey_fallback'])
    if purpose=='literature' and model in OPUS_MODELS and s not in ('answered','unconfirmed'):
        return switch_action(LITERATURE['reading_fallback'])
    if purpose=='literature' and model in {LITERATURE[k]['model'] for k in ('survey_fallback','reading_fallback')} and s not in ('answered','unconfirmed'):
        return 'record_missing_do_not_resend'
    if purpose=='review' and model==DIRECTION['O']['model'] and s not in ('answered','unconfirmed'):
        return 'record_missing_do_not_resend'
    if s=='refused' and model in OPUS_MODELS:
        return 'switch_to_sol_xhigh'
    return {'answered':'read_report','refused':'record_missing_do_not_resend',
            'invalid_request':'inspect_request','throttled':'respect_provider_wait',
            'quota':'check_budget','overloaded':'respect_provider_wait','transport':'inspect_before_retry',
            'unconfirmed':'unconfirmed','empty':'missing_report'}.get(s,'inspect_error')

def outcome(path):
    calls=0;done=None;end=0;prior=None
    try:
        with path.open('rb')as f:
            for line in f:
                if not any(term in line for term in (b'"task_complete"',b'"error"',b'"task_started"',b'"turn_aborted"',b'"custom_tool_call_output"',b'"function_call_output"')):continue
                try:r=json.loads(line)
                except ValueError:continue
                p=r.get('payload')or{};k=p.get('type')
                if r.get('type')=='response_item' and k in ('custom_tool_call_output','function_call_output'):
                    calls+=1
                if r.get('type')!='event_msg':continue
                if k in ('task_started','turn_aborted'):
                    done=None;end=0;calls=0;prior=None
                if k=='error':prior=p
                if k=='task_complete':
                    done=p
                    if not p.get('error') and not p.get('last_agent_message') and prior:
                        done={**p,'error':prior}
                    try:end=round(datetime.fromisoformat(r['timestamp'].replace('Z','+00:00')).timestamp()*1000)
                    except (KeyError, ValueError, AttributeError):end=0
    except OSError:pass
    if done is None and prior:done={'error':prior}
    saved=bool(str((done or {}).get('last_agent_message')or'').strip())
    return classify(done),calls,end,saved

def children(db,parent,since,until,selected,purpose='review'):
    query="""SELECT t.id,t.model,t.reasoning_effort,t.rollout_path,t.created_at_ms,t.first_user_message
        FROM thread_spawn_edges e JOIN threads t ON t.id=e.child_thread_id
        WHERE e.parent_thread_id=? AND t.created_at_ms>=? AND t.created_at_ms<? ORDER BY t.created_at_ms"""
    rows=[]
    for i,m,eff,path,begin,msg in db.execute(query,(parent,since,until)):
        if selected and i not in selected:continue
        status,calls,end,saved=outcome(Path(path))
        rows.append(dict(id=i,model=m or 'unknown',effort=eff,begin=begin,end=end,status=status,
                         outputs=calls,action=action(status,m,purpose),saved_report=saved,group=digest(msg) if msg else i))
    return rows

def routes(path,ids,limit):
    # OpenCodex stores the SHA-256 prefix of the routing conversation. Siblings can share it.
    tags={digest(x)[:32]:x for x in ids}
    try:f=path.open('rb')
    except OSError:return []
    rows=[]
    with f:
        f.seek(max(0,os.fstat(f.fileno()).st_size-limit))
        if f.tell():f.readline()
        for line in f:
            match=LINK.search(line)
            if not match or match[1].decode() not in tags:continue
            try:r=json.loads(line)
            except ValueError:continue
            tag=tags.get(r.get('conversationId'))
            t=r.get('timestamp');duration=r.get('durationMs')
            if not tag or not isinstance(t,int) or not isinstance(duration,(float,int)):continue
            attempts=r.get('attempts')or []
            if not isinstance(attempts,list):continue
            rows.append(dict(key=tag,start=t,end=t+duration,requested=r.get('requestedModel'),
               effort=r.get('requestedEffort'),served=r.get('servedModel'),status=r.get('status'),
               sends=sum(a['sendCount'] for a in attempts)if attempts and all(isinstance(a,dict) and isinstance(a.get('sendCount'),int) for a in attempts)else None,
               terminal=r.get('terminalSource')))
    return rows

def correlate(rows,traffic,parent):
    matches={};taken=Counter()
    for r in rows:
        # Match by model and timing only. Never infer refusal from a 400 or select a row by its outcome.
        hits=[j for j,t in enumerate(traffic)if t['key']in (r['id'],parent)
              and r['model']==t['requested'] and r['begin']-100<=t['start']
              and r['end'] and -100<=r['end']-t['end']<=2000]
        matches[r['id']]=hits;taken.update(hits)
    for r in rows:
        h=matches[r['id']]
        if len(h)!=1 or taken[h[0]]!=1:
            r['route']='ambiguous' if h else 'unknown'
            continue
        t=traffic[h[0]]
        # A sibling or a previous tool step may finish just before a local 429.
        # Flag a contradiction only after checking uniqueness. Never use status to pick a candidate.
        if r['status']=='throttled' and isinstance(t['status'],int) and 200<=t['status']<300:
            r['route']='conflict'
            continue
        r['route']={'match':'time_and_model','served':t['served'],'requested_effort':t['effort'],
                    'status':t['status'],'sends':t['sends'],'terminal':t['terminal']}

def summarize(rows):
    groups=defaultdict(list)
    seen=set();readable=set()
    for r in rows:
        groups[r['group']].append(r)
        identity=(r['group'],r['model'],r.get('effort'))
        r['repeat']=identity in seen
        seen.add(identity)
        if r.get('saved_report',r['status']=='answered'):readable.add(identity)
    for i,g in enumerate(groups.values(),1):
        for r in g:r['brief_number']=i
    trios=[g for g in groups.values() if len(g)==3 and frozenset(r['model'] for r in g) in PANEL_MODELS]
    def counts(seq):return dict(Counter(r['status']for r in seq))
    return {'children':len(rows),'by_model':{m:counts(r for r in rows if r['model']==m)
           for m in sorted(set(r['model']or'unknown' for r in rows))},
           'identical_three_model_briefs':len(trios),'opus_in_trios':counts(r for g in trios for r in g if r['model'] in OPUS_MODELS),
           'opus_refused_before_tool_output':sum(r['model'] in OPUS_MODELS and r['status']=='refused' and r['outputs']==0 for r in rows),
           'reports_to_read':len(readable),
           'repeated_assignments':sum(r['repeat']for r in rows),
           'errors_with_saved_text':sum(r['status']!='answered' and r.get('saved_report',False)for r in rows),
           'unanswered':sum(r['status']!='answered'for r in rows)}

def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('ids',nargs='*',help='Only child IDs of the current thread')
    a.add_argument('--hours',type=float,default=12)
    a.add_argument('--until',help='Exclusive end of the start-time window, with UTC offset')
    a.add_argument('--detail',action='store_true')
    a.add_argument('--route',action='store_true',help='Correlate with at most the last 16 MiB of local usage metadata')
    a.add_argument('--purpose',choices=('review','verification','literature'),default='review',
                   help='Select the fallback recommendation for the inspected assignment')
    o=a.parse_args();parent=os.environ['CODEX_THREAD_ID']
    till=datetime.fromisoformat(o.until.replace('Z','+00:00'))if o.until else datetime.now(timezone.utc)
    if not till.tzinfo or not 0<o.hours<=168:a.error('use an explicit time zone and 0 < hours <= 168')
    end=round(till.timestamp()*1000)
    p=Path(os.getenv('CODEX_HOME',HOME/'.codex'))/'state_5.sqlite'
    d=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True,timeout=3)
    try:rows=children(d,parent,end-round(o.hours*3600000),end,set(o.ids),o.purpose)
    finally:d.close()
    missing=len(set(o.ids)-{r['id']for r in rows})
    if o.route:
        p=Path(os.getenv('OPENCODEX_HOME',HOME/'.opencodex'))/'usage.jsonl'
        correlate(rows,routes(p,[parent]+[r['id']for r in rows],16*1024**2),parent)
    out=summarize(rows)
    out['unknown_ids']=missing
    if o.detail or o.ids:
        out['items']=[{k:v for k,v in r.items() if k not in ('group','begin','end','id')}|{'suffix':r['id'][-8:]}for r in rows]
    print(json.dumps(out,indent=2,ensure_ascii=False))
    if missing:return 2
    return 0
if __name__=='__main__':sys.exit(main())
