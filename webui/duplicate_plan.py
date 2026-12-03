"""Reversible local exact-content backup planning; no file or queue mutations."""
import hashlib
import json
import time
import re

SCOPE = """FROM jobs j JOIN sources s ON s.id=j.source_id
WHERE j.status='pending_review' AND j.file_available=1 AND s.archived=0
AND s.ui_visibility='visible' AND length(j.digest)=64"""
FIELDS = """j.id,j.digest,j.name,j.path,j.bytes,j.source_id,j.mtime_ns,j.ctime_ns,
s.album_name,s.album_confirmed,s.album_key,s.upload_quality"""

def initialize(c):
    c.execute("""CREATE TABLE IF NOT EXISTS duplicate_plan(
       digest TEXT PRIMARY KEY, representative_id INTEGER NOT NULL,
       membership_hash TEXT NOT NULL, members_json TEXT NOT NULL,
       selected_at REAL NOT NULL)""")

def members(c,digest):
    return [dict(r) for r in c.execute("SELECT "+FIELDS+" "+SCOPE+
       " AND j.digest=? ORDER BY j.id",(digest,))]

def signature(rows):
    # Include source and album intent, quality, path and cached file version.
    # A stale choice never becomes an implicit approval.
    return hashlib.sha256(json.dumps(rows,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()

def preferred(rows):
    # Prefer original quality and stable lowest ID. Do not delete alternatives.
    return min(rows,key=lambda r:(r["upload_quality"]!="original",r["source_id"],r["id"]))["id"]

def intents(rows):
    d={}
    for row in rows:
        sid=row["source_id"]
        if sid not in d:
            d[sid]={"source_id":sid,"album_name":row["album_name"],"album_confirmed":bool(row["album_confirmed"]),
                    "quality":row["upload_quality"],"member_ids":[]}
        d[sid]["member_ids"].append(row["id"])
    return list(d.values())

def groups(c):
    return [dict(r) for r in c.execute("SELECT j.digest,COUNT(*) n,MIN(j.bytes) bytes,COUNT(DISTINCT j.source_id) source_count "+SCOPE+" GROUP BY j.digest HAVING COUNT(*)>1 ORDER BY j.digest")]

def summary(c):
    group_list=groups(c)
    plans={r["digest"]:dict(r) for r in c.execute("SELECT * FROM duplicate_plan")}
    valid=0;stale=0;selected_extra=0;selected_bytes=0;multiple=0;details=[]
    for g in group_list:
        rows=members(c,g["digest"]);p=plans.pop(g["digest"],None)
        valid_choice=bool(p and p["membership_hash"]==signature(rows) and any(r["id"]==p["representative_id"] for r in rows))
        if valid_choice:
            valid+=1;selected_extra+=g["n"]-1;selected_bytes+=(g["n"]-1)*g["bytes"]
        elif p:stale+=1
        if g["source_count"]>1:multiple+=1
        details.append({**g,"recommended_id":preferred(rows),"representative_id":p["representative_id"] if valid_choice else None,
                        "state":"planned" if valid_choice else "stale" if p else "unplanned","intents":intents(rows)})
    count,amount=c.execute("SELECT COUNT(*),COALESCE(SUM(j.bytes),0) "+SCOPE).fetchone()
    extra=sum(g["n"]-1 for g in group_list);extra_bytes=sum((g["n"]-1)*g["bytes"] for g in group_list)
    return {"groups":len(group_list),"planned":valid,"stale":stale+len(plans),"extra":extra,"extra_bytes":extra_bytes,
            "pending":count,"pending_bytes":amount,"unique":count-extra,"unique_bytes":amount-extra_bytes,
            "selected_extra":selected_extra,"selected_bytes":selected_bytes,"cross_source_groups":multiple,
            "details":details,"cloud_album_attach_supported":False,"queue_changed":False}

def apply(c,mode,error,digest=None,job_id=None):
    if mode not in ("smart","manual","reset","reset_group"):raise error("无效的去重计划操作")
    if mode=="reset":
        c.execute("DELETE FROM duplicate_plan")
    elif mode=="reset_group":
        if not isinstance(digest,str) or not re.fullmatch("[0-9a-f]{64}",digest):raise error("无效的内容指纹")
        c.execute("DELETE FROM duplicate_plan WHERE digest=?",(digest,))
    else:
        if mode=="manual" and (not isinstance(digest,str) or not re.fullmatch("[0-9a-f]{64}",digest)):raise error("无效的内容指纹")
        targets=[digest] if mode=="manual" else [r["digest"] for r in groups(c)]
        if mode=="smart":
            c.execute("DELETE FROM duplicate_plan")
        for key in targets:
            rows=members(c,key)
            if len(rows)<2:raise error("重复组已发生变化，请刷新")
            selected=int(job_id) if mode=="manual" else preferred(rows)
            if not any(r["id"]==selected for r in rows):raise error("代表文件不属于当前重复组")
            c.execute("""INSERT INTO duplicate_plan VALUES(?,?,?,?,?)
                ON CONFLICT(digest) DO UPDATE SET representative_id=excluded.representative_id,
                membership_hash=excluded.membership_hash,members_json=excluded.members_json,selected_at=excluded.selected_at""",
                (key,selected,signature(rows),json.dumps(intents(rows),ensure_ascii=False),time.time()))
    return summary(c)


def capture_valid_choices(c,source_id):
    """Capture only currently valid plans affected by the source settings."""
    out={}
    for r in c.execute("SELECT DISTINCT digest FROM jobs WHERE source_id=? AND status='pending_review'",(source_id,)):
        digest=r[0]
        plan=c.execute("SELECT * FROM duplicate_plan WHERE digest=?",(digest,)).fetchone()
        if not plan:continue
        rows=members(c,digest)
        if len(rows)>1 and plan["membership_hash"]==signature(rows) and any(x["id"]==plan["representative_id"] for x in rows):
            out[digest]=(dict(plan),rows)
    return out

def renew_valid_choices(c,captured,source_id):
    """Refresh album intent metadata only; never silently replace a representative."""
    refreshed=0
    for digest,(plan,before) in captured.items():
        after=members(c,digest)
        def unchanged_fields(rows):
            return [{k:v for k,v in r.items() if k not in ("album_name","album_confirmed","upload_quality") or r["source_id"]!=source_id} for r in rows]
        if len(after)<2 or unchanged_fields(before)!=unchanged_fields(after):continue
        c.execute("UPDATE duplicate_plan SET membership_hash=?,members_json=? WHERE digest=? AND representative_id=?",
                  (signature(after),json.dumps(intents(after),ensure_ascii=False),digest,plan["representative_id"]))
        refreshed+=1
    return refreshed
