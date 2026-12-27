#!/usr/bin/env python3
"""Daily local review. Use the KST start date, preserve results, never start a research thread."""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import subprocess
import sys
import time

BASE=Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0,str(BASE))
from exchange import Exchange,KST,atomic,checked_dir,cycle,dump,stamp
from review_cli import MODELS, ROUND_LIMIT, ReviewError, ReviewRefusal, validate_vote, run
from submission import RUBRIC, blind, collect, prompt, missing_teams
from reporting import render

FIRST=dt.date(2026,12,27)
GRACE=180
RETRY_WAIT=30
PY=Path(sys.executable).resolve()
TMUX='/usr/bin/tmux'
def now():
    return dt.datetime.now(KST)

def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()

def require_rubric(record):
    # Both generations use seven scores. Bounds alone cannot identify the contract.
    if record.get('rubric') != [list(item) for item in RUBRIC]:
        raise ValueError(f"{record['day']} 심사 배점이 다르므로 자동 재채점하지 않습니다.")

def read(p):
    if p.is_symlink() or p.stat().st_size>8_000_000:
        raise ValueError('invalid internal artifact')
    return json.loads(p.read_text())

def once(p,data):
    """Exclusive claim before an expensive action. Never submit a claim twice."""
    try:
        with p.open("x",encoding="utf8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        return True
    except FileExistsError:
        return False

def wait_files(directory,paths,seconds):
    """Use notifications and an absolute timeout; a missing worker cannot stall the report."""
    if not paths:return []
    libc=ctypes.CDLL(None,use_errno=True)
    fd=libc.inotify_init1(os.O_CLOEXEC)
    if fd<0:raise OSError(ctypes.get_errno(),'inotify')
    try:
        if libc.inotify_add_watch(fd,bytes(directory),0x80)<0:
            raise OSError(ctypes.get_errno(),'watch')
        until=time.monotonic()+max(0,seconds)
        while True:
            pending=[p for p in paths if not p.is_file()]
            remain=until-time.monotonic()
            if not pending or remain<=0:
                return pending
            if select.select([fd],[],[],remain)[0]:
                os.read(fd,65536)
    finally:
        os.close(fd)

def split_votes(payload,ids):
    """Keep only votes for requested IDs. Error details never include provider text."""
    if not isinstance(payload,dict) or set(payload)-set(ids):
        raise ReviewError('응답 객체 형식 오류 또는 요청 외 후보 ID')
    votes,errors={},[]
    for cid in ids:
        if cid not in payload:
            errors.append(f'{cid} 누락')
            continue
        try:
            votes[cid]=validate_vote(payload[cid])
        except ValueError as exc:
            errors.append(f'{cid} {exc}')
    return votes,errors

def clean_votes(payload,ids):
    votes,errors=split_votes(payload,ids)
    if errors:
        raise ReviewError(' · '.join(errors))
    return votes

def task_path(folder,stage,key):
    return folder/f'r{stage}-{key}.json'

def stage_budget(limit):
    return 2*limit+RETRY_WAIT+GRACE

def instructions_for(cards,feedback):
    if feedback is None:
        return prompt(cards)
    joined=[cid for cid in cards if cid in feedback.get('joined',())]
    own={cid:feedback['own'][cid] for cid in cards if cid not in joined}
    # A late voter's candidate must never appear in their first/peer packet.
    peers=[{cid:v[cid] for cid in own if cid in v} for v in feedback['others']]
    return prompt(cards,own,[v for v in peers if v],joined=joined)

def review_stage(folder,key,stage,cards,feedback,runner):
    """A first-round refusal gets one independent assignment at the second barrier."""
    if stage!=2 or not feedback.get('after_refusal'):
        return review_batch(folder,key,stage,cards,feedback,runner)

    independent={cid:cards[cid] for cid in feedback['joined']}
    revisions={cid:cards[cid] for cid in feedback['own']}
    if not independent or set(independent) & set(revisions):
        raise ValueError('invalid independent assignment')
    def assess_once():
        blind_feedback={'joined':list(independent),'own':{},'others':[]}
        return review_batch(folder,key,stage,independent,blind_feedback,runner,one_shot=True)
    if not revisions:
        return assess_once()

    # Distinct fresh CLI contexts. An error in one batch cannot erase the other.
    # Keep both inside the existing round deadline, even if a revision needs a retry.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(assess_once)
        normal=review_batch(folder,key,stage,revisions,feedback,runner)
        late=pending.result()
    record={'attempts':normal['attempts']+late['attempts']}
    votes={**normal.get('votes',{}),**late.get('votes',{})}
    if votes:
        record.update(votes=votes,joined=list(late.get('votes',{})))
    errors=[f"{label} {part['error']}" for label,part in [('재평가',normal),('2차 합류',late)]
            if 'error' in part]
    if errors:
        record['error']=' · '.join(errors)
    return record

def review_batch(folder,key,stage,cards,feedback,runner,*,one_shot=False):
    """Ordinary errors permit one retry. Refusals always end the current batch."""
    votes={}
    attempts=[]
    max_attempts=1 if one_shot else 2
    for number in range(1,max_attempts+1):
        pending={cid:c for cid,c in cards.items() if cid not in votes}
        if number==2:
            print(f'{key} · {stage}차 · {len(pending)}건 재시도 대기',flush=True)
            time.sleep(RETRY_WAIT)
            if (folder/'finished.json').exists() or (stage==1 and (folder/f'feedback-{key}.json').exists()):
                break
        attempt={'ids':list(pending),'started':stamp(now())}
        if one_shot:
            attempt['after_refusal']=True
        attempts.append(attempt)
        try:
            result=runner(key,instructions_for(pending,feedback),list(pending))
            accepted,errors=split_votes(result,pending)
            votes.update(accepted)
            if errors:
                attempt['error']=' · '.join(errors)
        except ReviewRefusal as exc:
            attempt.update(error=str(exc),refusal=True)
        except ReviewError as exc:
            attempt['error']=str(exc)
        except Exception as exc:
            attempt['error']='실행 문제 ('+type(exc).__name__+')'
        attempt['finished']=stamp(now())
        attempt['accepted']=[cid for cid in pending if cid in votes]
        if 'error' not in attempt or attempt.get('refusal'):
            break
    record={'attempts':attempts}
    if votes:
        record['votes']=votes
        if stage==2 and feedback.get('joined'):
            record['joined']=[cid for cid in feedback['joined'] if cid in votes]
    if 'error' in attempts[-1]:
        record['error']=attempts[-1]['error']
    return record

def worker(folder,key,*,runner=run,limit=ROUND_LIMIT):
    """One tmux window per reviewer. Each attempt runs in a fresh CLI session."""
    if (folder/'finished.json').exists():return
    cards=read(folder/'blind.json')
    for stage in (1,2):
        target=task_path(folder,stage,key)
        feedback=None
        if stage==2:
            path=folder/f'feedback-{key}.json'
            if wait_files(folder,[path],stage_budget(limit)+GRACE):return
            feedback=read(path)
            if not feedback['run']:return
            wanted=set(feedback['own']) | set(feedback.get('joined',()))
            cards={cid:c for cid,c in cards.items() if cid in wanted}
            if not cards:return
        if (folder/'finished.json').exists():return
        if target.exists():
            continue
        if not once(target.with_suffix('.started'),stamp(now())):
            return
        print(f'{key} · {MODELS[key][1]} {MODELS[key][2]} · {stage}차 심사 · {len(cards)}건',flush=True)
        record=review_stage(folder,key,stage,cards,feedback,runner)
        record.update(finished=stamp(now()),model=MODELS[key][1],effort=MODELS[key][2])
        atomic(target,dump(record))
        if not record.get('votes'):
            print('심사 누락 · '+record['error'],flush=True)
        else:
            print(f"응답 검증 통과 · {len(record['votes'])}/{len(cards)}건",flush=True)

def tmux(*args):
    return subprocess.run([TMUX,*args],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=12)

def start_window(folder,key):
    """Create a detached reviewer window only in this day's session."""
    window='ag_review_'+key
    session='ag2-daily-'+folder.name
    command="exec "+shlex.join([str(PY),'-I','-B',str(BASE/'panel.py'),'worker',folder.name,key])
    windows=tmux('list-windows','-t','='+session,'-F','#{session_attached} #{session_grouped} #{window_name}')
    if windows.returncode:
        p=tmux('new-session','-d','-P','-F','#{window_id}','-s',session,'-n',window,'-c',str(folder),command)
    else:
        # Grouped sessions share new windows even when created with -d.
        for line in windows.stdout.splitlines():
            attached,grouped,name=line.split(' ',2)
            if attached!='0' or grouped!='0' or name==window:
                raise ReviewError('전용 창이 사용 중이거나 세션 확인 실패')
        p=tmux('new-window','-d','-P','-F','#{window_id}','-t','='+session+':','-n',window,'-c',str(folder),command)
    if p.returncode or not re.fullmatch(r'@\d+',p.stdout.strip()):
        raise ReviewError('tmux 전용 창 생성 실패')
    return p.stdout.strip()

def results(folder,stage,expected,limit,notices,*,admissions=None,after_refusal=()):
    paths=[task_path(folder,stage,k) for k in expected]
    late=({p for p in paths if not p.is_file()} if limit is None
          else set(wait_files(folder,paths,stage_budget(limit))))
    votes={}; errors={}
    for k,p in zip(expected,paths):
        if p in late:
            errors[k]='심사 창 종료 또는 응답 시간 초과'
            continue
        try:
            record=read(p)
            attempts=record.get('attempts',[])
            ordinary=[a for a in attempts if not a.get('after_refusal')]
            if len(ordinary)==2:
                first,retry=ordinary
                note=(f"{stage}차 {k.capitalize()} · {first['error']} · "
                      f"재시도 {len(retry['ids'])}건 중 {len(retry['accepted'])}건 통과")
                if note not in notices:
                    notices.append(note)
            if stage==2 and k in after_refusal:
                separate=[a for a in attempts if a.get('after_refusal')]
                assigned=set(admissions[k])
                if (len(separate)!=1 or set(separate[0]['ids'])!=assigned
                        or any(assigned.intersection(a['ids']) for a in ordinary)
                        or set(separate[0]['accepted'])!=set(record.get('joined',()))):
                    raise ValueError('unverified independent assessment')
                note=(f"{k.capitalize()} · 1차 거절 후 2차 독립 평가 {len(assigned)}건 중 "
                      f"{len(separate[0]['accepted'])}건 통과")
                if note not in notices:
                    notices.append(note)
            if 'error' in record:
                errors[k]=record['error']
                if 'votes' not in record:continue
            if (record.get('model'),record.get('effort'))!=MODELS[k][1:]:
                errors[k]='등록한 심사 모델·강도와 불일치'
                continue
            ballot=record['votes']
            wanted=set(expected[k])
            if 'error' in record:
                # Only accept partial ballots from a recorded attempt for this round.
                accepted={cid for a in attempts for cid in a['accepted']}
                if not accepted or not accepted < wanted:
                    raise ValueError('invalid partial record')
                wanted=accepted
            if stage==2:
                approved=set((admissions or {}).get(k,())) & wanted
                if set(record.get('joined',()))!=approved:
                    raise ValueError('unverified second-round admission')
            votes[k]=clean_votes(ballot,sorted(wanted))
        except (ReviewError,ValueError,TypeError,KeyError,OSError,AttributeError):
            errors[k]='응답 파일 무결성 검사 실패'
    return votes,errors

def run_rounds(folder,candidates,launch=start_window,limit=ROUND_LIMIT,notices=None,*,joined=None):
    if notices is None:notices=[]
    cards=blind(candidates)
    # The worker only supplies anonymous text to each sandbox. No local path is passed.
    atomic(folder/'blind.json',dump(cards))
    for key in MODELS:
        target=task_path(folder,1,key)
        for attempt in (1,2):
            if target.exists() or target.with_suffix('.started').exists():
                break
            try:
                wid=launch(folder,key)
            except (OSError,subprocess.SubprocessError,ReviewError) as exc:
                if target.exists() or target.with_suffix('.started').exists():
                    break
                if attempt==1 and not isinstance(exc,ReviewRefusal):
                    notices.append(f'{key.capitalize()} 심사 창 생성 오류로 한 번 재시도')
                    time.sleep(1)
                    continue
                msg=str(exc) if isinstance(exc,ReviewError) else '심사 창 실행 실패'
                atomic(target,dump({'error':msg,'launch_failed':True,
                                    'refusal':isinstance(exc,ReviewRefusal)}))
                break
            atomic(folder/(key+'.window'),str(wid)+'\n')
            break
    return collect_rounds(folder,cards,notices,limit=limit,joined=joined,launch=launch)

def late_candidates(folder,key,cards,first,errors):
    """Only recorded failures qualify. An absent or corrupt record cannot authorize a vote."""
    if key not in errors:
        return [],None
    try:
        record=read(task_path(folder,1,key))
        if record.get('error')!=errors[key]:
            return [],None
        missing=[cid for cid in cards if cid not in first.get(key,{})]
        if record.get('launch_failed') and not record.get('refusal'):
            return missing,'window'
        if (record.get('model'),record.get('effort'))!=MODELS[key][1:]:
            return [],None
        attempts=record.get('attempts',[])
        if not attempts or any(a.get('refusal') for a in attempts[:-1]):
            return [],None
        if set(attempts[-1]['ids'])-set(attempts[-1]['accepted'])!=set(missing):
            return [],None
        return missing,'refusal' if attempts[-1].get('refusal') else 'error'
    except (ValueError,TypeError,KeyError,OSError,AttributeError):
        return [],None

def collect_rounds(folder,cards,notices,*,limit=None,joined=None,launch=None):
    """Without a live deadline, read existing ballots only. Never wake a reviewer."""
    first,e1=results(folder,1,{k:cards for k in MODELS},limit,notices)
    second_ids={}
    admissions={}
    after_refusal=set()
    # Barrier: all first ballots finish or time out before any feedback is released.
    for key in MODELS:
        others=[v for k,v in first.items() if k!=key]
        own={cid:v for cid,v in first.get(key,{}).items() if any(cid in peer for peer in others)}
        missing,reason=late_candidates(folder,key,cards,first,e1)
        path=folder/f'feedback-{key}.json'
        if limit is not None and not path.exists():
            data={'run':False}
            if own or missing:
                peers=[{cid:v for cid,v in peer.items() if cid in own} for peer in others]
                peers=[v for v in peers if v]
                secrets.SystemRandom().shuffle(peers)
                data={'run':True,'own':own,'others':peers,'joined':missing}
                if reason=='refusal':
                    data['after_refusal']=True
            atomic(path,dump(data))
        # A late score requires an explicit blind assignment and a matching receipt.
        if missing and path.is_file():
            try:
                request=read(path)
                if (request['run'] and request.get('joined')==missing
                        and request.get('after_refusal',False)==(reason=='refusal')
                        and set(request['own'])==set(own)
                        and all(set(peer)<=set(own) for peer in request['others'])):
                    admissions[key]=missing
                    if reason=='refusal':
                        after_refusal.add(key)
            except (ValueError,TypeError,KeyError,OSError,AttributeError):
                pass
        if own or key in admissions:
            second_ids[key]=set(own).union(admissions.get(key,()))
        if reason=='window' and key in admissions and launch is not None:
            target=task_path(folder,2,key)
            if not target.exists() and not target.with_suffix('.started').exists():
                try:
                    wid=launch(folder,key)
                    atomic(folder/(key+'.window'),str(wid)+'\n')
                except (OSError,subprocess.SubprocessError,ReviewError):
                    if not target.exists() and not target.with_suffix('.started').exists():
                        atomic(target,dump({'error':'2차 심사 창 실행 실패'}))
    second,e2=results(folder,2,second_ids,limit,notices,admissions=admissions,after_refusal=after_refusal)
    if joined is not None:
        joined.clear()
        for key,ids in admissions.items():
            accepted=[cid for cid in ids if cid in second.get(key,{})]
            if accepted:
                joined[key]=accepted
    for key,ballot in first.items():
        alone=sorted(set(ballot)-set(second_ids.get(key,{})))
        if alone:
            reason=', '.join(alone)+' 다른 위원의 유효한 독립 의견이 없어 재평가 생략'
            e2[key]=' · '.join(filter(None,[e2.get(key),reason]))
    return [first,second],[e1,e2]

def publish_final(box,folder,out,day,report):
    text=report.rstrip()+'\n'
    marker={'day':folder.name,'sha256':digest(text),'at':stamp(now())}
    # First keep an immutable dated copy, then make the user-facing file visible.
    atomic(folder/'final.md',text)
    atomic(out,text)
    atomic(folder/'finished.json',dump(marker))
    atomic(box.history/(folder.name+'.ready'),dump(marker))
    print(day,'final',out.name,flush=True)

def daily(box,clock,*,launch=start_window,limit=ROUND_LIMIT):
    local=clock.astimezone(KST)
    if local.date()<FIRST:
        return 'not_due'
    day=local.date().isoformat()
    compact=local.strftime('%Y%m%d')
    reports=checked_dir(box.base.parents[1]/'daily_report')
    out=reports/(compact[4:]+'.md')
    run_root=checked_dir(box.base/'run')
    with (run_root/'daily.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return 'already_running'
        folder=run_root/compact
        folder.mkdir(mode=0o700,exist_ok=True)
        checked_dir(folder)
        done=folder/'finished.json'
        if done.is_file():
            rec=read(done)
            if not (box.history/(compact+'.ready')).is_file() and out.exists() and digest(out.read_text())==rec['sha256']:
                atomic(box.history/(compact+'.ready'),dump(rec))
            return 'already_completed'
        if out.is_symlink():
            raise ValueError('unexpected report symlink')
        if out.exists():
            original=out.read_text()
            previous=[p for p in run_root.glob('????'+compact[4:]+'/final.md')
                      if p.parent!=folder and digest(p.read_text())==digest(original)]
            if not previous and not ((folder/'draft.md').exists() and (folder/'draft.md').read_text()==original):
                raise ValueError('existing unmanaged report preserved')
        manifest=folder/'submission.json'
        if not manifest.exists():
            cands,notes=collect(box,day)
            slot=cycle(local)
            if not (box.history/(slot+'.json')).exists():
                notes.append('같은 회차의 정기 공유 파일을 확인하지 못했습니다.')
            notes.append('심사 질문은 세션명과 로컬 경로를 제외하고 동일하게 제시합니다. 제출팀과 원자료 경로는 보고서에만 표시합니다.')
            atomic(manifest,dump(dict(candidates=cands,notices=notes,slot=slot,day=day,
                                      rubric=RUBRIC,started=stamp(local))))
        rec=read(manifest)
        require_rubric(rec)
        cands=rec['candidates']; notes=rec['notices']; slot=rec['slot']
        initial=render(day,slot,cands,[{},{}],[{},{}],notes,final=False)
        atomic(folder/'draft.md',initial)
        atomic(out,initial)
        joined={}
        try:
            if cands:
                rounds,errors=run_rounds(folder,cands,launch=launch,limit=limit,notices=notes,joined=joined)
            else:
                rounds=[{},{}];errors=[{},{}]
            report=render(day,slot,cands,rounds,errors,notes,joined=joined)
        except Exception as exc:
            notes.append('심사 실행 중단. 운영 기록을 확인하세요. ('+type(exc).__name__+')')
            rounds,errors=collect_rounds(folder,blind(cands),notes,joined=joined)
            report=render(day,slot,cands,rounds,errors,notes,joined=joined)
            publish_final(box,folder,out,day,report)
            raise
        publish_final(box,folder,out,day,report)
        return 'published'

def main():
    os.umask(0o077)
    ap=argparse.ArgumentParser()
    commands=ap.add_subparsers(dest='action',required=True)
    commands.add_parser('daily')
    worker_cmd=commands.add_parser('worker')
    worker_cmd.add_argument('ymd')
    worker_cmd.add_argument('name',choices=list(MODELS))
    checkcmd=commands.add_parser('check')
    checkcmd.add_argument('date',type=dt.date.fromisoformat)
    checkcmd.add_argument('--team',choices=['ag_toy','ag_toy_dist_run'])
    args=ap.parse_args()
    box=Exchange()
    clock=now()
    if args.action=='check':
        teams=(args.team,) if args.team else tuple(box.dirs)
        cands,notes=collect(box,args.date.isoformat(),teams=teams)
        print(args.date,'eligible',len(cands))
        for x in notes:print(x)
        if missing_teams(cands,teams):
            raise SystemExit(1)
    elif args.action=='daily':
        print(daily(box,clock))
    else:
        if clock.date()<FIRST or args.ymd!=clock.strftime('%Y%m%d'):
            raise SystemExit('wrong review day')
        folder=checked_dir(box.base/'run'/args.ymd)
        if not (folder/'submission.json').is_file():
            raise SystemExit('no submission')
        require_rubric(read(folder/'submission.json'))
        worker(folder,args.name)

if __name__=='__main__':
    main()
