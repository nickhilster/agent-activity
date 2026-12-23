"""Last-seen indicator uses local evidence without reviving stale work."""
import tempfile, pathlib, time, os, sqlite3
from contextlib import closing
import session_activity as s

now=time.time()
with tempfile.TemporaryDirectory() as tmp:
    s.HOME=pathlib.Path(tmp)
    root=s.HOME/".codex"
    (root/"sessions").mkdir(parents=True)
    db=root/"state_5.sqlite"
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("create table threads (rollout_path,name,title,model,agent_nickname,updated_at,archived)")
        old=root/"sessions/old.jsonl"
        old.write_text('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        os.utime(old,(now-5400,now-5400))
        missing=root/"sessions/missing.jsonl"
        outside=s.HOME/"outside.jsonl";outside.write_text('{"type":"event_msg","payload":{"type":"task_started"}}\n')
        for p in (old,missing,outside):
            c.execute("insert into threads values (?,?,?,?,?,?,0)",(str(p),"name","title","luna",None,now))
    rows,summary=s.collect_codex(now)
    assert rows==[], "Stale and out-of-scope logs must not appear as current work"
    assert "1h 30m ago" in summary, summary
    fresh=root/"sessions/fresh.jsonl";fresh.write_text('{"type":"event_msg","payload":{"type":"task_started"}}\n')
    os.utime(fresh,(now-30,now-30))
    with closing(sqlite3.connect(db)) as c, c:c.execute("insert into threads values (?,?,?,?,?,?,0)",(str(fresh),"fresh","title","luna",None,now))
    rows,summary=s.collect_codex(now)
    assert len(rows)==1 and rows[0]["status"]=="Working"
    assert "30s ago" in summary
    assert s.collect_muse(now)[1]=="Muse: no session index"
    assert s.collect_hermes(now)[1]=="Hermes: no session index"
    mroot=s.HOME/".local/share/muse"
    (mroot/"sessions").mkdir(parents=True)
    mlog=mroot/"sessions/old.jsonl";mlog.write_text('{"payload_type":"session.end"}\n')
    os.utime(mlog,(now-7200,now-7200))
    with closing(sqlite3.connect(mroot/"session-index.db")) as c, c:
        c.execute("create table sessions (session_log_path,session_name,msp_title,effective_long_title,title,model_id,latest_segment_terminated,updated_at_us)")
        c.execute("insert into sessions values (?,?,?,?,?,?,?,?)",(str(mlog),"name",None,None,None,"model",1,1))
    rows,summary=s.collect_muse(now)
    assert not rows and "2h 00m ago" in summary, summary
    hroot=s.HOME/".hermes";hroot.mkdir()
    with closing(sqlite3.connect(hroot/"state.db")) as c, c:
        c.execute("create table sessions (id,title,model,ended_at,last_activity_at,hidden)")
        c.execute("create table session_turn_leases (conversation_id,acquired_at,expires_at)")
        c.execute("insert into sessions values (?,?,?,?,?,?)",("visible","title","model",now-86400,now-86400,0))
        c.execute("insert into sessions values (?,?,?,?,?,?)",("hidden","private","model",now,now,1))
    rows,summary=s.collect_hermes(now)
    assert not rows and "1d 0h ago" in summary, summary
print("PASS: stale logs show last seen without becoming active; unsafe or missing paths excluded")
