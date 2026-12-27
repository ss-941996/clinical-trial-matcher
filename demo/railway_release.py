"""Pin a verified data image and smoke-test the matching Railway deployment."""
import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
IMAGE_PATTERN = r'ghcr\.io/ss-941996/clinical-trial-hybrid-index@sha256:[a-f0-9]{64}'
PIN_PATTERN = r'^ARG TRIAL_INDEX_IMAGE=.+$'


def pin_release(root, image, bundle):
    if not re.fullmatch(IMAGE_PATTERN, image):
        raise ValueError('Use a digest-pinned clinical-trial-hybrid-index image')
    spec = importlib.util.spec_from_file_location('verify_bundle', root / 'demo/index-image/seed_hybrid.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    manifest = verifier.verify_bundle(Path(bundle))
    collection = manifest['collection']
    if (collection.get('dataset_kind') != 'current-recruiting'
            or collection.get('serving_statuses') != ['RECRUITING']
            or type(manifest.get('records')) is not int or manifest['records'] < 1):
        raise ValueError('Release needs a nonempty verified recruiting collection')
    # Validate everything before changing either tracked file.
    dockerfile = root / 'Dockerfile'
    text, count = re.subn(PIN_PATTERN, 'ARG TRIAL_INDEX_IMAGE=' + image,
                          dockerfile.read_text(), flags=re.MULTILINE)
    if count != 1:
        raise ValueError('Expected exactly one data-image pin in the root Dockerfile')
    release = dict(index_image=image, snapshot=collection['snapshot'], records=manifest['records'],
                   pipeline='lexical_medcpt_rrf', bundle_sha256=_digest(Path(bundle) / 'manifest.json'))
    dockerfile.write_text(text)
    (root / 'demo/railway-release.json').write_text(json.dumps(release, indent=2) + '\n')
    return release


def _digest(path):
    import hashlib
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def request_json(base, path, body=None):
    headers = {}
    username, password = os.environ.get('DEMO_USERNAME', ''), os.environ.get('DEMO_PASSWORD', '')
    if username or password:
        if not username or not password:
            raise ValueError('Set both smoke-test authentication variables')
        token = base64.b64encode(f'{username}:{password}'.encode()).decode()
        headers['Authorization'] = 'Basic ' + token
    if body is not None:
        headers['Content-Type'] = 'application/json'
    request = Request(base.rstrip('/') + path,
                      data=json.dumps(body).encode() if body is not None else None, headers=headers)
    with urlopen(request, timeout=60) as response:
        return json.load(response)


def smoke_once(base, release):
    request_json(base, '/health/ready')
    config = request_json(base, '/config')
    if (config.get('snapshot') != release['snapshot']
            or config.get('indexed_trials') != release['records']
            or config.get('pipeline') != release['pipeline'] or not config.get('semantic_available')
            or config.get('bundle_sha256') != release['bundle_sha256']):
        raise ValueError('Hosted collection does not match the pinned hybrid release')
    for note in ('A synthetic adult patient with type 2 diabetes taking metformin.',
                 'A synthetic adult patient with asthma and recurring wheezing.'):
        data = request_json(base, '/match', dict(note=note, top_k=10))
        if (data.get('pipeline') != release['pipeline'] or data.get('snapshot') != release['snapshot']
                or data.get('bundle_sha256') != release['bundle_sha256']
                or data.get('indexed_trials') != release['records']
                or not data.get('candidate_count') or not 1 <= len(data.get('results', [])) <= 10
                or any(item.get('eligibility_status') != 'not_assessed' for item in data['results'])):
            raise ValueError('Hosted search did not return the expected research results')
    return dict(status='passed', snapshot=release['snapshot'], records=release['records'],
                pipeline=release['pipeline'])


def wait_for_release(base, release, timeout=900):
    url = urlsplit(base)
    if url.scheme not in {'http', 'https'} or not url.netloc or url.username or url.password or url.query:
        raise ValueError('Use an HTTP(S) app URL without credentials or a query string')
    deadline = time.monotonic() + timeout
    while True:
        try:
            return smoke_once(base, release)
        except HTTPError as exc:
            if exc.code in {401, 403}:
                raise RuntimeError('Smoke-test authentication failed; check the Actions secrets') from None
            message = f'HTTP {exc.code}'
        except (URLError, TimeoutError, ValueError, OSError) as exc:
            message = type(exc).__name__
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Release did not pass readiness and search checks ({message})')
        print(f'Waiting for matching Railway release ({message})...', flush=True)
        time.sleep(15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    pin = commands.add_parser('pin')
    pin.add_argument('--image', required=True)
    pin.add_argument('--bundle', required=True, type=Path)
    smoke = commands.add_parser('smoke')
    smoke.add_argument('--url', required=True)
    smoke.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    if args.command == 'pin':
        result = pin_release(ROOT, args.image, args.bundle)
    else:
        result = wait_for_release(args.url, json.loads((ROOT / 'demo/railway-release.json').read_text()), args.timeout)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
