"""Durable local inventory prototype. No upload or production queue access."""
import hashlib
import os
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from webui.scan_budget import ScanPolicy, BatchBudget, READ_CHUNK_BYTES

def stamp(s):
    return (s.st_dev,s.st_ino,s.st_mode,s.st_size,s.st_mtime_ns,s.st_ctime_ns)

def dir_stamp(s):
    return (s.st_dev,s.st_ino,s.st_mode,s.st_mtime_ns,s.st_ctime_ns)

class ScanJournal:
    """Single-owner journal. Replay an interrupted directory idempotently.

    A changed directory or unreadable file is an incomplete run, never a
    successful partial result. The caller owns scheduler and queue integration.
    """
    def __init__(self, db, policy=None, wall=time.time, clock=time.monotonic):
        self.policy = policy or ScanPolicy()
        self.wall, self.clock = wall, clock
        self.db=sqlite3.connect(db)
        self.db.row_factory=sqlite3.Row
        self.iterator=None
        self.iterator_key=None
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS scan_runs(
          id TEXT PRIMARY KEY, root TEXT NOT NULL, state TEXT NOT NULL,
          approved INTEGER NOT NULL DEFAULT 0, deadline REAL,
          error TEXT, root_dev INTEGER, root_ino INTEGER,
          confirm_entries INTEGER, confirm_seconds INTEGER);
        CREATE TABLE IF NOT EXISTS scan_dirs(
          run TEXT,path TEXT,dev INTEGER,ino INTEGER,mode INTEGER,mtime INTEGER,ctime INTEGER,
          done INTEGER DEFAULT 0,PRIMARY KEY(run,path));
        CREATE TABLE IF NOT EXISTS scan_entries(
          run TEXT,path TEXT,dev INTEGER,ino INTEGER,mode INTEGER,size INTEGER,mtime INTEGER,ctime INTEGER,
          result TEXT,digest TEXT,read_bytes INTEGER DEFAULT 0,PRIMARY KEY(run,path));
        CREATE TABLE IF NOT EXISTS scan_batches(
          run TEXT,n INTEGER,items INTEGER,estimated_bytes INTEGER,read_bytes INTEGER,elapsed REAL,reason TEXT,
          PRIMARY KEY(run,n));
        """)
        self.db.commit()

    def close(self):
        self._close_iterator()
        self.db.close()

    def _close_iterator(self):
        if self.iterator is not None:
            self.iterator.close()
        self.iterator=None
        self.iterator_key=None

    def create(self, root):
        root=Path(root).absolute()
        s=root.lstat()
        if root.resolve()!=root or not stat.S_ISDIR(s.st_mode):
            raise ValueError("source must be a real directory")
        rid=uuid.uuid4().hex
        with self.db:
            self.db.execute("INSERT INTO scan_runs VALUES(?,?,'enumerating',0,NULL,NULL,?,?,?,?)",
                            (rid,str(root),s.st_dev,s.st_ino,self.policy.confirm_entries,self.policy.confirm_seconds))
            self.db.execute("INSERT INTO scan_dirs(run,path,dev,ino,mode,mtime,ctime) VALUES(?,?,?,?,?,?,?)",
                            (rid,".",*dir_stamp(s)))
        return rid

    def status(self,rid):
        row=self.db.execute("SELECT * FROM scan_runs WHERE id=?",(rid,)).fetchone()
        if row is None: raise ValueError("unknown run")
        r=dict(row)
        r["discovered"],r["processed"],r["read_bytes"]=self.db.execute(
            "SELECT COUNT(*),COUNT(result),COALESCE(SUM(read_bytes),0) FROM scan_entries WHERE run=?",(rid,)).fetchone()
        r["batches"]=[dict(x) for x in self.db.execute(
            "SELECT n,items,estimated_bytes,read_bytes,elapsed,reason FROM scan_batches WHERE run=? ORDER BY n",(rid,))]
        r["seconds"]=max(0,int((r["deadline"] or 0)-self.wall()+.999))
        r["counts"]={x[0]:x[1] for x in self.db.execute(
            "SELECT result,COUNT(*) FROM scan_entries WHERE run=? AND result IS NOT NULL GROUP BY result",(rid,))}
        return r

    def decide(self,rid,decision):
        if decision not in ("pause","continue"): raise ValueError("invalid decision")
        with self.db:
            updated=self.db.execute(
                "UPDATE scan_runs SET state=?,approved=?,deadline=NULL WHERE id=? AND state IN ('confirm','paused')",
                ("paused" if decision=="pause" else "enumerating",int(decision=="continue"),rid))
            if updated.rowcount!=1: raise ValueError("no pending confirmation")
        return self.status(rid)

    def _fail(self,rid,error):
        self._close_iterator()
        with self.db:
            self.db.execute("UPDATE scan_runs SET state='incomplete',error=? WHERE id=?",(str(error),rid))

    def _root(self,r):
        root=Path(r["root"]);s=root.lstat()
        if root.resolve()!=root or not stat.S_ISDIR(s.st_mode) or (s.st_dev,s.st_ino)!=(r["root_dev"],r["root_ino"]):
            raise OSError("source identity changed")
        return root

    def _check_dir(self,root,d):
        p=root/d["path"]
        if p.resolve()!=p: raise OSError("directory path changed")
        if dir_stamp(p.lstat())!=tuple(d[k] for k in ("dev","ino","mode","mtime","ctime")):
            raise OSError("directory changed during scan")
        return p

    def enumerate_step(self,rid):
        r=self.status(rid)
        if r["state"]=="confirm" and self.wall()>=r["deadline"]:
            r=self.decide(rid,"continue")
        if r["state"]!="enumerating": return r
        try:
            root=self._root(r)
            d=self.db.execute("SELECT * FROM scan_dirs WHERE run=? AND done=0 ORDER BY path LIMIT 1",(rid,)).fetchone()
            if d is None:
                with self.db:self.db.execute("UPDATE scan_runs SET state='processing' WHERE id=?",(rid,))
                return self.status(rid)
            path=self._check_dir(root,d)
            key=(rid,d["path"])
            if key!=self.iterator_key:
                self._close_iterator()
                self.iterator=os.scandir(path)
                self.iterator_key=key
            start=self.clock()
            count=0
            discovered=r["discovered"]
            with self.db:
                while count<self.policy.batch_entries and (count==0 or self.clock()-start<self.policy.batch_seconds):
                    try:e=next(self.iterator)
                    except StopIteration:
                        self._check_dir(root,d)
                        self.db.execute("UPDATE scan_dirs SET done=1 WHERE run=? AND path=?",key)
                        self._close_iterator()
                        break
                    count+=1
                    if e.name.startswith("."):continue
                    s=e.stat(follow_symlinks=False)
                    rel=(Path(d["path"])/e.name).as_posix()
                    if stat.S_ISDIR(s.st_mode):
                        if not e.name.endswith((".app",".photoslibrary")):
                            self.db.execute("INSERT OR IGNORE INTO scan_dirs(run,path,dev,ino,mode,mtime,ctime) VALUES(?,?,?,?,?,?,?)",
                                            (rid,rel,*dir_stamp(s)))
                        continue
                    added=self.db.execute("INSERT OR IGNORE INTO scan_entries(run,path,dev,ino,mode,size,mtime,ctime) VALUES(?,?,?,?,?,?,?,?)",
                                          (rid,rel,*stamp(s))).rowcount
                    discovered+=added
                    if discovered>r["confirm_entries"] and not r["approved"]:
                        self.db.execute("UPDATE scan_runs SET state='confirm',deadline=? WHERE id=?",
                                        (self.wall()+r["confirm_seconds"],rid))
                        break
                self._check_dir(root,d)
            return self.status(rid)
        except (OSError,ValueError) as exc:
            self._fail(rid,exc)
            return self.status(rid)

    def process_step(self,rid,media_extensions,min_size=10240):
        r=self.status(rid)
        if r["state"]!="processing":return r
        budget=BatchBudget(self.policy,self.clock)
        try:
            root=self._root(r)
            rows=self.db.execute("SELECT * FROM scan_entries WHERE run=? AND result IS NULL ORDER BY path LIMIT ?",
                                 (rid,self.policy.batch_entries)).fetchall()
            if not rows:
                return self.verify(rid)
            reason="entries"
            with self.db:
                for row in rows:
                    f=root/row["path"]
                    eligible=(stat.S_ISREG(row["mode"]) and f.suffix.lower().lstrip(".") in media_extensions
                              and row["size"]>=min_size)
                    estimate=row["size"] if eligible else 0
                    stop=budget.stop_reason(estimate)
                    if stop:
                        reason=stop
                        break
                    expected=tuple(row[k] for k in ("dev","ino","mode","size","mtime","ctime"))
                    if stamp(f.lstat())!=expected:raise OSError("file changed during scan")
                    digest=None;read_bytes=0
                    if eligible:
                        if f.resolve()!=f:raise OSError("file path changed")
                        fd=os.open(f,os.O_RDONLY | getattr(os,"O_NOFOLLOW",0) | getattr(os,"O_NONBLOCK",0))
                        with os.fdopen(fd,"rb") as h:
                            if stamp(os.fstat(h.fileno()))!=expected:raise OSError("file identity changed")
                            sha=hashlib.sha256()
                            while chunk:=h.read(READ_CHUNK_BYTES):
                                sha.update(chunk);read_bytes+=len(chunk)
                            if stamp(os.fstat(h.fileno()))!=expected or read_bytes!=row["size"]:
                                raise OSError("file changed while hashing")
                        if stamp(f.lstat())!=expected:raise OSError("file changed after hashing")
                        digest=sha.hexdigest()
                    self.db.execute("UPDATE scan_entries SET result=?,digest=?,read_bytes=? WHERE run=? AND path=?",
                                    ("media" if eligible else "filtered",digest,read_bytes,rid,row["path"]))
                    budget.record(estimate,read_bytes)
                remaining=self.db.execute("SELECT 1 FROM scan_entries WHERE run=? AND result IS NULL LIMIT 1",(rid,)).fetchone()
                if not remaining:reason="complete"
                elif budget.count==1 and budget.estimated>self.policy.batch_bytes:reason="oversize"
                self.db.execute("INSERT INTO scan_batches VALUES(?,?,?,?,?,?,?)",
                                (rid,len(r["batches"])+1,budget.count,budget.estimated,budget.read_bytes,self.clock()-budget.start,reason))
            return self.status(rid)
        except (OSError,ValueError) as exc:
            self._fail(rid,exc)
            return self.status(rid)

    def verify(self,rid):
        r=self.status(rid)
        if r["state"]!="processing":return r
        try:
            root=self._root(r)
            if r["processed"]!=r["discovered"]:raise OSError("unfinished entries")
            for d in self.db.execute("SELECT * FROM scan_dirs WHERE run=?",(rid,)):
                if not d["done"]:raise OSError("unfinished directory")
                self._check_dir(root,d)
            for e in self.db.execute("SELECT * FROM scan_entries WHERE run=?",(rid,)):
                f=root/e["path"]
                if stamp(f.lstat())!=tuple(e[k] for k in ("dev","ino","mode","size","mtime","ctime")):
                    raise OSError("file changed before verification")
            with self.db:self.db.execute("UPDATE scan_runs SET state='complete' WHERE id=?",(rid,))
        except (OSError,ValueError) as exc:self._fail(rid,exc)
        return self.status(rid)
