"""Minimal read-only session adapters for the local pilot.

Only title/model metadata, lifecycle event discriminators, and aggregate job receipts.
No command arguments, prompt text, message bodies, credentials, or network access.
"""
from __future__ import annotations
import datetime as dt
import json
import pathlib
import re
import sqlite3
import time
from contextlib import closing
from typing import Any

HOME=pathlib.Path.home()
RECENT_SECONDS=3600
FRESH_SECONDS=120
READ_LIMIT=384*1024
MAX_SESSIONS=64

def read_db(path):
    c=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)
    c.execute("PRAGMA query_only=ON")
    return c

def safe_title(*values):
    # Some providers use an entire first user prompt as a fallback title.
    # Never display long/multiline text or the separate first_user_prompt column.
    for v in values:
        if isinstance(v,str) and 1<=len(v.strip())<=115 and "\n" not in v and "\r" not in v:
            return v.strip()
    return "Unnamed session"

def model_label(provider,model,nickname=None):
    if isinstance(nickname,str) and re.fullmatch(r"[\w .-]{1,32}",nickname): return f"{nickname} · {provider}"
    m=(model or "").lower()
    for name in ("astra","luna","sol","spark","ember"):
        if re.search(r"(?:^|[-_ ])"+name+r"(?:$|[-_. 0-9])",m):
            return f"{name.title()} · {provider}"
    return provider

def bounded_events(path,root):
    # Never follow an indexed transcript outside the provider's session tree
    # or into an app credential file. No full transcript reads.
    p=pathlib.Path(path)
    if p.is_symlink():return [],0
    p=p.resolve()
    if root.resolve() not in p.parents or p.suffix not in (".jsonl",".ndjson") or not p.is_file():return [],0
    stat=p.stat()
    with p.open("rb") as f:
        start=max(0,stat.st_size-READ_LIMIT);f.seek(start);raw=f.read(READ_LIMIT)
    lines=raw.splitlines()
    if start:lines=lines[1:]
    # A provider may be appending an incomplete tail; ignore that single record.
    events=[]
    for line in lines:
        try:
            obj=json.loads(line)
            if isinstance(obj,dict):events.append(obj)
        except (json.JSONDecodeError,UnicodeDecodeError):pass
    return events,stat.st_mtime

def codex_state(events,age):
    turn=None; action=None; item_ids=set()
    for e in events:
        if e.get("type")!="event_msg" or not isinstance(e.get("payload"),dict):continue
        p=e["payload"];kind=p.get("type")
        if kind in ("task_started","turn_started"):
            turn="started"; action="Working on the session";item_ids.clear()
        elif kind in ("task_complete","turn_aborted","turn_completed","task_aborted"):
            turn="ended";action=None;item_ids.clear()
        elif kind=="error" and turn=="started":
            turn="issue";action="Reported an issue"
        elif kind=="item_started" and turn=="started":
            item=p.get("item") or {}
            if not isinstance(item,dict):continue
            typ=str(item.get("type","")).lower(); iid=item.get("id")
            if iid:item_ids.add(iid)
            action={"commandexecution":"Running a terminal command","command_execution":"Running a terminal command","mcptoolcall":"Using a tool","mcp_tool_call":"Using a tool","websearch":"Searching","web_search":"Searching","reasoning":"Thinking","agentmessage":"Writing a response","filechange":"Editing files","file_change":"Editing files"}.get(typ,"Working on the session")
        elif kind=="item_completed" and turn=="started":
            item=p.get("item") or {}
            if isinstance(item,dict):item_ids.discard(item.get("id"))
            action="Working on the session"
    if turn=="ended":return "Ended","Last recorded turn ended"
    if turn=="issue":return "Check","Last turn reported an issue"
    if turn=="started" and age<=FRESH_SECONDS:return "Working",action or "Active turn observed"
    if turn=="started":return "Unconfirmed","Turn started, but no recent heartbeat"
    if age<=FRESH_SECONDS:return "Recent","Recent session activity; active turn unverified"
    return "Unconfirmed","No recent lifecycle signal"

