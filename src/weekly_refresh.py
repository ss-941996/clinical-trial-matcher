"""Run one local registry refresh and retain each verified serving database by SHA-256."""
from pathlib import Path
from types import SimpleNamespace
import json
import os
import time
from uuid import uuid4
import re
import shutil
import subprocess

from . import current_data as data
from . import local_refresh
from .current_medcpt import ROOT, exclusive

BASELINE = 'data/current/ctgov-download-20261119-medcpt'


def record_version(root, run, previous=None):
    bundle = run / 'serving-bundle'
    manifest = data.read(bundle / 'manifest.json')
    collection = manifest['collection']
    db_hash = data.sha(bundle / 'bm25.sqlite')
    if db_hash != manifest['index_sha256']:
        raise ValueError('Serving database SHA-256 differs from the verified bundle')
    version = dict(database_sha256=db_hash, source_sha256=collection['source_sha256'],
                   bundle_sha256=data.sha(bundle / 'manifest.json'), snapshot=collection['snapshot'],
                   registry_timestamp=collection.get('data_timestamp'), records=manifest['records'],
                   run=run.relative_to(root).as_posix(), previous_database_sha256=previous)
    if previous:
        qa = data.read(run / 'local-verification.json')
        image = data.read(run / 'local-image.json')
        if (qa['status'] != 'passed' or image['stage'] != 'local_image_verified'
                or qa['bundle_sha256'] != version['bundle_sha256'] or image['bundle_sha256'] != qa['bundle_sha256']
                or qa['source_sha256'] != version['source_sha256'] or qa['search']['records'] != version['records']
                or image['source_sha256'] != version['source_sha256'] or image['indexed_trials'] != version['records']
                or not re.fullmatch('sha256:[0-9a-f]{64}', image['local_image_id'])):
            raise ValueError('Database, local search and image receipts disagree')
        cache = data.read(run / 'refresh-report.json')
        if cache['reused'] + cache['encoded'] != version['records']:
            raise ValueError('Embedding counts do not match the serving database')
        version.update(first_local_image_id=image['local_image_id'], changes=qa['changes'],
                       vectors_reused=cache['reused'], vectors_encoded=cache['encoded'],
                       search_results=qa['search']['result_count'], search_candidates=qa['search']['candidate_count'])
    archive = root / 'data/current/by-sha256' / (db_hash + '.sqlite')
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        pending = archive.with_suffix('.partial')
        shutil.copyfile(bundle / 'bm25.sqlite', pending)
        if data.sha(pending) != db_hash:
            raise ValueError('Database changed while being archived')
        pending.replace(archive)
    elif data.sha(archive) != db_hash:
        raise ValueError('Archived database failed SHA-256 verification')
    version['archive'] = archive.relative_to(root).as_posix()
    path = root / 'reports/database-versions' / (db_hash + '.json')
    if path.exists():
        saved = data.read(path)
        # Rebuilding an identical Docker payload may yield a new image ID.
        if 'first_local_image_id' in version:
            version['first_local_image_id'] = saved['first_local_image_id']
        if saved != version:
            raise ValueError('Conflicting version record for the same database hash')
    else:
        data.save(path, version)
    return version


def get_active(root, pointer):
    if not pointer.exists():
        return record_version(root, root / BASELINE)
    digest = data.read(pointer)['database_sha256']
    if not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Invalid active database hash')
    version = data.read(root / 'reports/database-versions' / (digest + '.json'))
    bundle = root / version['run'] / 'serving-bundle'
    if (version['database_sha256'] != digest or data.sha(bundle / 'bm25.sqlite') != digest
            or data.sha(bundle / 'manifest.json') != version['bundle_sha256']
            or data.sha(root / version['archive']) != digest):
        raise ValueError('Active database failed SHA-256 verification')
    return version


def refresh(root=ROOT):
    state = root / 'data/current'
    pointer = state / 'active-local-database.json'
    state.mkdir(parents=True, exist_ok=True)
    with exclusive(state / 'weekly-refresh.lock'):
        started = time.monotonic()
        outcome = dict(run_id=uuid4().hex, started_utc=data.now(), status='running', stage='check_local_version')

        def publish(**fields):
            outcome.update(fields, updated_utc=data.now())
            data.save(state / 'weekly-refresh-result.json', outcome)

        publish()
        try:
            active = get_active(root, pointer)
            publish(stage='check_registry', previous_database_sha256=active['database_sha256'])
            registry = data.request('version')
            timestamp = registry['dataTimestamp']
            outcome['registry_timestamp'] = timestamp
            if timestamp == active['registry_timestamp']:
                outcome.update(status='skipped', reason='registry_release_unchanged',
                               database_sha256=active['database_sha256'], records=active['records'])
                return outcome
            release = data.release_id(registry)
            raw = root / 'data/raw/ctgov'
            raw.mkdir(parents=True, exist_ok=True)
            publish(stage='download')
            with exclusive(raw / 'recruiting-download.lock'):
                receipt_path = raw / release / 'recruiting/snapshot.json'
                if receipt_path.exists():
                    receipt = data.read(receipt_path)
                    if receipt['dataTimestamp'] != timestamp or data.sha(Path(receipt['source'])) != receipt['sha256']:
                        raise ValueError('Cached source does not match the release receipt')
                else:
                    receipt = local_refresh.download(root, active['registry_timestamp'], version=registry)
            run = state / ('refresh-' + release + '-' + receipt['sha256'])
            previous = root / active['run']
            publish(stage='local_search', run=run.relative_to(root).as_posix())
            qa = run / 'local-verification.json'
            plan = run / 'refresh-plan.json'
            if not (qa.exists() and plan.exists() and data.read(qa)['status'] == 'passed'
                    and data.read(qa)['source_sha256'] == receipt['sha256']
                    and Path(data.read(plan)['previous_run']).resolve() == previous.resolve()
                    and data.read(qa)['bundle_sha256'] == data.sha(run / 'serving-bundle/manifest.json')):
                local_refresh.rehearse(SimpleNamespace(source=Path(receipt['source']), run_dir=run,
                                       previous_run=previous, snapshot_date=receipt['downloaded_on']))
            publish(stage='local_image')
            shell = 'powershell.exe' if os.name == 'nt' else 'pwsh'
            subprocess.run([shell, '-NoProfile', '-NonInteractive', '-File', str(root / 'scripts/sync_hybrid_release.ps1'),
                            '-RunDirectory', str(run)], check=True, cwd=root)
            version = record_version(root, run, active['database_sha256'])
            image = data.read(run / 'local-image.json')
            data.save(pointer, dict(database_sha256=version['database_sha256'], local_image_id=image['local_image_id']))
            outcome.update(status='passed', stage='complete', database_sha256=version['database_sha256'],
                           changes=version['changes'], local_image_id=image['local_image_id'])
            for field in ('records', 'source_sha256', 'bundle_sha256', 'vectors_reused', 'vectors_encoded',
                          'search_candidates', 'search_results'):
                outcome[field] = version[field]
            outcome['vectors_retained_similar'] = data.read(run / 'refresh-report.json').get('retained_similar', 0)
            return outcome
        except KeyboardInterrupt:
            outcome.update(status='interrupted')
            raise
        except Exception as error:
            outcome.update(status='failed', error=str(error))
            raise
        finally:
            outcome.update(finished_utc=data.now(), duration_seconds=round(time.monotonic() - started, 3))
            data.save(state / 'refresh-history' / (outcome['run_id'] + '.json'), outcome)
            data.save(state / 'weekly-refresh-result.json', outcome)


if __name__ == '__main__':
    print(json.dumps(refresh(), indent=2))
