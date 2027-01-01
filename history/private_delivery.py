"""Local adapter for trusted unattended delivery; not an HTTP endpoint.

The private pipeline supplies a private, pre-existing 0700 backup directory
and matching pg_dump/pg_restore CLIs. Credentials are not passed on argv.
"""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from export_inbox import (MAX_BATCH_BYTES, MAX_FILE_BYTES, MAX_FILES, committed_files, fsync_dir,
                          publish, stage_batch, validate_zip)
from export_import import import_exports
from export_parser import validate_destinations
from history_writer import writer

def backup(conn, directory):
    directory=Path(directory).resolve(strict=True)
    st=directory.stat()
    if not directory.is_dir() or st.st_uid!=os.geteuid() or stat.S_IMODE(st.st_mode)&0o077:
        raise ValueError("an owned private backup directory is required")
    params=conn.info.get_parameters()
    env={**os.environ,"PGDATABASE":conn.info.dbname,"PGUSER":conn.info.user,
         "PGHOST":conn.info.host,"PGPORT":str(conn.info.port)}
    if conn.info.password:
        env["PGPASSWORD"]=conn.info.password
    # libpq connection parameters (not just host/port) must match the writer, including TLS.
    for key,variable in (("sslmode","PGSSLMODE"),("sslrootcert","PGSSLROOTCERT"),
                         ("sslcert","PGSSLCERT"),("sslkey","PGSSLKEY"),("target_session_attrs","PGTARGETSESSIONATTRS")):
        if params.get(key):
            env[variable]=params[key]
    with tempfile.NamedTemporaryFile(dir=directory,suffix=".partial",delete=False) as f:
        tmp=Path(f.name)
        try:
            subprocess.run(["pg_dump","--no-password","--format=custom"],stdout=f,stderr=subprocess.DEVNULL,
                           check=True,env=env)
            f.flush();os.fsync(f.fileno())
            # Decompress/read the whole archive; a readable TOC alone is not verification.
            subprocess.run(["pg_restore","--file",os.devnull,str(tmp)],stderr=subprocess.DEVNULL,check=True,env=env)
            final=tmp.with_suffix(".dump")
            os.link(tmp,final)  # fail rather than overwrite
            fsync_dir(directory)
        finally:
            tmp.unlink(missing_ok=True)
    return final

def deliver(dsn,vin,kwh,paths,root,backup_dir):
    root=Path(root).resolve()
    if root==Path(backup_dir).resolve() or root in Path(backup_dir).resolve().parents:
        raise ValueError("private backups cannot live in the published inbox")
    if not 0<len(paths)<=MAX_FILES:
        raise ValueError("invalid private batch")
    with stage_batch(root) as staged:
        entries=[];total=0
        for original in map(Path,paths):
            if not original.is_file() or original.is_symlink() or original.suffix.lower()!=".zip":
                raise ValueError("regular ZIP input required")
            target=staged/original.name
            size=0;sha=hashlib.sha256()
            with original.open("rb") as src,target.open("xb") as dst:
                for piece in iter(lambda:src.read(1024*1024),b""):
                    size+=len(piece);total+=len(piece)
                    if size>MAX_FILE_BYTES or total>MAX_BATCH_BYTES:
                        raise ValueError("private delivery exceeds size limit")
                    dst.write(piece);sha.update(piece)
                dst.flush();os.fsync(dst.fileno())
            validate_zip(target)
            entries.append(dict(name=original.name,sha256=sha.hexdigest(),size=size))
        with writer(dsn) as conn:
            validate_destinations(conn,[str(staged/i["name"]) for i in entries],vin)
            backup(conn,backup_dir)
            publish(root,staged,entries)
            files=list(committed_files(root))
            wanted={row["sha256"] for row in entries}
            # Aliases may refer to an earlier immutable batch's filename.
            matched=[];seen=set()
            for p in files:
                with p.open("rb") as f:
                    digest=hashlib.file_digest(f,"sha256").hexdigest()
                    if digest in wanted:
                        seen.add(digest)
                        matched.append(str(p))
            if seen!=wanted:
                raise RuntimeError("committed batch not discoverable")
            return import_exports(dsn,vin,kwh,matched,conn=conn,retained=list(map(str,files)))
