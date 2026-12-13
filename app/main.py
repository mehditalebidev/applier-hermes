"""FastAPI app + in-process scheduler."""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import config, db, jobs_runner
from app.agent_api import router as agent_router
from app.web.local_http import local_only
from app.web.routes import router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jt")


def _start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler

    cfg = config.settings()
    sched = BackgroundScheduler(timezone="UTC", job_defaults={"coalesce": True, "max_instances": 1})
    from datetime import datetime, timedelta, timezone

    sched.add_job(jobs_runner.run_discover, "interval", hours=float(cfg["discovery"]["poll_hours"]),
                  id="discover", next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1))
    sched.add_job(jobs_runner.run_gmail, "interval", minutes=float(cfg["gmail"]["poll_minutes"]), id="gmail")
    from app import services

    sched.add_job(services.mark_ghosted, "cron", hour=6, id="ghosted")
    sched.start()
    return sched


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.engine()
    # Clear task flags left over from a crash or restart.
    from sqlmodel import select

    from app.models import Job

    with db.session() as s:
        for job in s.exec(select(Job).where(Job.task_state.is_not(None))).all():
            if not job.task_state.startswith("error:"):
                job.task_state = None
                s.add(job)
        s.commit()
    from app.apply import engine as apply_engine

    apply_engine.recover_on_startup()
    sched = None
    if os.environ.get("JT_NO_SCHEDULER") != "1":
        sched = _start_scheduler()
        # First Gmail sync shortly after start; discovery runs when its interval comes, or by button.
        jobs_runner.start_in_background("gmail")
    log.info("Applier · Hermes at http://%s:%s", config.settings()["server"]["host"], config.settings()["server"]["port"])
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Applier · Hermes", lifespan=lifespan)

app.middleware("http")(local_only)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="static")
app.include_router(router)
app.include_router(agent_router)


def run() -> None:
    import uvicorn

    cfg = config.settings()["server"]
    host = cfg["host"]
    if cfg.get("lan_access"):
        from app.web import lan

        host = "0.0.0.0"  # access is still limited to loopback + private peers with the key (local_http)
        lan.access_key()
        for link in lan.links():
            log.info("Home-network link: %s", link.split("?")[0] + " (key: jt lan-link)")
    uvicorn.run("app.main:app", host=host, port=int(cfg["port"]), log_level="info", proxy_headers=False)
