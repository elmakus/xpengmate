"""One PostgreSQL session owns all application history mutations for a run (not the live logger)."""
from contextlib import contextmanager

import psycopg

# Two-int PostgreSQL application namespace, local to this database.
LOCK = (1481657671, 1)

class WriterBusy(RuntimeError):
    pass

@contextmanager
def writer(dsn, conn=None):
    if conn is not None:
        if not conn.execute("""
            SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()
            AND classid=%s AND objid=%s AND objsubid=2 AND granted
        """, LOCK).fetchone():
            raise ValueError("this connection does not own the history writer lock")
        yield conn
        return
    # Autocommit keeps identity/coverage reads out of long-lived transactions. Each
    # required stage below opens its own explicit transaction on this exact session.
    with psycopg.connect(dsn,autocommit=True) as owned:
        if not owned.execute("SELECT pg_try_advisory_lock(%s,%s)",LOCK).fetchone()[0]:
            raise WriterBusy("history import busy; retry")
        try:
            yield owned
        finally:
            if not owned.closed:
                owned.execute("SELECT pg_advisory_unlock(%s,%s)",LOCK)
