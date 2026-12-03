"""Stable local macOS volume identity. Network shares retain explicit path registration."""
import plistlib
import subprocess
import sys
import uuid
from pathlib import Path

def volume_identity(path):
    path=Path(path)
    if sys.platform!="darwin" or len(path.parts)<3 or path.parts[1]!="Volumes":
        return None
    mount=Path(*path.parts[:3])
    try:
        r=subprocess.run(["/usr/sbin/diskutil","info","-plist",str(mount)],capture_output=True,timeout=3,check=True)
        info=plistlib.loads(r.stdout)
        if Path(info["MountPoint"])!=mount or not info.get("VolumeUUID"):
            return None
        return str(uuid.UUID(info["VolumeUUID"])),path.relative_to(mount).as_posix()
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError,plistlib.InvalidFileException):
        return None

def initialize(c):
    c.execute("""CREATE TABLE IF NOT EXISTS source_identity(
        source_id INTEGER PRIMARY KEY, volume_uuid TEXT NOT NULL, relative_path TEXT NOT NULL,
        UNIQUE(volume_uuid,relative_path))""")

def register(c,path,identity,error):
    """Rebind a known volume-relative source only if paths do not collide.

    History paths remain immutable audit records; current jobs retain their IDs.
    This operation must run in the same transaction as source registration.
    """
    prior=c.execute("SELECT id FROM sources WHERE path=?",(path,)).fetchone()
    if prior:
        saved=c.execute("SELECT volume_uuid,relative_path FROM source_identity WHERE source_id=?",(prior[0],)).fetchone()
        if saved and (not identity or tuple(saved)!=tuple(identity)):
            raise error("当前路径的磁盘身份与历史来源不一致；请勿覆盖原来源")
        if identity and not saved:
            other=c.execute("SELECT source_id FROM source_identity WHERE volume_uuid=? AND relative_path=?",identity).fetchone()
            if other and other[0]!=prior[0]:raise error("磁盘身份与其他历史来源冲突")
            if c.execute("SELECT 1 FROM jobs WHERE source_id=? LIMIT 1",(prior[0],)).fetchone():
                raise error("历史来源缺少磁盘身份；需人工核验后绑定，避免误合并")
        return prior[0]
    if not identity:return None
    known=c.execute("SELECT s.id,s.path FROM source_identity i JOIN sources s ON s.id=i.source_id WHERE i.volume_uuid=? AND i.relative_path=?",identity).fetchone()
    if not known:return None
    sid,old=known
    if Path(old).exists():raise error("原来源路径仍可访问；请先核查磁盘身份冲突")
    if c.execute("SELECT 1 FROM jobs WHERE source_id=? AND status='uploading'",(sid,)).fetchone():
        raise error("来源正在处理，不能重新绑定")
    if c.execute("SELECT 1 FROM scan_target t JOIN scan_session s ON s.id=t.session WHERE t.sid=? AND s.state IN ('running','confirm','paused')",(sid,)).fetchone():
        raise error("此来源存在未完成的扫描，请先完成或重新建立扫描")
    oldroot=Path(old);newroot=Path(path)
    changes=[]
    for row in c.execute("SELECT id,path FROM jobs WHERE source_id=?",(sid,)):
        try:new=str(newroot/Path(row["path"]).relative_to(oldroot))
        except ValueError:raise error("历史文件路径不一致，无法安全绑定")
        if c.execute("SELECT 1 FROM jobs WHERE path=? AND id!=?",(new,row["id"])).fetchone():
            raise error("目标路径已被其他索引使用，不能自动合并")
        changes.append((new,row["id"]))
    c.executemany("UPDATE jobs SET path=?,file_available=0 WHERE id=?",changes)
    c.execute("UPDATE sources SET path=?,upload_ready=0,availability='unknown' WHERE id=?",(path,sid))
    # Rebuild folder index on successful scan, keep historical event/versions.
    c.execute("DELETE FROM folder_index WHERE source_id=?",(sid,))
    return sid

def remember(c,sid,identity):
    if identity:c.execute("INSERT OR IGNORE INTO source_identity VALUES(?,?,?)",(sid,*identity))
