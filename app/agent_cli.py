"""Command-line client for Hermes (or a person) to operate the running tracker.

Talks to the long-running tracker over its loopback JSON API, so browser tabs stay owned by the
tracker's worker. Every command prints one JSON object. Exit code 0 = success, 1 = refused/failed,
2 = tracker not reachable.

  jt-agent summary --status shortlisted
  jt-agent jobs --status shortlisted --min-score 4 --limit 10
  jt-agent job 42
  jt-agent discover            # then: jt-agent task discover
  jt-agent score 42 | tailor 42
  jt-agent approve 42 --resume 101 --cover 102
  jt-agent prepare 42          # opens the form in the tracker's browser, fills it, stops at review
  jt-agent runs --status needs_user
  jt-agent run 7
  jt-agent submit 7 | continue 7 | cancel 7
  jt-agent batch --status shortlisted --min-score 4 --limit 3             # preview
  jt-agent batch --status shortlisted --min-score 4 --limit 3 --execute --request-id 2026-12-09-a
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx

from app import config

PREFIX = '/api/applier-hermes/v1'


def base_url() -> str:
    cfg = config.settings()['server']
    host = cfg.get('host') or '127.0.0.1'
    host = '127.0.0.1' if host in ('0.0.0.0', '::', '') else host
    return f"http://{host}:{int(cfg['port'])}"


def call(method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> tuple[int, object]:
    url = base_url() + PREFIX + path
    headers = {'X-Applier-Hermes': '1'}
    try:
        with httpx.Client(timeout=30, trust_env=False) as client:
            if method == 'GET':
                r = client.get(url, params={k: v for k, v in (params or {}).items() if v is not None}, headers=headers)
            else:
                r = client.post(url, json=body or {}, headers=headers)
    except httpx.HTTPError:
        return 0, {'error': f'Tracker not reachable at {base_url()}. Start it with ./start.sh in the project folder.'}
    try:
        data = r.json()
    except ValueError:
        data = {'error': r.text[:300]}
    return r.status_code, data


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='jt-agent', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('info')

    def filters(sp, page=True):
        sp.add_argument('--status')
        sp.add_argument('--source')
        sp.add_argument('--company-id', type=int)
        sp.add_argument('--min-score', type=float)
        sp.add_argument('--q', help='title contains')
        sp.add_argument('--open-only', action='store_true')
        if page:
            sp.add_argument('--limit', type=int, default=25)
            sp.add_argument('--offset', type=int, default=0)
    filters(sub.add_parser('summary'), page=False)
    filters(sub.add_parser('jobs'))
    for name in ('job', 'score', 'tailor'):
        sub.add_parser(name).add_argument('job_id', type=int)
    for name in ('discover', 'sync'):
        sub.add_parser(name)
    sub.add_parser('task').add_argument('name', choices=['discover', 'sync'])
    ap = sub.add_parser('approve')
    ap.add_argument('job_id', type=int)
    ap.add_argument('--resume', type=int, required=True, help='resume document id')
    ap.add_argument('--cover', type=int, required=True, help='cover letter document id')
    pp = sub.add_parser('prepare')
    pp.add_argument('job_id', type=int)
    pp.add_argument('--use-configured-auto-submit', action='store_true',
                    help='required when apply.auto_submit lists sites: allow submit on those sites without review')
    rs = sub.add_parser('runs')
    rs.add_argument('--status')
    rs.add_argument('--limit', type=int, default=25)
    for name in ('run', 'submit', 'continue', 'cancel'):
        sub.add_parser(name).add_argument('run_id', type=int)
    bp = sub.add_parser('batch')
    bp.add_argument('--status', required=True, choices=['discovered', 'shortlisted', 'tailored'])
    bp.add_argument('--min-score', type=float, required=True)
    bp.add_argument('--limit', type=int, required=True, help='1-5 jobs')
    bp.add_argument('--source')
    bp.add_argument('--company-id', type=int)
    bp.add_argument('--q')
    bp.add_argument('--execute', action='store_true', help='start the runs (default: preview only)')
    bp.add_argument('--request-id', help='idempotency key; required with --execute')
    bp.add_argument('--use-configured-auto-submit', action='store_true')
    return p


def run(argv: list[str] | None = None) -> tuple[int, object]:
    a = build_parser().parse_args(argv)
    c = a.cmd
    if c == 'info':
        return call('GET', '/info')
    if c in ('summary', 'jobs'):
        params = {'status': a.status, 'source': a.source, 'company_id': a.company_id, 'min_score': a.min_score,
                  'q': a.q, 'open_only': a.open_only or None}
        if c == 'jobs':
            params |= {'limit': a.limit, 'offset': a.offset}
        return call('GET', '/' + c, params=params)
    if c == 'job':
        return call('GET', f'/jobs/{a.job_id}')
    if c in ('score', 'tailor'):
        return call('POST', f'/jobs/{a.job_id}/{c}')
    if c in ('discover', 'sync'):
        return call('POST', f'/tasks/{c}')
    if c == 'task':
        return call('GET', f'/tasks/{a.name}')
    if c == 'approve':
        return call('POST', f'/jobs/{a.job_id}/approve', body={'resume_doc_id': a.resume, 'cover_doc_id': a.cover})
    if c == 'prepare':
        return call('POST', f'/jobs/{a.job_id}/prepare',
                    body={'use_configured_auto_submit': a.use_configured_auto_submit})
    if c == 'runs':
        return call('GET', '/runs', params={'status': a.status, 'limit': a.limit})
    if c == 'run':
        return call('GET', f'/runs/{a.run_id}')
    if c == 'submit':
        return call('POST', f'/runs/{a.run_id}/submit', body={'confirm_run_id': a.run_id})
    if c in ('continue', 'cancel'):
        return call('POST', f'/runs/{a.run_id}/{c}')
    if c == 'batch':
        body = {k: v for k, v in {'status': a.status, 'min_score': a.min_score, 'limit': a.limit, 'source': a.source,
                                  'company_id': a.company_id, 'q': a.q, 'execute': a.execute,
                                  'request_id': a.request_id,
                                  'use_configured_auto_submit': a.use_configured_auto_submit}.items() if v is not None}
        return call('POST', '/batch', body=body)
    raise SystemExit(f'unknown command {c}')


def main(argv: list[str] | None = None) -> None:
    status, data = run(argv)
    ok = 200 <= status < 300
    out = data if ok else {'error': (data or {}).get('detail', data) if isinstance(data, dict) else data,
                           'http_status': status or None}
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1, default=str)
    sys.stdout.write('\n')
    sys.exit(0 if ok else (2 if status == 0 else 1))


if __name__ == '__main__':
    main()
