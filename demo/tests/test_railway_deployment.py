"""Offline deployment regressions; real image/model checks run in GitHub Actions."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app.main import create_app
from app.retrieval import Engine
from healthcheck import health_url
from railway_release import ROOT, pin_release, smoke_once, wait_for_release

SPEC = importlib.util.spec_from_file_location('seed_hybrid', ROOT / 'demo/index-image/seed_hybrid.py')
seed = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(seed)
IMAGE = 'ghcr.io/ss-941996/clinical-trial-hybrid-index@sha256:' + 'b' * 64


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class RailwayDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        (self.bundle / 'bm25.sqlite').write_bytes(b'test index')
        files = {}
        for name in ['query/encoder-int8.onnx', 'query/tokenizer.json', 'vectors/000.npz']:
            path = self.bundle / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'synthetic test bytes')
            files[name] = digest(path)
        self.manifest = dict(schema_version=1, files=files, shards=['vectors/000.npz'],
                             index_sha256=digest(self.bundle / 'bm25.sqlite'), records=2,
                             collection=dict(dataset_kind='current-recruiting', snapshot='2026-12-01',
                                             serving_statuses=['RECRUITING']))
        self.write_manifest()
        (self.root / 'demo/index-image').mkdir(parents=True)
        shutil.copyfile(ROOT / 'demo/index-image/seed_hybrid.py', self.root / 'demo/index-image/seed_hybrid.py')
        (self.root / 'Dockerfile').write_text('ARG TRIAL_INDEX_IMAGE=old\nFROM python:3.12\n')

    def write_manifest(self):
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))

    def test_bundle_and_corruption_checks(self):
        self.assertEqual(seed.verify_bundle(self.bundle)['records'], 2)
        (self.bundle / 'bm25.sqlite').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            seed.verify_bundle(self.bundle)

    def test_missing_model_rejected(self):
        (self.bundle / 'query/encoder-int8.onnx').unlink()
        with self.assertRaisesRegex(ValueError, 'Invalid serving bundle'):
            seed.verify_bundle(self.bundle)

    def test_outside_bundle_path_rejected(self):
        outside = self.root / 'outside'
        outside.write_bytes(b'not a bundle file')
        self.manifest['files']['../outside'] = digest(outside)
        self.write_manifest()
        with self.assertRaisesRegex(ValueError, 'Invalid serving bundle'):
            seed.verify_bundle(self.bundle)

    def test_release_pin_preserves_exact_bundle_identity(self):
        release = pin_release(self.root, IMAGE, self.bundle)
        self.assertIn('ARG TRIAL_INDEX_IMAGE=' + IMAGE, (self.root / 'Dockerfile').read_text())
        self.assertEqual(release['bundle_sha256'], digest(self.bundle / 'manifest.json'))
        self.assertEqual(json.loads((self.root / 'demo/railway-release.json').read_text()), release)

    def test_bad_image_or_bundle_leaves_pin_unchanged(self):
        before = (self.root / 'Dockerfile').read_bytes()
        for image in ['image:latest', IMAGE]:
            (self.bundle / 'bm25.sqlite').write_bytes(b'corrupted')
            with self.assertRaises(ValueError):
                pin_release(self.root, image, self.bundle)
            self.assertEqual((self.root / 'Dockerfile').read_bytes(), before)
            self.assertFalse((self.root / 'demo/railway-release.json').exists())

    def test_missing_pin_is_rejected(self):
        (self.root / 'Dockerfile').write_text('FROM python:3.12\n')
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            pin_release(self.root, IMAGE, self.bundle)

    def test_healthcheck_uses_injected_port(self):
        with patch.dict(os.environ, {'PORT': '9017'}):
            self.assertEqual(health_url(), 'http://127.0.0.1:9017/health/ready')

    def test_initial_release_matches_dockerfile(self):
        release = json.loads((ROOT / 'demo/railway-release.json').read_text())
        self.assertIn('ARG TRIAL_INDEX_IMAGE=' + release['index_image'], (ROOT / 'Dockerfile').read_text())
        self.assertEqual(len(release['bundle_sha256']), 64)

    def test_smoke_refuses_same_count_and_date_but_different_bundle(self):
        release = dict(snapshot='2026-12-01', records=2, pipeline='lexical_medcpt_rrf', bundle_sha256='a' * 64)
        config = dict(snapshot=release['snapshot'], indexed_trials=2, pipeline=release['pipeline'],
                      semantic_available=True, bundle_sha256='c' * 64)
        with patch('railway_release.request_json', side_effect=[{'status': 'ready'}, config]):
            with self.assertRaisesRegex(ValueError, 'does not match'):
                smoke_once('http://localhost', release)

    def test_smoke_checks_api_and_search_with_fixture_model(self):
        # Exercise the real FastAPI and SQLite path. Model output is a fixture,
        # not a claim that the real ONNX image has been run in this environment.
        database = self.bundle / 'bm25.sqlite'
        database.unlink()
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE metadata(key TEXT,value TEXT)')
            db.executemany('INSERT INTO metadata VALUES (?,?)',
                           [('records', '2'), ('snapshot', '"2026-12-01"')])
            db.execute('CREATE TABLE identities(trial_id TEXT PRIMARY KEY,row_id INTEGER)')
            db.execute('CREATE VIRTUAL TABLE trials USING fts5(trial_id UNINDEXED,title,conditions,summary,eligibility)')
            for i, word in enumerate(['diabetes', 'asthma'], 1):
                db.execute('INSERT INTO trials VALUES (?,?,?,?,?)', (str(i), word + ' study', word, 'research', 'Adults'))
                db.execute('INSERT INTO identities VALUES (?,?)', (str(i), i))
        class FixtureSemantic:
            def __init__(self, *args):
                self.ids = {'1', '2'}
            def search(self, *args):
                return [('1', 1.), ('2', .5)]
        release = dict(snapshot='2026-12-01', records=2, pipeline='lexical_medcpt_rrf',
                       bundle_sha256=digest(self.bundle / 'manifest.json'))
        engine = Engine(database, expected_records=2, vector_dir=self.bundle,
                        config=dict(default_method='hybrid', fusion_balance_weight=2., semantic_rrf_weight=1.))
        with patch.dict(os.environ, {'DEMO_USERNAME': '', 'DEMO_PASSWORD': '', 'REQUIRE_AUTH': 'false'}):
            with patch('app.semantic.SemanticIndex', FixtureSemantic):
                with TestClient(create_app(engine)) as client:
                    def request(base, path, body=None):
                        response = client.get(path) if body is None else client.post(path, json=body)
                        response.raise_for_status()
                        return response.json()
                    with patch('railway_release.request_json', side_effect=request):
                        self.assertEqual(smoke_once('http://testserver', release)['status'], 'passed')

    def test_wait_rejects_embedded_credentials(self):
        with self.assertRaisesRegex(ValueError, 'without credentials'):
            wait_for_release('https://user:password@example.com', {})


if __name__ == '__main__':
    unittest.main()
