"""Resiliência (v0.15): busca sem banco, erro em JSON com CORS, upsert em lote."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app import ratelimit
from app.collectors.base import RawListing
from app.collectors.normalize import to_listing_dict
from app.database import Base, get_db
from app.main import app
from app.models import Portal, VehicleListing
from app.services import scrape


class _DbQuebrado:
    """Sessão que falha em qualquer acesso — simula o Postgres fora do ar."""

    def _falha(self, *a, **k):
        raise OperationalError("SELECT 1", {}, Exception("could not translate host name"))

    scalar = scalars = execute = commit = flush = _falha

    def add(self, *a, **k):
        self._falha()

    def rollback(self):
        pass

    def close(self):
        pass


def _raw(i, preco, versao="Song Plus 1.5 DM-i", portal="carrosp"):
    return RawListing(portal_slug=portal, url=f"https://x/{portal}/{i}", titulo=versao,
                      marca="BYD", modelo="Song Plus", versao=versao, ano_fab=2024,
                      ano_modelo=2024, preco=preco, km=10000 + i, cidade="São Paulo", uf="SP")


@pytest.fixture()
def sem_banco(monkeypatch):
    def _db():
        yield _DbQuebrado()

    app.dependency_overrides[get_db] = _db
    ratelimit.zerar()
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def test_busca_funciona_sem_banco(sem_banco, monkeypatch):
    raws = [_raw(i, 200000 + i * 5000) for i in range(5)] + [_raw(0, 200000)]  # 1 duplicata

    def fake_fetch(portal, criteria):
        return (raws if portal.slug == "carrosp" else []), "ok", None, 5

    monkeypatch.setattr(scrape, "_fetch_portal_raws", fake_fetch)
    r = sem_banco.post("/api/search", json={"marca": "BYD", "modelo": "Song Plus",
                                            "ordenar": "preco_asc"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 5  # duplicata removida
    precos = [x["preco"] for x in body["resultados"]]
    assert precos == sorted(precos)
    assert any(p["portal"] == "banco" and p["status"] == "indisponivel" for p in body["portais"])
    assert all(x["origem_score"] for x in body["resultados"])  # score calculado em memória


def test_erro_de_banco_vira_503_json_com_cors(sem_banco):
    r = sem_banco.get("/api/settings/portals", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 503
    assert "indisponível" in r.json()["detail"]
    assert r.headers.get("access-control-allow-origin")  # navegador consegue ler o erro


def test_upsert_em_lote(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'u.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    db.add(Portal(nome="CarroSP", slug="carrosp", min_tier=1, ativo=True, config_json={}))
    db.commit()
    pid = db.scalar(select(Portal.id))
    lote = [to_listing_dict(_raw(i, 100000 + i)) for i in range(3)]
    assert scrape._upsert_lote(db, pid, lote + [lote[0]]) == 3  # duplicata no lote → update
    db.commit()
    assert scrape._upsert_lote(db, pid, lote) == 0  # 2ª coleta: nada novo
    db.commit()
    assert len(db.scalars(select(VehicleListing)).all()) == 3


def test_cache_avisa_portal_que_falhou(tmp_path):
    from datetime import datetime, timezone

    from app.models import ScrapeLog
    engine = create_engine(f"sqlite:///{tmp_path / 'f.db'}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    db.add_all([Portal(nome="CarroSP", slug="carrosp", min_tier=1, ativo=True, config_json={}),
                Portal(nome="Napista", slug="napista", min_tier=1, ativo=True, config_json={})])
    db.commit()
    ids = {p.slug: p.id for p in db.scalars(select(Portal)).all()}
    agora = datetime.now(timezone.utc)
    db.add_all([
        ScrapeLog(portal_id=ids["carrosp"], tier_usado=1, status="falha", qtd_resultados=0,
                  erro="bloqueio/resposta vazia: HTTP 403", duracao_ms=10, executado_em=agora),
        ScrapeLog(portal_id=ids["napista"], tier_usado=1, status="ok", qtd_resultados=9,
                  erro=None, duracao_ms=10, executado_em=agora),
    ])
    db.commit()
    falhas = scrape._falhas_recentes(db)
    assert [f["portal"] for f in falhas] == ["carrosp"]
    assert "403" in falhas[0]["erro"]
