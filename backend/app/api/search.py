"""Busca AO VIVO (on-demand) em todos os portais."""
import logging

from fastapi import APIRouter, Depends
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.collectors.base import marca_canonica
from app.database import get_db
from app.ratelimit import limite
from app.schemas import ListingRead, SearchRequest, SearchResponse
from app.services.scrape import buscar_ao_vivo, buscar_sem_banco

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["search"])


@router.post("/search", response_model=SearchResponse,
             dependencies=[Depends(limite("search", 30, 600))])
def buscar(req: SearchRequest, db: Session = Depends(get_db)):
    """Entra nos portais ativos ao vivo, traz tudo e filtra pelos critérios.

    Marca/modelo orientam a coleta; os demais campos filtram o resultado.
    """
    dados = req.model_dump()
    ordenar = dados.pop("ordenar", "preco_asc")
    forcar = dados.pop("forcar", False)
    criterios = {k: v for k, v in dados.items() if v not in (None, "")}
    if criterios.get("marca"):  # 'VW - VolksWagen' (FIPE) → 'Volkswagen' (portais)
        criterios["marca"] = marca_canonica(criterios["marca"])
    try:
        resultado = buscar_ao_vivo(db, criterios, ordenar=ordenar, forcar=forcar)
    except (SQLAlchemyError, UnicodeDecodeError) as e:
        # banco fora (ex.: Aiven free desligado) → a busca NÃO pode parar:
        # modo degradado, direto nos portais, sem gravar nada.
        log.warning("busca: banco indisponível (%s) — modo sem banco", type(e).__name__)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        resultado = buscar_sem_banco(criterios, ordenar=ordenar)

    # devolve tudo (até um teto alto) — o total real vai no cabeçalho
    LIMITE = 1000
    resultados = [
        ListingRead(
            id=l.id, portal_slug=slug, url=l.url, titulo=l.versao,
            marca=l.marca, modelo=l.modelo, versao=l.versao, ano_modelo=l.ano_modelo,
            preco=l.preco, km=l.km, faixa_km=l.faixa_km, cidade=l.cidade, uf=l.uf,
            foto_url=l.foto_url, preco_ref=s.preco_ref, desconto=s.desconto,
            origem_score=s.origem_score, score=s.score,
        )
        for (l, s, slug) in resultado["rows"][:LIMITE]
    ]
    return SearchResponse(
        total=resultado["total"], portais=resultado["portais"], resultados=resultados
    )
