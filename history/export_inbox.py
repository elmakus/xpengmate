"""Immutable ZIP batches. Only a single directory rename makes a complete batch visible."""
import contextlib
import fcntl
import hashlib
import json
import lzma
import os
from pathlib import Path
import shutil
import tempfile
import uuid
import zipfile
import zlib

MAX_FILES = 16
MAX_FILE_BYTES = 1024**3
MAX_BATCH_BYTES = 2*MAX_FILE_BYTES
MAX_EXPANDED_BYTES = 4*MAX_FILE_BYTES

# ZIP directory/stream failures from the supported stdlib codecs. BZIP2 uses OSError.
ZIP_READ_ERRORS = (zipfile.BadZipFile, EOFError, zlib.error, lzma.LZMAError)

class NameConflict(ValueError):
    pass

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def _manifest(directory):
    return json.loads((directory / "manifest.json").read_text())

def batches(root):
    return sorted(p for p in root.glob("batch-*") if p.is_dir() and (p / "manifest.json").is_file())

def published_identity(path):
    if not path.parent.name.startswith("batch-"):
        return None
    entries=[e for e in _manifest(path.parent) if e.get("owns") and e.get("name")==path.name]
    if len(entries)!=1 or not isinstance(entries[0].get("size"),int) or not isinstance(entries[0].get("sha256"),str):
        raise ValueError("invalid published manifest")
    return entries[0]["size"],entries[0]["sha256"]

def owned_files(directory):
    return [directory / e["name"] for e in _manifest(directory) if e["owns"]]

def verified_files(batch):
    # Verify only the claimed batch, not every retained archive in the library.
    for entry in _manifest(batch):
        if not entry["owns"]:
            continue
        path = batch / entry["name"]
        if (path.parent != batch or path.is_symlink() or not path.is_file()
                or path.stat().st_size != entry["size"]):
            raise ValueError("published batch contents changed")
        with path.open("rb") as source:
            if hashlib.file_digest(source,"sha256").hexdigest() != entry["sha256"]:
                raise ValueError("published batch contents changed")
        yield path

def legacy_files(root):
    return sorted(p for p in root.glob("*") if p.suffix.lower()==".zip" and p.is_file() and not p.is_symlink())

def committed_files(root):
    yield from legacy_files(root)
    for directory in batches(root):
        yield from owned_files(directory)

@contextlib.contextmanager
def locked(path):
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle

def clean_stages(root):
    if not root.is_dir():
        return
    with locked(root / ".inbox.lock"):
        for stage in root.glob(".stage-*"):
            with (stage / ".active").open("a+b") as lock:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                shutil.rmtree(stage)

@contextlib.contextmanager
def stage_batch(root):
    root.mkdir(parents=True,exist_ok=True)
    with locked(root / ".inbox.lock"):
        stage=Path(tempfile.mkdtemp(dir=root,prefix=".stage-"))
        active=(stage / ".active").open("a+b")
        fcntl.flock(active,fcntl.LOCK_EX)
    try:
        yield stage
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        active.close()

def validate_zip(path):
    with zipfile.ZipFile(path) as archive:
        members=archive.infolist()
        if not members or len(members)>1024 or sum(x.file_size for x in members)>MAX_EXPANDED_BYTES:
            raise ValueError("ZIP expansion exceeds permitted size or member count")
        if len({entry.filename for entry in members}) != len(members):
            raise ValueError("ambiguous duplicate ZIP member")
        if archive.testzip() is not None:
            raise ValueError("incomplete ZIP data")

def publish(root,stage,entries):
    with locked(root / ".inbox.lock"):
        names, hashes={},set()
        for directory in batches(root):
            for existing in _manifest(directory):
                names[existing["name"]]=existing["sha256"]
                hashes.add(existing["sha256"])
        for legacy in legacy_files(root):
            with legacy.open("rb") as handle:
                digest=hashlib.file_digest(handle,"sha256").hexdigest()
            names[legacy.name]=digest
            hashes.add(digest)
        new_entries=[]
        for row in entries:
            name, digest=row["name"],row["sha256"]
            if name in names and names[name]!=digest:
                raise NameConflict("a filename is already associated with different contents")
            if name in names:
                (stage/name).unlink()
                continue
            owns=digest not in hashes
            if not owns:
                (stage/name).unlink()
            new_entries.append(dict(row, owns=owns))
            names[name]=digest
            hashes.add(digest)
        if not new_entries:
            return None
        with (stage/"manifest.json").open("x") as out:
            json.dump(new_entries,out)
            out.flush()
            os.fsync(out.fileno())
        fsync_dir(stage)
        final=root/("batch-"+uuid.uuid4().hex)
        os.rename(stage,final)
        fsync_dir(root)
        return final if any(e["owns"] for e in new_entries) else None

@contextlib.contextmanager
def claim_batch(batch):
    with (batch / ".claim").open("a+b") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield not (batch/".done").exists()

def failed_batches(root):
    return sum(1 for path in root.glob("batch-*/.failed") if not (path.parent/".done").exists())

def mark_failed(batch):
    with (batch/".failed").open("ab") as out:
        os.fsync(out.fileno())
    fsync_dir(batch)

def mark_done(batch):
    with (batch/".done").open("wb") as out:
        os.fsync(out.fileno())
    (batch/".failed").unlink(missing_ok=True)
    fsync_dir(batch)
