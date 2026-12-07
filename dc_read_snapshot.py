"""Run legacy temporal snapshot on a disposable in-memory copy only."""
import sqlite3
from contextlib import closing
from business_dates import _business_date_key


def protected_report_snapshot(con, cutoff, warnings, calculator, **kwargs):
    # backup() from a write transaction can hang. All current callers are readers.
    # Do not invoke from a transaction that has pending writes.
    if con.execute('PRAGMA database_list').fetchone() is None:
        raise RuntimeError('SNAPSHOT_CONNECTION_UNAVAILABLE')
    with closing(sqlite3.connect(':memory:')) as scratch:
        scratch.row_factory = sqlite3.Row
        scratch.create_function('business_date_key', 1, _business_date_key, deterministic=True)
        con.backup(scratch)
        # The legacy calculator may temporarily prune rows to compute as-of balances.
        # Only the disposable copy is modified; never change the production schema.
        for row in scratch.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'dc_patoq_*'").fetchall():
            name = row[0].replace('"', '""')
            scratch.execute('DROP TRIGGER "'+name+'"')
        scratch.commit()
        return calculator(scratch, cutoff, warnings, **kwargs)
