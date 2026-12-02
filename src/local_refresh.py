"""Fetch a recruiting release or rehearse a refresh entirely from local snapshots."""
import argparse
from contextlib import closing
from datetime import date
from datetime import datetime
import gzip
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from . import current_data
from .current_medcpt import REFRESH_COSINE_THRESHOLD, ROOT, exclusive, text_hash
from .registry_json import studies


def download(root, accepted_timestamp, *, version=None):
    if version is None:
        version = current_data.request('version')
    if version['dataTimestamp'] == accepted_timestamp:
        return {'status': 'skipped', 'dataTimestamp': accepted_timestamp}
    directory, state = current_data.fetch(root, recruiting=True, version=version)
    seen = set()
    target = directory / 'recruiting.json'
    pending = target.with_suffix('.partial')
    with pending.open('w', encoding='utf-8') as out:
        out.write('[')
        for page in state['pages']:
            with gzip.open(directory / page['file'], 'rt', encoding='utf-8') as stream:
                records = json.load(stream)['studies']
            for record in records:
                row = current_data.normalize(record)
                if row[6] != 'RECRUITING' or row[0] in seen:
                    raise ValueError(f'Unexpected recruiting identity: {row[0]}')
                if seen:
                    out.write(',\n')
                json.dump(record, out, ensure_ascii=False, separators=(',', ':'))
                seen.add(row[0])
        out.write(']\n')
    if not seen or len(seen) != state['expected_records']:
        raise ValueError('Recruiting snapshot count mismatch')
    pending.replace(target)
    receipt = dict(downloaded_on=state['completed_utc'][:10], source=str(target), sha256=current_data.sha(target), records=len(seen),
                   dataTimestamp=version['dataTimestamp'], status='downloaded')
    current_data.save(directory / 'snapshot.json', receipt)
    return receipt


def fingerprints(row):
    trial, title, conditions, brief, detailed, criteria, status, minimum, maximum, sex, updated, posted, countries = row
    embedding = text_hash((trial, title, ' '.join(json.loads(conditions)), brief + '\n' + detailed, criteria))
    return embedding, (status, minimum, maximum, sex, updated, countries)


def compare(previous, source):
    database = (previous / 'catalog.sqlite').resolve()
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute("SELECT trial_id,title,conditions,brief,detailed,eligibility,status,minimum,"
                          "maximum,sex,updated,posted,countries FROM studies WHERE status='RECRUITING'")
        prior = {row[0]: fingerprints(row) for row in rows}
    previous_count = len(prior)
    groups = {name: [] for name in ('added', 'removed', 'text_changed', 'metadata_only', 'unchanged')}
    seen = set()
    for study in studies(source):
        row = current_data.normalize(study)
        trial = row[0]
        if trial in seen or row[6] != 'RECRUITING':
            raise ValueError(f'Duplicate or non-recruiting trial: {trial}')
        seen.add(trial)
        before = prior.pop(trial, None)
        after = fingerprints(row)
        if before is None:
            category = 'added'
        elif after[0] != before[0]:
            category = 'text_changed'
        elif after[1] != before[1]:
            category = 'metadata_only'
        else:
            category = 'unchanged'
        groups[category].append(trial)
    groups['removed'] = sorted(prior)
    counts = {name: len(ids) for name, ids in groups.items()}
    if not seen or previous_count + counts['added'] - counts['removed'] != len(seen):
        raise ValueError('Snapshot counts do not reconcile')
    return dict(previous_count=previous_count, current_count=len(seen), counts=counts, ids=groups), seen