def muse_state(events,age,terminated=False):
    kinds={};started={};terminal=set(); ended=terminated
    for e in events:
        typ=e.get("payload_type")
        if typ=="session.end":
            ended=True;started.clear();continue
        if typ in ("session.started","session.resumed"):
            ended=False;started.clear();continue
        if typ not in ("runtime.session","runtime.session.task"):continue
        p=e.get("payload") or {};v=p.get("event") if isinstance(p,dict) else None
        if not isinstance(v,dict):continue
        tid=v.get("task_id") or p.get("task_id");kind=v.get("kind")
        if not isinstance(tid,str):continue
        if kind=="proposed":kinds[tid]=v.get("task_kind")
        elif kind=="started":
            started[tid]=kinds.get(tid)
            if kinds.get(tid)!="mcp.startup":ended=False
        elif kind in ("completed","failed","cancelled","canceled","terminal"):
            terminal.add(tid);started.pop(tid,None)
    if ended:return "Ended","Last session segment ended"
    active=[k for tid,k in started.items() if tid not in terminal and k!="mcp.startup"]
    if active and age<=FRESH_SECONDS:
        k=active[-1]
        action={"tool.bash":"Running a terminal command","tool.write_todos":"Updating tasks","model.meta.response":"Generating a response"}.get(k,"Running a session task")
        return "Working",action
    if active:return "Unconfirmed","Task started, but no recent heartbeat"
    if age<=FRESH_SECONDS:return "Recent","Recent session activity; no active task confirmed"
    return "Unconfirmed","No recent lifecycle signal"

def row(agent,title,status,activity,stamp,evidence,identity=None):
    # Stable local identity without exposing underlying file paths in snapshots.
    import hashlib
    key=hashlib.sha256(str(identity or (agent,title)).encode()).hexdigest()
    return dict(key=key,agent=agent,title=title,status=status,activity=activity,stamp=stamp,evidence=evidence)

def observed_logs(recs,root,now):
    """Read recent indexed events and the newest readable older log only.
    Never use out-of-tree, absent or unreadable paths as evidence.
    """
    candidates=[]
    for record in recs:
        if not record[0]:continue
        try:
            p=pathlib.Path(record[0])
            if p.is_symlink():continue
            p=p.resolve()
            if root.resolve() not in p.parents or p.suffix not in (".jsonl",".ndjson") or not p.is_file():continue
            candidates.append((p.stat().st_mtime,record))
        except OSError:continue
    newest=None;recent=[]
    for mtime,record in sorted(candidates,key=lambda pair:pair[0],reverse=True):
        if now-mtime>RECENT_SECONDS and newest is not None:break
        try:events,stamp=bounded_events(record[0],root)
        except OSError:continue
        if not events:continue
        newest=max(newest or stamp,stamp)
        if now-stamp<=RECENT_SECONDS:recent.append((record,events,stamp))
    return recent,newest

def last_seen(provider,stamp,now):
    if stamp is None:return f"{provider}: no readable activity"
    if stamp>now+60:return f"{provider}: clock mismatch"
    age=max(0,int(round(now-stamp)))
    if age<10:label="just now"
    elif age<60:label=f"{age}s ago"
    elif age<3600:label=f"{age//60}m ago"
    elif age<86400:label=f"{age//3600}h {(age%3600)//60:02d}m ago"
    else:label=f"{age//86400}d {(age%86400)//3600}h ago"
    return f"{provider}: {label}"

def collect_codex(now):
    root=HOME/".codex";path=root/"state_5.sqlite"
    if not path.is_file():return [],"Codex: no session index"
    with closing(read_db(path)) as c:
        query="""select rollout_path,name,title,model,agent_nickname,updated_at from threads
                 where archived=0 order by updated_at desc limit ?"""
        recs=c.execute(query,(MAX_SESSIONS,)).fetchall()
    rows=[];recent,newest=observed_logs(recs,root/"sessions",now)
    for (p,name,title,model,nick,updated),events,mtime in recent:
        status,action=codex_state(events,max(0,now-mtime))
        rows.append(row(model_label("Codex",model,nick),safe_title(name,title),status,action,mtime,"Codex turn lifecycle",("codex",p)))
    return rows,last_seen("Codex",newest,now)

def collect_muse(now):
    root=HOME/".local/share/muse";path=root/"session-index.db"
    if not path.is_file():return [],"Muse: no session index"
    with closing(read_db(path)) as c:
        q="""select session_log_path,session_name,msp_title,effective_long_title,title,model_id,latest_segment_terminated
             from sessions order by updated_at_us desc limit ?"""
        recs=c.execute(q,(MAX_SESSIONS,)).fetchall()
    rows=[];recent,newest=observed_logs(recs,root/"sessions",now)
    for (p,name,mt,lt,title,model,term),ev,stamp in recent:
        status,action=muse_state(ev,max(0,now-stamp),bool(term))
        rows.append(row(model_label("Muse",model),safe_title(name,mt,lt,title),status,action,stamp,"Muse runtime task lifecycle",("muse",p)))
    return rows,last_seen("Muse",newest,now)

