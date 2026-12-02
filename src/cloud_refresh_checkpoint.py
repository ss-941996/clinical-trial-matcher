"""Stage or restore a verified refresh checkpoint for a clean cloud runner."""
import argparse
import os
from pathlib import Path
import re
import shutil

from . import current_data as data
from .current_medcpt import ROOT
from .weekly_refresh import get_active

MODEL_FILES = ('encoder-int8.onnx', 'tokenizer.json', 'manifest.json', 'onnx-manifest.json', 'LICENSE', 'README.md')
RUN_FILES = ('catalog.sqlite', 'bm25.sqlite', 'vectors.sqlite', 'protocol.json', 'vector-shards/complete.json',
             'local-verification.json', 'local-image.json', 'refresh-report.json', 'snapshot-diff.json')


def link_checkpoint_file(source, destination):
    destination = Path(destination)
    if not destination.exists():
        os.link(source, destination)
        return
    if data.sha(source) == data.sha(destination):
        return
    if destination.parent == ROOT / 'reports/database-versions':
        # The Windows report in a checkpoint can use CRLF while Git checks out LF.
        checkpoint_report = Path(source).read_bytes().replace(b'\r\n', b'\n')
        checkout_report = destination.read_bytes().replace(b'\r\n', b'\n')
        if checkpoint_report == checkout_report:
            return
    raise ValueError(f'Checkpoint conflicts with checkout file {destination}')


def unpack(staging):
    # The bundle and archive are the same SQLite payload. Keep one disk copy.
    pointer = ROOT / 'data/current/active-local-database.json'
    if pointer.exists():
        raise ValueError('Restore is intended for a clean checkout')
    checkpoint = data.read(staging / 'data/current/active-local-database.json')
    digest = checkpoint['database_sha256']
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('Invalid checkpoint digest')
    record = data.read(staging / 'reports/database-versions' / f'{digest}.json')
    bundle = staging / record['run'] / 'serving-bundle/bm25.sqlite'
    archive = staging / record['archive']
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.hardlink_to(bundle)
    get_active(staging, staging / 'data/current/active-local-database.json')
    for folder in ('reports', 'models', 'data'):
        shutil.copytree(staging / folder, ROOT / folder, dirs_exist_ok=True, copy_function=link_checkpoint_file)
    return record


def pack(staging):
    staging.mkdir(parents=True, exist_ok=False)
    pointer = ROOT / 'data/current/active-local-database.json'
    record = get_active(ROOT, pointer)
    run = Path(record['run'])
    files = [pointer.relative_to(ROOT), Path(f"reports/database-versions/{record['database_sha256']}.json"),
             *(run / name for name in RUN_FILES)]
    files.extend(path.relative_to(ROOT) for path in (ROOT / run / 'serving-bundle').rglob('*') if path.is_file())
    for encoder in ('article', 'query'):
        files.extend(Path('models/medcpt-retrieval') / encoder / name for name in MODEL_FILES)
    for path in files:
        dest = staging / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if path.name == 'refresh-report.json':
            report = data.read(ROOT / path)
            previous = report.pop('previous_run', None)
            if previous:
                report['previous_run_name'] = Path(previous).name
            data.save(dest, report)
        else:
            shutil.copyfile(ROOT / path, dest)
    (staging / 'Dockerfile').write_text('FROM scratch\nCOPY data/ /checkpoint/data/\nCOPY models/ /checkpoint/models/\n'
                                      'COPY reports/ /checkpoint/reports/\nCMD ["/checkpoint-only"]\n')
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('pack', 'unpack'))
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    record = (pack if args.action == 'pack' else unpack)(args.directory.resolve())
    print(record['database_sha256'])


if __name__ == '__main__':
    main()
