"""Serve the local weekly refresh dashboard using the worker's JSON receipts."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re

from . import current_data as data
from .current_medcpt import ROOT


def read_record(path):
    try:
        return data.read(path)
    except FileNotFoundError:
        return {}


def dashboard_state(root):
    state = root / 'data/current'
    job = read_record(state / 'weekly-refresh-result.json')
    pointer = read_record(state / 'active-local-database.json')
    digest = pointer.get('database_sha256', '')
    active = read_record(root / 'reports/database-versions' / f'{digest}.json') if re.fullmatch('[a-f0-9]{64}', digest) else {}
    run_path = job.get('run')
    if job.get('status') == 'skipped':
        run_path = active.get('run')
    run = (root / run_path).resolve() if run_path else None
    if not job:
        latest = max(state.glob('refresh-*/progress.json'), key=lambda path: path.stat().st_mtime, default=None)
        if latest:
            run = latest.parent.resolve()
    if not run or not run.is_relative_to(state.resolve()):
        return dict(job=job, active=active)
    return dict(job=job, active=active, progress=read_record(run / 'progress.json'),
                changes=read_record(run / 'snapshot-diff.json').get('counts', {}),
                vectors=read_record(run / 'refresh-report.json'),
                search=read_record(run / 'local-verification.json').get('search', {}))


class DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            self.reply('text/html; charset=utf-8', Path(__file__).with_name('refresh_dashboard.html').read_bytes())
        elif self.path == '/api/status':
            self.reply('application/json', json.dumps(dashboard_state(ROOT)).encode())
        else:
            self.send_error(404)

    def reply(self, content_type, body):
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    DashboardHandler.log_message = lambda *args: None
    with ThreadingHTTPServer(('127.0.0.1', 8765), DashboardHandler) as server:
        print('Refresh dashboard: http://127.0.0.1:8765', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
