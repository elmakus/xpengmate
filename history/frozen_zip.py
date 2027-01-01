"""Keep a bounded private copy while a multi-stage import validates and uses a ZIP."""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory


def copy_zip(source, folder, limit):
    source=Path(source)
    path=Path(folder)/source.name
    total=0
    digest=sha256()
    from export_inbox import published_identity
    expected=published_identity(source)
    try:
        with source.open("rb") as reader,path.open("xb") as output:
            for chunk in iter(lambda:reader.read(1024*1024),b""):
                total+=len(chunk)
                if total>limit:
                    raise ValueError("source_snapshot_size_limit")
                output.write(chunk)
                digest.update(chunk)
        if expected is not None and (total,digest.hexdigest()) != expected:
            raise ValueError("published_batch_changed")
    except (OSError,ValueError):
        path.unlink(missing_ok=True)
        raise
    path.chmod(0o400)
    return path,total,digest.hexdigest()


@contextmanager
def optional_copy(source):
    if not source:
        yield None
        return
    with TemporaryDirectory(prefix="xpeng-archive-") as folder:
        path,_,_=copy_zip(source,folder,1024**3)
        yield str(path)