def verify_vector_changes(directory, previous, groups):
    expected = {trial: outcome for category, outcome in (
        ('added', 'new'), ('text_changed', 'changed'), ('metadata_only', 'reused'), ('unchanged', 'reused'))
        for trial in groups[category]}
    with closing(sqlite3.connect((directory / 'vectors.sqlite').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('ATTACH DATABASE ? AS old', ((previous / 'vectors.sqlite').resolve().as_uri() + '?mode=ro',))
        actual = {}
        for trial, outcome, cosine in db.execute('SELECT trial_id,outcome,cosine FROM refresh_results'):
            if outcome in ('changed', 'retained_similar'):
                retain = cosine is not None and cosine >= REFRESH_COSINE_THRESHOLD
                if retain != (outcome == 'retained_similar'):
                    raise ValueError(f'Cosine decision differs from the threshold for {trial}')
                outcome = 'changed'
            actual[trial] = outcome
        if actual != expected:
            raise ValueError('Embedding decisions differ from the snapshot diff')
        changed = db.execute("""SELECT r.trial_id FROM refresh_results r
            LEFT JOIN vectors n USING(trial_id) LEFT JOIN old.vectors p USING(trial_id)
            WHERE r.outcome IN ('reused','retained_similar')
              AND (n.vector IS NULL OR n.vector IS NOT p.vector
                   OR (r.outcome='reused' AND n.input_sha256 IS NOT p.input_sha256)) LIMIT 1""").fetchone()
        if changed:
            raise ValueError(f'Reused embedding differs from its verified parent for {changed[0]}')


def check_bundle(directory, expected_ids, snapshot, registry_timestamp=None):
    from demo.app.retrieval import Engine
    from demo.app.main import create_app
    from fastapi.testclient import TestClient

    bundle = directory / 'serving-bundle'
    config = current_data.read(ROOT / 'demo/app/config.json')
    engine = Engine(bundle / 'bm25.sqlite', expected_records=len(expected_ids), config=config, vector_dir=bundle)
    with TestClient(create_app(engine)) as client:
        client.get('/health/ready').raise_for_status()
        info = client.get('/config').json()
        if (info['snapshot'] != snapshot or info.get('data_timestamp') != registry_timestamp
                or engine.semantic.ids != expected_ids):
            raise ValueError('Bundle differs from the validated snapshot')
        response = client.post('/match', json={'note': 'Adult with type 2 diabetes treated with metformin.'})
        response.raise_for_status()
        result = response.json()
        ids = {row['trial_id'] for row in result['results']}
        if (result['pipeline'] != 'lexical_medcpt_rrf' or result['candidate_count'] != min(200, len(expected_ids))
                or len(ids) != min(10, len(expected_ids)) or not ids <= expected_ids):
            raise ValueError('Local hybrid search returned unexpected results')
        first = result['results'][0]
        if (not first['title'] or first['registry_url'] != 'https://clinicaltrials.gov/study/' + first['trial_id']
                or 'eligibility_text' not in first or not first['match_explanation']):
            raise ValueError('Local trial detail check failed')
    return dict(snapshot=snapshot, registry_timestamp=registry_timestamp, records=len(expected_ids), candidate_count=result['candidate_count'],
                result_count=len(ids), verified_trial=first['trial_id'])


def rehearse(args):
    directory = args.run_dir.resolve()
    previous = args.previous_run.resolve()
    if directory == previous:
        raise ValueError('Choose a separate refresh directory')
    directory.mkdir(parents=True, exist_ok=True)
    with exclusive(directory / 'local-refresh.lock'):
        report = dict(status='running', stage='compare', snapshot=args.snapshot_date)
        try:
            timestamp_args = []
            timestamp = None
            receipt_path = args.source.with_name('snapshot.json')
            if receipt_path.is_file():
                receipt = current_data.read(receipt_path)
                if (Path(receipt['source']).resolve() != args.source.resolve()
                        or receipt['sha256'] != current_data.sha(args.source)
                        or receipt['downloaded_on'] != args.snapshot_date):
                    raise ValueError('Snapshot receipt does not match the source file or download date')
                timestamp = receipt['dataTimestamp']
                datetime.fromisoformat(timestamp)
                timestamp_args = ['--registry-timestamp', timestamp]
            diff, ids = compare(previous, args.source)
            if timestamp and receipt['records'] != len(ids):
                raise ValueError('Source ID count differs from the download receipt')
            current_data.save(directory / 'snapshot-diff.json', diff)
            report.update(stage='build', changes=diff['counts'])
            subprocess.run([sys.executable, '-m', 'src.current_medcpt', '--source', str(args.source.resolve()),
                            '--run-dir', str(directory), '--snapshot-date', args.snapshot_date,
                            '--previous-run', str(previous), '--clear-stop', *timestamp_args], check=True, cwd=ROOT)
            if current_data.read(directory / 'progress.json')['stage'] != 'complete':
                raise RuntimeError('Refresh worker stopped before packaging')
            report['stage'] = 'verify'
            verify_vector_changes(directory, previous, diff['ids'])
            report['search'] = check_bundle(directory, ids, args.snapshot_date, timestamp)
            report.update(status='passed', stage='complete', source_sha256=current_data.sha(args.source),
                          bundle_sha256=current_data.sha(directory / 'serving-bundle/manifest.json'))
        except Exception as error:
            report.update(status='failed', error=str(error))
            raise
        finally:
            current_data.save(directory / 'local-verification.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    fetch = commands.add_parser('fetch')
    fetch.add_argument('--root', type=Path, default=ROOT)
    fetch.add_argument('--accepted-timestamp', help='Registry timestamp of the last verified release')
    local = commands.add_parser('rehearse')
    local.add_argument('--source', type=Path, required=True)
    local.add_argument('--snapshot-date', type=lambda value: date.fromisoformat(value).isoformat(), required=True)
    local.add_argument('--previous-run', type=Path, required=True)
    local.add_argument('--run-dir', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'fetch':
        root = args.root.resolve()
        locks = root / 'data/raw/ctgov'
        locks.mkdir(parents=True, exist_ok=True)
        with exclusive(locks / 'recruiting-download.lock'):
            report = download(root, args.accepted_timestamp)
    else:
        report = rehearse(args)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
