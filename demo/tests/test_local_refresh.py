import json
from pathlib import Path
import subprocess
import sys

import pytest

from src import current_data, local_refresh


def trial(number):
    return {'protocolSection': {
        'identificationModule': {'nctId': f'NCT{number:08}', 'briefTitle': 'Diabetes study'},
        'statusModule': {'overallStatus': 'RECRUITING'},
        'conditionsModule': {'conditions': ['Diabetes']},
        'eligibilityModule': {'eligibilityCriteria': 'Adults with diabetes'},
    }}


def test_interrupted_download_resumes_and_verified_release_skips(tmp_path, monkeypatch):
    version = {'dataTimestamp': '2026-11-30T12:00:00Z'}
    pages = []
    interrupted = True

    def request(endpoint, params=None):
        nonlocal interrupted
        if endpoint == 'version':
            return version
        assert params['filter.overallStatus'] == 'RECRUITING'
        pages.append(params.get('pageToken'))
        if not params.get('pageToken'):
            return {'studies': [trial(1)], 'totalCount': 2, 'nextPageToken': 'next'}
        if interrupted:
            interrupted = False
            raise OSError('simulated interruption')
        return {'studies': [trial(2)], 'totalCount': 2}

    monkeypatch.setattr(current_data, 'request', request)
    with pytest.raises(OSError):
        local_refresh.download(tmp_path, None)
    receipt = local_refresh.download(tmp_path, None)
    assert pages == [None, 'next', 'next']
    assert json.loads(Path(receipt['source']).read_text()) == [trial(1), trial(2)]
    assert local_refresh.download(tmp_path, version['dataTimestamp'])['status'] == 'skipped'
    assert len(pages) == 3


def test_download_rejects_duplicate_ids(tmp_path, monkeypatch):
    def request(endpoint, params=None):
        if endpoint == 'version':
            return {'dataTimestamp': '2026-11-30T12:00:00Z'}
        return {'totalCount': 2, 'studies': [trial(1), trial(1)]}
    monkeypatch.setattr(current_data, 'request', request)
    with pytest.raises(ValueError, match='identity'):
        local_refresh.download(tmp_path, None)
    assert not list(tmp_path.rglob('snapshot.json'))


def test_local_model_refresh(tmp_path):
    if not (local_refresh.ROOT / 'models/medcpt-retrieval/article/encoder-int8.onnx').exists():
        pytest.skip('Requires the cached MedCPT models')
    rows = [trial(i) for i in range(12)]
    source = tmp_path / 'old.json'
    source.write_text(json.dumps(rows))
    old = tmp_path / 'old'
    subprocess.run([sys.executable, '-m', 'src.current_medcpt', '--source', str(source),
                    '--run-dir', str(old), '--snapshot-date', '2026-11-19'], check=True, cwd=local_refresh.ROOT)
    rows.pop()
    rows.append(trial(12))
    rows[0]['protocolSection']['identificationModule']['briefTitle'] = 'Changed trial title'
    rows[1]['protocolSection']['eligibilityModule']['minimumAge'] = '18 Years'
    source = tmp_path / 'new.json'
    source.write_text(json.dumps(rows))
    timestamp = '2026-11-30T10:00:00Z'
    current_data.save(tmp_path / 'snapshot.json', dict(source=str(source), sha256=current_data.sha(source),
                      downloaded_on='2026-11-30', dataTimestamp=timestamp, records=len(rows)))
    new = tmp_path / 'new'
    subprocess.run([sys.executable, '-m', 'src.local_refresh', 'rehearse', '--source', str(source),
                    '--previous-run', str(old), '--run-dir', str(new), '--snapshot-date', '2026-11-30'],
                   check=True, cwd=local_refresh.ROOT)
    report = current_data.read(new / 'local-verification.json')
    assert report['status'] == 'passed'
    assert report['search']['registry_timestamp'] == timestamp
    assert report['changes'] == dict(added=1, removed=1, text_changed=1, metadata_only=1, unchanged=9)
    cache = current_data.read(new / 'refresh-report.json')
    assert cache['encoded'] == 2 and cache['reused'] == 10
    ids = {current_data.normalize(row)[0] for row in rows}
    with pytest.raises(ValueError, match='snapshot'):
        local_refresh.check_bundle(new, ids, '2026-11-19')
