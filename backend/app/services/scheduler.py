"""Agendador (APScheduler) que dispara a varredura periódica."""
from __future__ import annotations

import logging
import os

import httpx
from apscheduler.schedulers.background import BackgroundScheduler

from app.config import settings
from app.database import SessionLocal
from app.services.scrape import limpeza, run_active_monitors

log = logging.getLogger(__name__)
_scheduler: BackgroundScheduler | None = None


def _job() -> None:
    """Tick: roda só os monitores cuja frequência já venceu."""
    db = SessionLocal()
    try:
        run_active_monitors(db, somente_vencidos=True)
    except Exception:
        log.exception("falha na varredura agendada")
    finally:
        db.close()


def _job_limpeza() -> None:
    db = SessionLocal()
    try:
        limpeza(db)
    except Exception:
        log.exception("falha na limpeza diária")
    finally:
        db.close()


def _job_auto_ping() -> None:
    """Auto-ping pela URL PÚBLICA: o Render free hiberna após 15 min sem tráfego
    externo e o Aiven free desliga o banco ocioso. Este ping (a cada 10 min) entra
    pela borda do Render (conta como tráfego) e o /api/health faz SELECT 1 no banco
    — mantém os dois acordados sem depender do GitHub Actions (que o GitHub
    desativa sozinho por inatividade)."""
    url = os.environ.get("RENDER_EXTERNAL_URL")  # o Render injeta automaticamente
    if not url:
        return
    try:
        httpx.get(url.rstrip("/") + "/api/health", timeout=30)
    except Exception as e:  # noqa: BLE001
        log.warning("auto-ping falhou: %s", e)


def start_scheduler() -> BackgroundScheduler | None:
    global _scheduler
    if not settings.scheduler_enabled:
        log.info("scheduler desabilitado por configuração")
        return None
    if _scheduler:
        return _scheduler
    _scheduler = BackgroundScheduler(timezone="America/Sao_Paulo")
    _scheduler.add_job(
        _job,
        "interval",
        minutes=settings.scrape_default_interval_min,
        id="varredura",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    _scheduler.add_job(_job_limpeza, "cron", hour=4, minute=0, id="limpeza",
                       replace_existing=True, coalesce=True, max_instances=1)
    if os.environ.get("RENDER_EXTERNAL_URL"):
        _scheduler.add_job(_job_auto_ping, "interval", minutes=10, id="auto_ping",
                           replace_existing=True, coalesce=True, max_instances=1)
    _scheduler.start()
    log.info("scheduler iniciado (tick %s min + limpeza diária 04h + auto-ping)", settings.scrape_default_interval_min)
    return _scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
