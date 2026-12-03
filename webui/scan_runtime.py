"""Local, restartable scan coordinator. Never grants upload permission."""
from pathlib import Path
import os
import sqlite3
import stat
import time
import uuid
import json
from contextlib import closing
from webui.scan_budget import ScanPolicy, BatchBudget
from webui.scan_journal import ScanJournal, stamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS scan_session(
 id TEXT PRIMARY KEY, state TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
 created REAL NOT NULL, finished TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS scan_target(
 session TEXT, sid INTEGER, path TEXT, kind TEXT, journal TEXT, state TEXT NOT NULL DEFAULT 'new',
 error TEXT, PRIMARY KEY(session,sid));
"""
ACTIVE = ("running","confirm","paused")
TERMINAL = ("complete","incomplete","offline")
RESULTS = ("new","changed","existing","duplicate","unavailable","unstable","active","ignored","filtered")

def initialize(store):
    with store.connection() as c:
        c.executescript(SCHEMA)
    with closing(ScanJournal(store.db)) as j:
        j.db.execute("CREATE INDEX IF NOT EXISTS scan_entries_pending ON scan_entries(run,result,path)")
        j.db.commit()

def active_id(c):
    r=c.execute("SELECT id FROM scan_session WHERE state IN ('running','confirm','paused') ORDER BY created LIMIT 1").fetchone()
    return r[0] if r else None

def snapshot(store, session=None):
    with store.connection() as c:
        if not session:
            r=c.execute("SELECT id FROM scan_session ORDER BY created DESC LIMIT 1").fetchone()
            if not r:return None
            session=r[0]
        row=c.execute("SELECT * FROM scan_session WHERE id=?",(session,)).fetchone()
        if not row:return None
        out=dict(row)
        targets=c.execute("SELECT * FROM scan_target WHERE session=? ORDER BY sid",(session,)).fetchall()
        out.update(source_ids=[t["sid"] for t in targets],discovered=0,processed=0,read_bytes=0,logical_bytes=0,
                   batches=[],deadline=None,counts={k:0 for k in RESULTS},source_errors=[])
        for t in targets:
            if t["error"]:out["source_errors"].append({"source_id":t["sid"],"error":t["error"]})
            if t["state"]=="offline":out["counts"]["unavailable"]+=1
            if not t["journal"]:continue
            rid=t["journal"]
            row=c.execute("SELECT COUNT(*) n,COUNT(result) done,COALESCE(SUM(read_bytes),0) reads,COALESCE(SUM(CASE WHEN result NOT IN ('ignored','filtered') THEN size ELSE 0 END),0) logical FROM scan_entries WHERE run=?",(rid,)).fetchone()
            out["discovered"]+=row["n"];out["processed"]+=row["done"];out["read_bytes"]+=row["reads"];out["logical_bytes"]+=row["logical"]
            for v in c.execute("SELECT result,COUNT(*) n FROM scan_entries WHERE run=? AND result IS NOT NULL GROUP BY result",(rid,)):
                out["counts"][v["result"]]=out["counts"].get(v["result"],0)+v["n"]
            for b in c.execute("SELECT n,items,estimated_bytes,read_bytes,elapsed,reason FROM scan_batches WHERE run=? ORDER BY n",(rid,)):
                out["batches"].append({"source_id":t["sid"],**dict(b)})
            s=c.execute("SELECT state,deadline FROM scan_runs WHERE id=?",(rid,)).fetchone()
            if s and s["state"]=="confirm":out["deadline"]=s["deadline"]
        out["seconds"]=max(0,int((out["deadline"] or 0)-time.time()+.999))
        out["batch_count"]=len(out["batches"])
        return out

def decide(store, session, choice):
    if choice not in ("continue","pause"):raise ValueError("invalid scan decision")
    with store.connection() as c:
        r=c.execute("SELECT state FROM scan_session WHERE id=?",(session,)).fetchone()
        if not r or r["state"] not in ("confirm","paused"):raise ValueError("扫描确认已结束或不存在")
        t=c.execute("SELECT journal FROM scan_target WHERE session=? AND state='working'",(session,)).fetchone()
        if not t or not t[0]:raise ValueError("扫描断点不存在")
        state="paused" if choice=="pause" else "enumerating"
        updated=c.execute("UPDATE scan_runs SET state=?,approved=?,deadline=NULL WHERE id=? AND state IN ('confirm','paused')",(state,int(choice=="continue"),t[0]))
        if updated.rowcount!=1:raise ValueError("扫描确认已结束")
        c.execute("UPDATE scan_session SET state=?,approved=? WHERE id=?",("paused" if choice=="pause" else "running",int(choice=="continue"),session))
    if choice=="continue":store.resume_scan_worker()
    return snapshot(store,session)

def start_session(store, source_id, source_ids):
    selected=set(int(x) for x in (source_ids or []))
    if source_id is not None:selected.add(int(source_id))
    sources=[s for s in store.sources() if not s["archived"] and (not selected or s["id"] in selected)]
    with store.connection() as c:
        old=active_id(c)
        if old:return old
        sid=uuid.uuid4().hex
        c.execute("INSERT INTO scan_session(id,state,created) VALUES(?,'running',?)",(sid,time.time()))
        c.executemany("INSERT INTO scan_target(session,sid,path,kind) VALUES(?,?,?,?)",[(sid,s["id"],s["path"],s["kind"]) for s in sources])
        return sid

def mark_target(store, session, sid, state, error, token=None):
    with store.connection() as c:
        c.execute("UPDATE scan_target SET state=?,error=? WHERE session=? AND sid=?",(state,error,session,sid))
        c.execute("UPDATE sources SET availability=?,last_checked_at=? WHERE id=?",
                  ("online" if state=="complete" else "offline" if state=="offline" else "interrupted",store._scan_now(),sid))
        if state=="offline":
            c.execute("UPDATE jobs SET file_available=0 WHERE source_id=?",(sid,))
        elif state=="complete" and token:
            c.execute("UPDATE jobs SET file_available=0 WHERE source_id=? AND last_scan_token!=? AND status!='uploading'",(sid,token))
    store._rebuild_folder_index(sid)

def process_index_batch(store,j,rid,sid):
    """Commit the original job update and its journal result in one SQLite transaction."""
    r=j.status(rid);root=j._root(r);budget=BatchBudget(j.policy)
    rows=j.db.execute("SELECT * FROM scan_entries WHERE run=? AND result IS NULL ORDER BY path LIMIT ?",(rid,j.policy.batch_entries)).fetchall()
    if not rows:return j.verify(rid)
    bno=len(r["batches"])+1
    reason="entries"
    for e in rows:
        if store.stop_event.is_set():break
        f=root/e["path"];expected=tuple(e[k] for k in ("dev","ino","mode","size","mtime","ctime"))
        try:
            if stamp(f.lstat())!=expected:raise OSError("file changed")
            eligible=stat.S_ISREG(e["mode"]) and f.suffix.lower().lstrip(".") in store._scan_media and e["size"]>=store._scan_min_size
            if eligible and f.resolve()!=f:raise OSError("path changed")
            cached=j.db.execute("SELECT bytes,mtime_ns,ctime_ns,digest FROM jobs WHERE path=?",(str(f),)).fetchone() if eligible else None
            hit=bool(cached and cached["bytes"]==e["size"] and cached["mtime_ns"]==e["mtime"] and cached["ctime_ns"]==e["ctime"])
            estimate=e["size"] if eligible and not hit else 0
            stop=budget.stop_reason(estimate)
            if stop:reason=stop;break
            start=time.monotonic()
            with j.db:
                store._scan_local.conn=j.db
                store._scan_local.read_bytes=0
                try:
                    result=store._add_job(sid,f,rid) if eligible else "filtered"
                    read=store._scan_local.read_bytes
                finally:
                    store._scan_local.conn=None
                if result in ("unstable","unavailable","active") or (eligible and result=="ignored") or stamp(f.lstat())!=expected:
                    raise OSError("file changed or unavailable while indexing")
                digest=j.db.execute("SELECT digest FROM jobs WHERE path=?",(str(f),)).fetchone() if eligible else None
                j.db.execute("UPDATE scan_entries SET result=?,digest=?,read_bytes=? WHERE run=? AND path=?",(result,digest[0] if digest else None,read,rid,e["path"]))
                budget.record(estimate,read)
                j.db.execute("INSERT INTO scan_batches VALUES(?,?,?,?,?,?,?) ON CONFLICT(run,n) DO UPDATE SET items=excluded.items,estimated_bytes=excluded.estimated_bytes,read_bytes=excluded.read_bytes,elapsed=excluded.elapsed,reason=excluded.reason",
                             (rid,bno,budget.count,budget.estimated,budget.read_bytes,time.monotonic()-budget.start,"checkpoint"))
        except (OSError,ValueError) as exc:
            j._fail(rid,exc);return j.status(rid)
    if budget.count:
        remaining=j.db.execute("SELECT 1 FROM scan_entries WHERE run=? AND result IS NULL LIMIT 1",(rid,)).fetchone()
        if not remaining:reason="complete"
        elif budget.count==1 and budget.estimated>j.policy.batch_bytes:reason="oversize"
        with j.db:j.db.execute("UPDATE scan_batches SET reason=? WHERE run=? AND n=?",(reason,rid,bno))
    return j.status(rid)

def run(store,source_id=None,source_ids=None):
    session=start_session(store,source_id,source_ids)
    checked_identity=set()
    last_mount_check={}
    with closing(ScanJournal(store.db)) as j:
        while not store.stop_event.is_set():
            with store.connection() as c:
                sess=c.execute("SELECT * FROM scan_session WHERE id=?",(session,)).fetchone()
                t=c.execute("SELECT * FROM scan_target WHERE session=? AND state NOT IN ('complete','incomplete','offline') ORDER BY sid LIMIT 1",(session,)).fetchone()
            if sess["state"]=="paused":break
            if t is None:
                with store.connection() as c:
                    bad=c.execute("SELECT COUNT(*) FROM scan_target WHERE session=? AND state!='complete'",(session,)).fetchone()[0]
                    c.execute("UPDATE scan_session SET state=?,finished=?,error=? WHERE id=?",("incomplete" if bad else "complete",store._scan_now(),"部分来源未完整扫描，已保留历史记录" if bad else None,session))
                break
            sid=t["sid"];path=Path(t["path"]);store.scanning_sources.add(sid)
            with store.connection() as c:
                current=c.execute("SELECT * FROM sources WHERE id=?",(sid,)).fetchone()
            if not current or current["archived"] or current["path"]!=str(path):
                mark_target(store,session,sid,"incomplete","来源已变更");store.scanning_sources.discard(sid);continue
            if sid not in checked_identity:
                from webui.source_identity import volume_identity
                with store.connection() as c:
                    saved=c.execute("SELECT volume_uuid,relative_path FROM source_identity WHERE source_id=?",(sid,)).fetchone()
                if saved and volume_identity(str(path))!=tuple(saved):
                    mark_target(store,session,sid,"offline","磁盘身份未匹配，保留历史索引");store.scanning_sources.discard(sid);continue
                checked_identity.add(sid)
            network_offline=False
            if current["location_kind"]=="network":
                previous=last_mount_check.get(sid)
                if previous is None or time.monotonic()-previous[0]>2:
                    previous=(time.monotonic(),current["mount_root"] not in {v["path"] for v in store._mounted_volumes()})
                    last_mount_check[sid]=previous
                network_offline=previous[1]
            if network_offline or not path.exists():
                mark_target(store,session,sid,"offline","来源暂不可用");store.scanning_sources.discard(sid);continue
            if t["state"]=="new":
                if t["kind"]=="file":
                    # Single-file sources use the same durable journal, without enumerating siblings.
                    rid=j.create(path.parent)
                    with j.db:
                        j.db.execute("DELETE FROM scan_dirs WHERE run=?",(rid,))
                        j.db.execute("INSERT INTO scan_entries(run,path,dev,ino,mode,size,mtime,ctime) VALUES(?,?,?,?,?,?,?,?)",(rid,path.name,*stamp(path.lstat())))
                        j.db.execute("UPDATE scan_runs SET state='processing' WHERE id=?",(rid,))
                else:rid=j.create(path)
                with j.db:
                    prior=j.db.execute("SELECT COUNT(*) FROM scan_entries e JOIN scan_target t ON e.run=t.journal WHERE t.session=?",(session,)).fetchone()[0]
                    j.db.execute("UPDATE scan_runs SET confirm_entries=?,approved=? WHERE id=?",(max(0,j.policy.confirm_entries-prior),sess["approved"],rid))
                    j.db.execute("UPDATE scan_target SET journal=?,state='working' WHERE session=? AND sid=?",(rid,session,sid))
                    if t["kind"]=="file" and prior>=j.policy.confirm_entries and not sess["approved"]:
                        j.db.execute("UPDATE scan_runs SET state='confirm',deadline=? WHERE id=?",(time.time()+j.policy.confirm_seconds,rid))
                        j.db.execute("UPDATE scan_session SET state='confirm' WHERE id=?",(session,))
                continue
            rid=t["journal"];r=j.status(rid)
            if r["state"]=="confirm":
                if time.time()>=r["deadline"]:
                    with j.db:
                        changed=j.db.execute("UPDATE scan_runs SET state='enumerating',approved=1,deadline=NULL WHERE id=? AND state='confirm'",(rid,)).rowcount
                        if changed:j.db.execute("UPDATE scan_session SET state='running',approved=1 WHERE id=?",(session,))
                else:
                    with j.db:j.db.execute("UPDATE scan_session SET state='confirm' WHERE id=? AND state='running'",(session,))
                    store.stop_event.wait(.25)
                continue
            if r["state"]=="paused":break
            if r["state"]=="enumerating":
                after=j.enumerate_step(rid)
                if after["state"]=="confirm":
                    with j.db:j.db.execute("UPDATE scan_session SET state='confirm' WHERE id=? AND state='running'",(session,))
                continue
            if r["state"]=="processing":process_index_batch(store,j,rid,sid);continue
            if r["state"]=="complete":
                mark_target(store,session,sid,"complete",None,rid)
            else:mark_target(store,session,sid,"incomplete",r["error"] or "扫描未完成")
            store.scanning_sources.discard(sid)
    data=snapshot(store,session)
    report={k:data["counts"].get(k,0) for k in ("new","changed","existing","duplicate","unavailable","unstable")}
    report.update(source_ids=data["source_ids"],scanned_entries=data["processed"]-data["counts"].get("filtered",0),total_entries=data["processed"],discovered=data["discovered"],batches=data["batches"],batch_count=data["batch_count"],read_bytes=data["read_bytes"],logical_bytes=data["logical_bytes"],integrity=data["state"],missing=0,pending_count=0,pending_bytes=0,error=data["error"],finished_at=data["finished"])
    with store.connection() as c:
        for sid in data["source_ids"]:
            row=c.execute("SELECT COUNT(CASE WHEN file_available=0 THEN 1 END) missing,COUNT(CASE WHEN status='pending_review' THEN 1 END) pending,COALESCE(SUM(CASE WHEN status='pending_review' THEN bytes ELSE 0 END),0) bytes FROM jobs WHERE source_id=?",(sid,)).fetchone()
            report["missing"]+=row["missing"];report["pending_count"]+=row["pending"];report["pending_bytes"]+=row["bytes"]
    return report
