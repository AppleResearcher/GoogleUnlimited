"""Offline content-level task preparation, independent of legacy upload jobs.

No network transport, credentials or cloud album operations. The legacy worker
cannot consume these tables. Every approved intent binds to a specific snapshot.
"""
import hashlib
import json
import re
import time
from webui import duplicate_plan

def initialize(c):
    c.executescript("""
      CREATE TABLE IF NOT EXISTS content_tasks (
        digest TEXT PRIMARY KEY, representative_id INTEGER NOT NULL,
        bytes INTEGER NOT NULL, quality TEXT NOT NULL, signature TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('prepared','paused','cancelled')),
        created_at REAL NOT NULL, updated_at REAL NOT NULL
      );
      CREATE TABLE IF NOT EXISTS content_task_intents (
        digest TEXT NOT NULL, source_id INTEGER NOT NULL, album_name TEXT NOT NULL,
        album_key TEXT NOT NULL, quality TEXT NOT NULL, member_ids TEXT NOT NULL,
        PRIMARY KEY(digest,source_id)
      );
      CREATE TABLE IF NOT EXISTS content_task_simulation (
        digest TEXT PRIMARY KEY, signature TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('simulated_failed','simulated_pass')),
        attempts INTEGER NOT NULL, updated_at REAL NOT NULL
      );
      CREATE TABLE IF NOT EXISTS content_task_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT NOT NULL,
        action TEXT NOT NULL, at REAL NOT NULL
      );
    """)

def snapshot(c):
    # Group once, including singletons; preserve every pending source intention.
    rows=c.execute("SELECT "+duplicate_plan.FIELDS+" "+duplicate_plan.SCOPE+" ORDER BY j.digest,j.id").fetchall()
    grouped={}
    for row in rows:
        d=dict(row)
        if re.fullmatch("[0-9a-f]{64}",d["digest"]):grouped.setdefault(d["digest"],[]).append(d)
    plans={r["digest"]:dict(r) for r in c.execute("SELECT * FROM duplicate_plan")}
    result={}
    for digest,m in grouped.items():
        p=plans.get(digest);sig=duplicate_plan.signature(m)
        valid=bool(p and p["membership_hash"]==sig and any(x["id"]==p["representative_id"] for x in m))
        # Require explicit resolution of duplicates; never silently discard a manual choice.
        state="ready" if len(m)==1 or valid else "needs_plan"
        rep=p["representative_id"] if valid else duplicate_plan.preferred(m)
        qualities={x["upload_quality"] for x in m}
        if len(qualities)!=1 or not qualities <= {"original","storage_saver"}:state="quality_conflict"
        if not all(x["album_confirmed"] and x["album_name"] for x in m):
            state="album_unconfirmed" if state=="ready" else state
        chosen=next(x for x in m if x["id"]==rep)
        # Include representative selection in version signature.
        version=hashlib.sha256((sig+":"+str(rep)).encode()).hexdigest()
        result[digest]={"digest":digest,"representative_id":rep,"bytes":chosen["bytes"],
           "quality":chosen["upload_quality"],"signature":version,"state":state,
           "members":m,"intents":duplicate_plan.intents(m)}
    return result

def summary(c, current=None):
    if current is None:current=snapshot(c)
    stored={r["digest"]:dict(r) for r in c.execute("SELECT * FROM content_tasks")}
    simulations={r["digest"]:dict(r) for r in c.execute("SELECT * FROM content_task_simulation")}
    saved_intents={}
    for r in c.execute("SELECT * FROM content_task_intents ORDER BY digest,source_id"):
        row=dict(r);row["member_ids"]=json.loads(row["member_ids"])
        saved_intents.setdefault(row["digest"],[]).append(row)
    counts={};items=[]
    for digest,d in current.items():
        task=stored.pop(digest,None)
        state=d["state"]
        if task:
            state="cancelled" if task["state"]=="cancelled" else task["state"] if task["signature"]==d["signature"] and state=="ready" else "stale"
        counts[state]=counts.get(state,0)+1
        simulation=simulations.get(digest)
        sim_valid=bool(simulation and task and simulation["signature"]==task["signature"]==d["signature"] and state=="prepared")
        items.append({"signature":d["signature"],"simulation":simulation["state"] if sim_valid else None,
             "simulation_attempts":simulation["attempts"] if sim_valid else 0,"can_prepare":d["state"]=="ready" and (not task or task["state"]!="paused"),
             "digest":digest,"representative_id":d["representative_id"],"bytes":d["bytes"],"quality":d["quality"],
             "state":state,"member_count":len(d["members"]),"intent_count":len(d["intents"]),
             "intents":d["intents"],"saved_intents":saved_intents.get(digest,[])})
    for digest,t in stored.items():
        state="cancelled" if t["state"]=="cancelled" else "stale"
        counts[state]=counts.get(state,0)+1
        items.append({"signature":t["signature"],"can_prepare":False,"simulation":None,"simulation_attempts":0,"digest":digest,"representative_id":t["representative_id"],"bytes":t["bytes"],"quality":t["quality"],
           "state":state,"member_count":0,"intent_count":0,"intents":[],"saved_intents":saved_intents.get(digest,[])})
    eligible=[x for x in items if x["can_prepare"] and x["state"] in ("ready","cancelled","stale")]
    return {"prepare_count":len(eligible),"prepare_version":prepare_version(eligible),"counts":counts,"distinct_contents":len(current),"local_files":sum(len(d["members"]) for d in current.values()),
            "intent_count":sum(len(d["intents"]) for d in current.values()),"stored_tasks":len(items)-sum(1 for x in items if x["state"] in ("ready","needs_plan","album_unconfirmed","quality_conflict")),
            "legacy_queue_changed":False,"transport_enabled":False,"items":items}

