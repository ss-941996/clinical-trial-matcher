"""Apply a recruiting snapshot to copies of the previous catalog and FTS index."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from .current_data import normalize, sha
from .registry_json import studies


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)


def update_catalog(source, previous, target, source_bytes, monitor):
    staging = target.with_suffix('.incremental.sqlite')
    with closing(readonly(previous)) as old, closing(sqlite3.connect(staging, uri=True)) as db:
        old.backup(db)
        if dict(db.execute('SELECT key,value FROM state')).get('complete') != 'true':
            raise ValueError('Previous catalog import is incomplete')
        db.execute('CREATE TEMP TABLE seen(id TEXT PRIMARY KEY)')
        # Record byte sizes for accounting even if only the source JSON formatting changed.
        query = """INSERT INTO studies VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(trial_id) DO UPDATE SET
            (title,conditions,brief,detailed,eligibility,status,minimum,maximum,sex,updated,posted,countries,source_bytes)=
            (excluded.title,excluded.conditions,excluded.brief,excluded.detailed,excluded.eligibility,excluded.status,
             excluded.minimum,excluded.maximum,excluded.sex,excluded.updated,excluded.posted,excluded.countries,excluded.source_bytes)
            WHERE (title,conditions,brief,detailed,eligibility,status,minimum,maximum,sex,updated,posted,countries,source_bytes)
            IS NOT (excluded.title,excluded.conditions,excluded.brief,excluded.detailed,excluded.eligibility,excluded.status,
                    excluded.minimum,excluded.maximum,excluded.sex,excluded.updated,excluded.posted,excluded.countries,excluded.source_bytes)"""
        count = offset = 0
        pending = None
        with db:
            for count, (study, end) in enumerate(studies(source, with_offsets=True), 1):
                if pending:
                    db.execute(query, pending)
                row = normalize(study)
                db.execute('INSERT INTO seen VALUES (?)', (row[0],))
                pending = (*row, end-offset)
                offset = end
                if count % 256 == 0:
                    monitor.check()
                    monitor.update(imported=count)
            if pending is None:
                raise ValueError('Empty snapshot')
            db.execute(query, (*pending[:-1], pending[-1]+source_bytes-offset))
            db.execute('DELETE FROM studies WHERE trial_id NOT IN (SELECT id FROM seen)')
            db.execute("INSERT OR REPLACE INTO state VALUES ('imported',?)", (str(count),))
    staging.replace(target)


def phrases(conditions):
    return {phrase for name in json.loads(conditions)
            if (phrase := ' '.join(re.findall(r'[a-z0-9]+', name.lower()))) and len(phrase.split()) <= 10}


def update_index(directory, previous, expected_hash, metadata, monitor):
    source = previous / 'bm25.sqlite'
    if sha(source) != expected_hash:
        raise ValueError('Previous keyword index checksum mismatch')
    staging = directory / 'bm25.delta.sqlite'
    counts = dict(added=0, removed=0, text_updated=0, metadata_updated=0)
    vocab = Counter()
    with closing(readonly(source)) as old, closing(sqlite3.connect(staging, uri=True)) as db:
        old.backup(db)
        db.execute('ATTACH DATABASE ? AS fresh', ((directory/'catalog.sqlite').resolve().as_uri()+'?mode=ro',))
        db.execute('ATTACH DATABASE ? AS prior', ((previous/'catalog.sqlite').resolve().as_uri()+'?mode=ro',))
        with db:
            for trial, rowid, conditions in db.execute("""
                    SELECT i.trial_id,i.row_id,p.conditions FROM identities i
                    JOIN prior.studies p ON p.trial_id=i.trial_id
                    WHERE NOT EXISTS (SELECT 1 FROM fresh.studies n WHERE n.trial_id=i.trial_id AND n.status='RECRUITING')
                    ORDER BY i.trial_id""").fetchall():
                db.execute('DELETE FROM trials WHERE rowid=?', (rowid,))
                db.execute('DELETE FROM identities WHERE trial_id=?', (trial,))
                db.execute('DELETE FROM trial_metadata WHERE trial_id=?', (trial,))
                vocab.subtract(phrases(conditions))
                counts['removed'] += 1
            cursor = db.execute("""
                SELECT n.trial_id,n.title,n.conditions,n.brief,n.detailed,n.eligibility,
                       n.status,n.updated,n.minimum,n.maximum,n.sex,n.countries,
                       p.trial_id,p.conditions,
                       (p.title,p.conditions,p.brief,p.detailed,p.eligibility)
                          IS NOT (n.title,n.conditions,n.brief,n.detailed,n.eligibility) AS text_changed,
                       (p.updated,p.minimum,p.maximum,p.sex,p.countries)
                          IS NOT (n.updated,n.minimum,n.maximum,n.sex,n.countries) AS metadata_changed
                FROM fresh.studies n LEFT JOIN prior.studies p ON p.trial_id=n.trial_id AND p.status='RECRUITING'
                WHERE n.status='RECRUITING' AND (p.trial_id IS NULL OR text_changed OR metadata_changed)
                ORDER BY n.trial_id""")
            for row in cursor:
                monitor.check()
                trial, title, conditions, brief, detailed, eligibility = row[:6]
                old_id, old_conditions, text_changed, meta_changed = row[12:]
                if old_id is None or text_changed:
                    fields = (title, ' '.join(json.loads(conditions)), brief+'\n'+detailed, eligibility)
                    if old_id is None:
                        inserted = db.execute('INSERT INTO trials VALUES (?,?,?,?,?)', (trial,*fields))
                        db.execute('INSERT INTO identities VALUES (?,?)', (trial, inserted.lastrowid))
                        counts['added'] += 1
                    else:
                        db.execute('UPDATE trials SET title=?,conditions=?,summary=?,eligibility=? '
                                   'WHERE rowid=(SELECT row_id FROM identities WHERE trial_id=?)', (*fields,trial))
                        counts['text_updated'] += 1
                    if conditions != old_conditions:
                        if old_conditions is not None:
                            vocab.subtract(phrases(old_conditions))
                        vocab.update(phrases(conditions))
                if old_id is None or meta_changed:
                    db.execute('INSERT OR REPLACE INTO trial_metadata VALUES (?,?,?,?,?,?,?)', (trial,*row[6:12]))
                    counts['metadata_updated'] += int(old_id is not None)
            for phrase, change in vocab.items():
                if change:
                    db.execute('INSERT INTO condition_vocabulary VALUES (?,?) ON CONFLICT(phrase) '
                               'DO UPDATE SET df=df+excluded.df', (phrase,change))
            db.execute('DELETE FROM condition_vocabulary WHERE df=0')
            db.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', ((k,json.dumps(v)) for k,v in metadata.items()))
            db.execute("INSERT INTO trials(trials) VALUES ('integrity-check')")
            if db.execute('PRAGMA main.integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Incremental keyword index failed integrity check')
    staging.replace(directory / 'bm25.sqlite')
    return counts
