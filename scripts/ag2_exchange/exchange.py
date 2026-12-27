#!/usr/bin/env python3
"""Local AG2 mailbox. Publish only the two explicit handoffs, never research files."""
import argparse
import contextlib
import ctypes
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import tempfile
import time

BASE = Path(__file__).resolve().parent
KST = dt.timezone(dt.timedelta(hours=9))
A, B = "ag_toy", "ag_toy_dist_run"
LABEL = {"question": "질문", "evidence": "근거", "limits": "한계·보류",
         "overlap": "중복·자원", "request": "교차 검토", "source": "근거 위치"}
SECRET = re.compile(
    r"://|[\w.+-]+@[\w.-]+\.\w+|(?:api[_-]?key|access[_-]?token|authorization|password|secret|cookie|bearer)\s*[:= ]"
    r"|(?:sk-|hf_|ghp_|github_pat_)[A-Za-z0-9_-]{10,}|(?<!\w)(?:GSM|SRR|SRS|SAM[NED][A-Z]*|ERR|DRR|EGAN)\d{4,}"
    r"|(?:GTEX|TCGA)-[A-Z0-9]{3,}|/home/|\.env\b|[a-f0-9]{55,}|" + re.escape(str(Path.home()) + "/"),
    re.I)
VALID = re.compile(r"\d{8}T(?:[01]\d|2[0-3])00")  # Tests use the actual hour.
def stamp(d):
    return d.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")

def cycle(d):
    local = d.astimezone(KST)
    return local.replace(hour=local.hour//6*6, minute=0, second=0, microsecond=0).strftime("%Y%m%dT%H00")

def atomic(p, s):
    fd, tmp = tempfile.mkstemp(dir=p.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            f.write(s)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)

def dump(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True,indent=2)+"\n"

def checked_dir(path):
    if path.resolve()!=path or not path.is_dir() or path.stat().st_uid!=os.getuid():
        raise ValueError("unexpected directory")
    return path

def readfile(p):
    checked_dir(p.parent)
    with os.fdopen(os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),"rb") as f:
        st=os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_nlink!=1 or st.st_size>32768:
            raise ValueError("unsafe file")
        raw=f.read(32769)
        if len(raw)>32768 or st.st_mtime_ns!=os.fstat(f.fileno()).st_mtime_ns:
            raise ValueError("changed while reading")
        return json.loads(raw.decode("utf8")),st.st_mtime

def validate(card):
    if type(card)!=dict or set(card)!=set(LABEL):
        raise ValueError("fields")
    for field,v in card.items():
        if not isinstance(v,str) or not v.strip() or len(v)>350 or any(not c.isprintable() for c in v) or SECRET.search(v):
            raise ValueError("review "+field)
    if not re.fullmatch(r"[\w.\-/]+\.md(?:#L\d+)?",card["source"]) or any(x in ("",".","..") or x.startswith(".") for x in card["source"].split("/")):
        raise ValueError("source must be a relative markdown path")
    return card

def note(card):
    return "\n\n".join("**"+l+"**  "+re.sub(r"([\\`*_<>\[\]{}|!])",r"\\\1",card[k]) for k,l in LABEL.items())+"\n"