def prepare_version(items):
    return hashlib.sha256(json.dumps(sorted((x["digest"],x["signature"],x["state"]) for x in items),separators=(",",":")).encode()).hexdigest()

def prepare_all(c,error,version):
    # One explicit approval, fixed snapshot, bounded batches, one transaction.
    # A failure rolls back all writes through the Store connection.
    current=snapshot(c)
    preview=summary(c,current)
    eligible=[x for x in preview["items"] if x["can_prepare"] and x["state"] in ("ready","cancelled","stale")]
    if not isinstance(version,str) or version!=preview["prepare_version"]:
        raise error("预览已变化，请刷新后重新确认")
    if not eligible:raise error("没有可以准备的任务")
    if len(eligible)>10000:raise error("本次超过10000项，请先缩小来源范围")
    batches=[]
    for i in range(0,len(eligible),60):
        batch=eligible[i:i+60]
        apply(c,"prepare",error,[x["digest"] for x in batch],{x["digest"]:x["signature"] for x in batch},current=current,return_summary=False)
        batches.append(len(batch))
    return {"prepared":len(eligible),"batches":batches,"bytes":sum(x["bytes"] for x in eligible),"transport_enabled":False}

def apply(c,mode,error,digests=None,versions=None,*,current=None,return_summary=True):
    if mode not in ("prepare","pause","resume","cancel","simulate_failure","simulate_retry"):raise error("无效的本地任务操作")
    if not isinstance(digests,list) or not digests or len(digests)>60:raise error("请选择1–60项内容")
    if any(not isinstance(x,str) or not re.fullmatch("[0-9a-f]{64}",x) for x in digests):raise error("无效内容指纹")
    if not isinstance(versions,dict) or set(versions)!=set(digests):
        raise error("请刷新任务预览，提交准确的确认版本")
    if current is None:current=snapshot(c)
    for digest in sorted(set(digests)):
        d=current.get(digest)
        old=c.execute("SELECT * FROM content_tasks WHERE digest=?",(digest,)).fetchone()
        version=d["signature"] if d else old["signature"] if old else None
        if not version or versions[digest]!=version:
            raise error("确认后内容或相册已发生变化，请重新刷新")
        if mode in ("simulate_failure","simulate_retry"):
            if not d or d["state"]!="ready" or not old or old["state"]!="prepared" or old["signature"]!=d["signature"]:
                raise error("只能模拟已准备且未失效的任务")
            sim=c.execute("SELECT * FROM content_task_simulation WHERE digest=?",(digest,)).fetchone()
            if sim and sim["signature"]!=d["signature"]:sim=None
            if mode=="simulate_retry" and (not sim or sim["state"]!="simulated_failed"):
                raise error("没有待模拟重试的失败任务")
            if mode=="simulate_failure" and sim and sim["state"]=="simulated_failed":continue
            state="simulated_failed" if mode=="simulate_failure" else "simulated_pass"
            c.execute("""INSERT INTO content_task_simulation VALUES(?,?,?,?,?)
              ON CONFLICT(digest) DO UPDATE SET signature=excluded.signature,state=excluded.state,
              attempts=excluded.attempts,updated_at=excluded.updated_at""",
              (digest,d["signature"],state,(sim["attempts"] if sim else 0)+1,time.time()))
        elif mode=="prepare":
            if not d or d["state"]!="ready":raise error("内容方案、画质或相册未确认，请刷新")
            if old and old["signature"]==d["signature"] and old["state"]=="prepared":continue
            if old and old["state"]=="paused":raise error("已暂停任务请使用恢复操作")
            ts=time.time()
            c.execute("""INSERT INTO content_tasks VALUES(?,?,?,?,?,'prepared',?,?)
                ON CONFLICT(digest) DO UPDATE SET representative_id=excluded.representative_id,bytes=excluded.bytes,
                quality=excluded.quality,signature=excluded.signature,state='prepared',updated_at=excluded.updated_at""",
                (digest,d["representative_id"],d["bytes"],d["quality"],d["signature"],ts,ts))
            c.execute("DELETE FROM content_task_simulation WHERE digest=?",(digest,))
            c.execute("DELETE FROM content_task_intents WHERE digest=?",(digest,))
            for intent in d["intents"]:
                row=next(x for x in d["members"] if x["source_id"]==intent["source_id"])
                c.execute("INSERT INTO content_task_intents VALUES(?,?,?,?,?,?)",(digest,intent["source_id"],intent["album_name"],
                           row["album_key"],intent["quality"],json.dumps(intent["member_ids"])))
        else:
            if not old:raise error("任务尚未建立")
            if mode=="resume" and (not d or d["state"]!="ready" or old["signature"]!=d["signature"]):raise error("任务已失效，请重新核对")
            expected={"pause":"prepared","resume":"paused","cancel":None}[mode]
            target={"pause":"paused","resume":"prepared","cancel":"cancelled"}[mode]
            if old["state"]==target:continue
            if expected and old["state"]!=expected:raise error("任务状态不允许该操作")
            c.execute("UPDATE content_tasks SET state=?,updated_at=? WHERE digest=?",(target,time.time(),digest))
        c.execute("INSERT INTO content_task_events(digest,action,at) VALUES(?,?,?)",(digest,mode,time.time()))
    return summary(c) if return_summary else None
