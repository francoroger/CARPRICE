"""Aplicação FastAPI — CarPrice."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.api import account, auth, fipe, localidades, monitors, ops, search, settings_api
from app.config import settings
from app.seed import init_db
from app.services.scheduler import shutdown_scheduler, start_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Boot RESILIENTE: um soluço do banco/scheduler no arranque não pode derrubar
    # o serviço inteiro (senão o Render entra em crash-loop → "Exited with status").
    try:
        init_db()
    except Exception:
        log.exception("init_db falhou no boot — seguindo; o pool reconecta por requisição")
    try:
        start_scheduler()
    except Exception:
        log.exception("scheduler não iniciou")
    yield
    try:
        shutdown_scheduler()
    except Exception:
        pass


app = FastAPI(title="CarPrice — Monitoramento de Preços de Carros", lifespan=lifespan)


# Registrado ANTES do CORS → fica por DENTRO dele: todo erro vira JSON legível
# COM os cabeçalhos CORS. Sem isso, um 500 sai sem CORS e o navegador só mostra
# "TypeError: Failed to fetch" (foi o sintoma quando o banco caiu).
@app.middleware("http")
async def erros_em_json(request: Request, call_next):
    try:
        return await call_next(request)
    except (SQLAlchemyError, UnicodeDecodeError) as e:  # Unicode: psycopg2 c/ msg em pt-BR (Windows)
        log.warning("%s %s: banco indisponível: %s", request.method, request.url.path,
                    type(e).__name__)
        return JSONResponse(status_code=503, content={
            "detail": "Banco de dados indisponível no momento — tente de novo em instantes. "
                      "A Busca continua funcionando direto nos portais."})
    except Exception:  # noqa: BLE001
        log.exception("erro não tratado em %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500,
                            content={"detail": "Erro interno no servidor — tente de novo."})


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=False,  # sem cookies; permite allow_origins=["*"]
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(account.router)
app.include_router(monitors.router)
app.include_router(settings_api.router)
app.include_router(ops.router)
app.include_router(fipe.router)
app.include_router(search.router)
app.include_router(localidades.router)


@app.get("/api/health")
def health():
    """Saúde do serviço. Faz um SELECT 1 no banco: o keep-warm (a cada 10 min)
    passa a manter o Postgres com atividade — o Aiven free desliga quando ocioso.
    Responde 200 mesmo com o banco fora (o Render não deve reiniciar o app por isso)."""
    from sqlalchemy import text

    from app.database import engine
    try:
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
        banco = "ok"
    except Exception as e:  # noqa: BLE001
        log.warning("health: banco indisponível: %s", e)
        banco = "indisponivel"
    return {"status": "ok", "banco": banco}