class Exchange:
    def __init__(self,base=BASE):
        self.base=checked_dir(base)
        self.dirs={A:base/A,B:base.parents[1]/"research/ag2_output_discover_dist/checkpoints/ag2-exchange"}
        self.history=checked_dir(base/"history")

    def out(self,owner):
        data,mtime=readfile(self.dirs[owner]/"outbox.json")
        validate(data)
        return {"updated": stamp(dt.datetime.fromtimestamp(mtime,KST)), "card":data,
                "digest":hashlib.sha256(dump(data).encode()).hexdigest()}

    def latest(self):
        return max((p.stem for p in self.history.glob("*.json") if VALID.fullmatch(p.stem)),default=None)

    def load(self,slot):
        if not VALID.fullmatch(slot):
            raise ValueError("invalid cycle")
        return readfile(self.history/(slot+".json"))[0]

    def publish(self,now,*,test=False):
        slot=now.astimezone(KST).strftime("%Y%m%dT%H00") if test else cycle(now)
        with (self.base/"publish.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            prev=self.latest()
            if prev and prev>slot:
                if self.load(prev).get("test") and cycle(now)==cycle(dt.datetime.strptime(prev,"%Y%m%dT%H%M").replace(tzinfo=KST)):
                    return self.load(prev)
                raise ValueError("clock moved backwards")
            if prev==slot:
                rec=self.load(slot)
            else:
                old=self.load(prev) if prev else {}
                rec={"slot":slot,"published":stamp(now),"test":test}
                for owner in (A,B):
                    try:
                        entry=self.out(owner)
                    except (OSError,ValueError,RecursionError) as e:
                        entry={"status":"missing" if isinstance(e,FileNotFoundError) else "withheld"}
                    else:
                        entry["status"]="same" if entry["digest"]==old.get(owner,{}).get("digest") else "new"
                    rec[owner]=entry
                atomic(self.history/(slot+".json"),dump(rec))
            text="# AG2 두 연구의 6시간 공유\n\n"+rec["published"]+" · "+slot+(" · 수동 전달 시험" if rec.get("test") else "")+"\n\n"
            for owner in (A,B):
                recpt=rec[owner]
                other=B if owner==A else A
                label={"new":"새 요약","same":"직전 내용 유지","missing":"미제출","withheld":"형식·보안 확인 필요"}[recpt["status"]]
                text+=f"## {owner} → {other}\n\n{label} · "+recpt.get("updated","")+"\n\n"
                if "card" in recpt:
                    text+=note(validate(recpt["card"]))+"\n"
            atomic(self.base/"latest.md",text)
            return rec

    def acked(self,owner):
        try:
            x,_=readfile(self.dirs[owner]/"ack.json")
            return x.get("slot")
        except FileNotFoundError:
            return None

    def inbox(self,owner,slot=None):
        other=B if owner==A else A
        rec=self.load(slot or self.latest())
        entry=rec[other]
        return {"slot":rec["slot"],"from":other,"published":rec["published"],**entry}

    def ack(self,owner,slot):
        rec=self.inbox(owner,slot)
        if (self.acked(owner) or "")>slot:
            raise ValueError("cannot rewind receipt")
        atomic(checked_dir(self.dirs[owner])/"ack.json",dump({"at":stamp(dt.datetime.now(KST)),"slot":slot,
                "from":rec["from"],"status":rec["status"],"digest":rec.get("digest")}))

    def last_review(self):
        return max((p.stem for p in self.history.glob("*.ready") if re.fullmatch(r"\d{8}",p.stem)),default=None)

    def _review_state(self,owner,name="review-ack.json"):
        try:
            return readfile(self.dirs[owner]/name)[0]
        except FileNotFoundError:
            return {}

    def review_acked(self,owner):
        return self._review_state(owner).get("day")

    def _review_ready(self,day):
        if not re.fullmatch(r"\d{8}",day):
            raise ValueError("Date must be YYYYMMDD")
        receipt,_=readfile(self.history/(day+".ready"))
        if (not isinstance(receipt,dict) or receipt.get("day")!=day
                or not isinstance(receipt.get("sha256"),str) or not re.fullmatch(r"[0-9a-f]{64}",receipt["sha256"])):
            raise ValueError("invalid review receipt")
        return receipt

    def review_pending(self,owner,day):
        ack=self._review_state(owner)
        ack_day=ack.get("day","")
        if day<ack_day:
            return False
        ready=self._review_ready(day)
        # A date-only receipt covers the original unless a correction is marked.
        seen=ack.get("sha256") or ready.get("previous_sha256")
        return day>ack_day or bool(seen and seen!=ready["sha256"])

    def read_review(self,day):
        receipt=self._review_ready(day)
        path=self.base.parents[1]/"daily_report"/(day[4:]+".md")
        checked_dir(path.parent)
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing daily report")
        data=path.read_bytes()
        digest=hashlib.sha256(data).hexdigest()
        if digest!=receipt["sha256"] or digest!=self._review_ready(day)["sha256"]:
            raise ValueError("report changed since publication")
        return receipt,data.decode("utf-8")

    @contextlib.contextmanager
    def _review_lock(self,owner):
        # The mailbox directory stays in place across atomic receipt replacements.
        folder=checked_dir(self.dirs[owner])
        fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield folder
        finally:
            os.close(fd)

    def remember_review(self,owner,receipt):
        day=receipt["day"]
        with self._review_lock(owner) as folder:
            prior=self._review_state(owner,"review-read.json")
            digest=receipt["sha256"]
            if digest!=self._review_ready(day)["sha256"] or day<prior.get("day",""):
                raise ValueError("stale read. Run read-review again")
            # Preserve the actual hash even when day-only acknowledgements are ambiguous.
            explicit=prior.get("day")==day and (prior.get("explicit_only") or prior.get("sha256")!=digest)
            atomic(folder/"review-read.json",dump({"day":day,"sha256":digest,"explicit_only":explicit}))

    def ack_review(self,owner,day,sha256=None):
        with self._review_lock(owner) as folder:
            ack=self._review_state(owner)
            if day<ack.get("day",""):
                raise ValueError("cannot rewind review receipt")
            pending=self._review_state(owner,"review-read.json")
            if pending.get("day")!=day:
                pending={}
            if sha256 is None:
                source=pending or ack
                if source.get("day")==day and not source.get("explicit_only"):
                    sha256=source.get("sha256")
            receipt,_=self.read_review(day)
            if sha256!=receipt["sha256"]:
                # Retire a rejected read so the legacy pair can retry after a fresh read.
                if sha256 and pending.get("sha256")==sha256:
                    (folder/"review-read.json").unlink()
                raise ValueError("missing, ambiguous or stale hash. Run read-review and pass its SHA256 to ack-review")
            if (ack.get("day"),ack.get("sha256"))!=(day,sha256):
                if pending.get("sha256")!=sha256:
                    raise ValueError("this owner must read-review before confirming this version")
                # Only commit the matched version, even if publication races the rename.
                atomic(folder/"review-ack.json",dump(dict(receipt,at=stamp(dt.datetime.now(KST)))))
            if pending:
                (folder/"review-read.json").unlink()
            if self._review_ready(day)["sha256"]!=sha256:
                raise ValueError("review changed during acknowledgement. Run read-review again")

    def wait(self,owner):
        libc=ctypes.CDLL(None,use_errno=True)
        fd=libc.inotify_init1(os.O_CLOEXEC)
        if fd<0:
            raise OSError(ctypes.get_errno(),"inotify")
        try:
            if libc.inotify_add_watch(fd,bytes(self.history),0x80)<0:
                raise OSError(ctypes.get_errno(),"watch")
            end=time.monotonic()+7*3600
            while True:
                slot=self.latest()
                if slot and slot>(self.acked(owner) or ""):
                    return slot
                review=self.last_review()
                if review and self.review_pending(owner,review):
                    return "review "+review
                if not select.select([fd],[],[],max(0,end-time.monotonic()))[0]:
                    return None
                os.read(fd,65536)
        finally:
            os.close(fd)

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    cmd=parser.add_subparsers(dest="cmd",required=True)
    cmd.add_parser("publish")
    cmd.add_parser("test-share")
    cmd.add_parser("status")
    for verb in ("check","read","ack","wait","read-review","ack-review"):
        p=cmd.add_parser(verb)
        p.add_argument("owner",choices=[A,B])
        if verb=="read":
            p.add_argument("slot",nargs="?")
        if verb in ("read-review","ack-review"):
            p.add_argument("day")
        if verb=="ack-review":
            p.add_argument("sha256",nargs="?",help="SHA256 printed by read-review")
        if verb=="ack":
            p.add_argument("slot")
    a=parser.parse_args()
    box=Exchange()
    if a.cmd in ("publish","test-share"):
        rec=box.publish(dt.datetime.now(KST),test=(a.cmd=="test-share"))
        print(rec["slot"],A,rec[A]["status"],B,rec[B]["status"])
    elif a.cmd=="status":
        latest=box.latest()
        print("KST",latest)
        for owner in (A,B):
            print(owner,"out",box.load(latest)[owner]["status"] if latest else "pending","ack",box.acked(owner))
        day=box.last_review()
        print("review",day,{owner:box.review_acked(owner) for owner in (A,B)})
        if day:
            print("review pending",[owner for owner in (A,B) if box.review_pending(owner,day)])
    elif a.cmd in ("read-review","ack-review"):
        try:
            if a.cmd=="read-review":
                rec,data=box.read_review(a.day)
                print("review",a.day,"sha256",rec["sha256"],flush=True)
                print(data,flush=True)
                box.remember_review(a.owner,rec)
            else:
                box.ack_review(a.owner,a.day,a.sha256)
                print("review ack",a.owner,a.day)
        except (ValueError,OSError) as e:
            parser.error(str(e))
    elif a.cmd=="check":
        print(a.owner,box.out(a.owner)["updated"],"OK")
    elif a.cmd=="wait":
        print("AG2 shared summary ready",box.wait(a.owner) or "wait expired")
    elif a.cmd=="read":
        if not box.latest():
            print("No exchanges yet.")
            return
        rec=box.inbox(a.owner,a.slot)
        print(dump(rec),end="")
    else:
        box.ack(a.owner,a.slot)
        print("ack",a.owner,a.slot)

if __name__=="__main__":
    main()