def collect_hermes(now):
    path=HOME/".hermes/state.db"
    if not path.is_file():return [],"Hermes: no session index"
    with closing(read_db(path)) as c:
        # A non-expired turn lease has stronger evidence than session-ended_at=NULL.
        active=c.execute("""select s.id,s.title,s.model,l.acquired_at,l.expires_at
                             from session_turn_leases l join sessions s on l.conversation_id=s.id
                             where l.expires_at>? and coalesce(s.hidden,0)=0""",(now,)).fetchall()
        recs=c.execute("""select id,title,model,ended_at,last_activity_at from sessions
                           where coalesce(hidden,0)=0 and last_activity_at>? order by last_activity_at desc limit 8""",(now-RECENT_SECONDS,)).fetchall()
        newest=c.execute("select max(last_activity_at) from sessions where coalesce(hidden,0)=0").fetchone()[0]
        newest=max([float(stamp) for stamp in [newest,*[a[3] for a in active]] if stamp is not None], default=None)
        unmatched=max(0,c.execute("select count(*) from session_turn_leases where expires_at>?",(now,)).fetchone()[0]-len(active))
    rows=[];seen=set()
    for sid,title,model,acquired,expires in active:
        seen.add(sid);rows.append(row(model_label("Hermes",model),safe_title(title),"Working","Current turn lease held",float(acquired or now),"Hermes turn lease",("hermes",sid)))
    for sid,title,model,ended,stamp in recs:
        if sid in seen:continue
        rows.append(row(model_label("Hermes",model),safe_title(title),"Ended" if ended else "Recent","Session ended" if ended else "Recent activity; no matching active turn lease",float(stamp or now),"Hermes session metadata",("hermes",sid)))
    return rows,last_seen("Hermes",newest,now)+(f" ({unmatched} unmatched leases)" if unmatched else "")

def collect_sessions(services):
    now=time.time();rows=[];coverage=[]
    for name,fn in [("Codex",collect_codex),("Muse",collect_muse),("Hermes",collect_hermes)]:
        try:r,c=fn(now); rows.extend(r);coverage.append(c)
        except (OSError,ValueError,TypeError,sqlite3.Error):coverage.append(f"{name}: status unavailable")
    # Optional explicitly local extension, never required or distributed.
    if pathlib.Path(__file__).with_name("local_activity.py").is_file():
        try:
            from local_activity import collect_jobs
            rows.extend(collect_jobs(now,services))
        except (ImportError,OSError,sqlite3.Error,TypeError):coverage.append("Local job adapter unavailable")
    rows.sort(key=lambda r:({"Working":0,"Waiting":1,"Check":2,"Recent":3,"Unconfirmed":4,"Ended":5}.get(r["status"],9),-r["stamp"]))
    return rows,coverage

def self_test():
    start={"type":"event_msg","payload":{"type":"task_started"}}
    item={"type":"event_msg","payload":{"type":"item_started","item":{"id":"x","type":"CommandExecution","command":"must not read"}}}
    done={"type":"event_msg","payload":{"type":"task_complete"}}
    assert codex_state([start,item],4)==("Working","Running a terminal command")
    assert codex_state([start,item],300)[0]=="Unconfirmed"
    assert codex_state([start,item,done],1)[0]=="Ended"
    assert codex_state([],1)[0]=="Recent"
    def muse(kind,tid="x",task_kind=None):
        return {"payload_type":"runtime.session","payload":{"event":{"kind":kind,"task_id":tid,"task_kind":task_kind}}}
    task=[muse("proposed",task_kind="tool.bash"),muse("started")]
    assert muse_state(task,2)==("Working","Running a terminal command")
    assert muse_state(task,500)[0]=="Unconfirmed"
    assert muse_state(task+[muse("completed")],2)[0]=="Recent"
    assert muse_state(task+[{"payload_type":"session.end"}],2)[0]=="Ended"
    assert muse_state(task,2,True)[0]=="Working"
    assert muse_state([muse("proposed",task_kind="mcp.startup"),muse("started")],2)[0]=="Recent"
    assert safe_title("a"*200)=="Unnamed session"
    assert model_label("Codex","gpt-6.2-sol")=="Sol · Codex"
    print("PASS: lifecycle transitions, stale/terminal distinction, safe title, model label, startup task exclusion.")

if __name__=="__main__":self_test()
