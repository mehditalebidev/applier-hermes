"""Command line: `uv run jt <command>`."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="jt", description="Applier for Hermes (job tracker)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="start the web UI and the scheduler")
    d = sub.add_parser("discover", help="search the watched company boards now")
    d.add_argument("--no-score", action="store_true", help="do not score new jobs")
    sub.add_parser("gmail-auth", help="connect Gmail (opens the browser)")
    sub.add_parser("gmail-sync", help="read new Gmail messages now")
    ip = sub.add_parser("import-profile", help="build config/profile.yaml from your LaTeX files")
    ip.add_argument("resume_tex", type=Path)
    ip.add_argument("cover_tex", type=Path, nargs="?")
    it = sub.add_parser("import-template", help="turn your LaTeX layout into a template")
    it.add_argument("kind", choices=["resume", "cover_letter"])
    it.add_argument("tex", type=Path)
    t = sub.add_parser("tailor", help="tailor documents for one job id")
    t.add_argument("job_id", type=int)
    apl = sub.add_parser("apply", help="run the apply bot for one job id until it needs you or reaches review")
    apl.add_argument("job_id", type=int)
    apl.add_argument("--url", help="open this URL instead of the job's link (testing)")
    apl.add_argument("--headless", action="store_true")
    apl.add_argument("--submit", action="store_true", help="also submit at the end (careful)")
    ll = sub.add_parser("lan-link", help="print the link for phones on the home Wi-Fi (server.lan_access)")
    ll.add_argument("--rotate", action="store_true", help="make a new key; old links and phone cookies stop working")
    s = sub.add_parser("score", help="score one job id")
    s.add_argument("job_id", type=int)
    a = ap.parse_args(argv)

    if a.cmd == "serve":
        from app.main import run

        run()
    elif a.cmd == "discover":
        from app import services
        from app.discovery.store import run_discovery

        res = run_discovery()
        print(f"Checked {res.seen} postings: {len(res.new_job_ids)} new, {res.filtered_out} filtered out, {res.closed} closed.")
        for e in res.errors:
            print("  error:", e)
        if not a.no_score and res.new_job_ids:
            print(f"Scoring {len(res.new_job_ids)} new jobs…")
            for jid in res.new_job_ids:
                try:
                    r = services.score_now(jid)
                    print(f"  #{jid}: {r['score']}/5  {r['summary'][:90]}")
                except Exception as ex:  # noqa: BLE001
                    print(f"  #{jid}: scoring failed: {ex}")
    elif a.cmd == "gmail-auth":
        from app.gmail import auth

        auth.authorize()
        print("Gmail connected (read-only). Token saved in data/gmail_token.json.")
    elif a.cmd == "gmail-sync":
        from app.gmail.sync import sync

        r = sync()
        print(f"{r.fetched} new messages, {r.candidates} relevant, {r.matched} matched, "
              f"{r.status_changes} status changes, {r.new_jobs} new jobs, {r.unmatched} unmatched.")
        for e in r.errors:
            print("  error:", e)
    elif a.cmd == "import-profile":
        from app.llm.import_profile import import_profile

        out, questions = import_profile(a.resume_tex, a.cover_tex)
        print(f"Wrote {out}. Check every fact in it.")
        if questions:
            print("Please check:")
            for q in questions:
                print("  -", q)
    elif a.cmd == "import-template":
        from app.llm.import_profile import import_template

        out = import_template(a.kind, a.tex)
        print(f"Wrote {out}. It compiles with the sample profile.")
    elif a.cmd == "tailor":
        from app import services

        r, c = services.tailor_now(a.job_id)
        print(f"Resume document #{r}, cover letter document #{c}.")
    elif a.cmd == "apply":
        import time

        from app import db
        from app.apply import engine
        from app.models import ApplyRun

        if a.headless:
            os.environ["JT_APPLY_HEADLESS"] = "1"
        if a.url:
            from app.models import Job

            with db.session() as s_:
                j = s_.get(Job, a.job_id)
                j.url = a.url
                s_.add(j)
                s_.commit()
        run_id = engine.start(a.job_id)
        last = None
        while True:
            time.sleep(1.5)
            with db.session() as s_:
                run = s_.get(ApplyRun, run_id)
            line = f"[{run.status}] {run.message}"
            if line != last:
                print(line, flush=True)
                last = line
            if run.status == "review" and a.submit:
                engine.command(run_id, "submit")
                continue
            if run.status in ("needs_user", "review", "submitted", "drafted", "failed", "cancelled"):
                for r in run.fields or []:
                    if "final" not in r:
                        print(f"  - {str(r.get('label'))[:70]!r}: {str(r.get('value'))[:80]!r} [{r.get('source')}, "
                              f"{'ok' if r.get('filled') else 'OPEN'}{'' if r.get('confident') else ', unsure'}]"
                              + (f" ERR {r['error']}" if r.get('error') else ""))
                print("screenshot:", run.screenshot)
                break
    elif a.cmd == "lan-link":
        from app.web import lan

        if not lan.enabled():
            print("server.lan_access is off in config/settings.yaml.")
            return 1
        lan.access_key(rotate=a.rotate)
        for link in lan.links():
            print(link)
    elif a.cmd == "score":
        from app import services

        print(services.score_now(a.job_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
