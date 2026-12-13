"""Orquestração da coleta — busca ao vivo E varredura dos monitores.

UM pipeline só (`buscar_ao_vivo`): coleta paralela nos portais ativos, filtros no
servidor onde o portal suporta (CarroSP: ano/km/preço/raio), marca canônica,
cache-first e score focado. A varredura (`run_active_monitors`) roda esse mesmo
pipeline por monitor e notifica os matches novos acima do threshold.
Degradação graciosa: um portal que falha é logado e pulado, sem derrubar o resto.
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.collectors.base import (
    FetchError,
    SearchCriteria,
    fetcher_para_tier,
    marca_canonica,
)
from app.collectors.normalize import to_listing_dict
from app.collectors.registry import get_connector
from app.models import (
    AccessTier,
    ListingScore,
    Monitor,
    MonitorStatus,
    Portal,
    ScrapeLog,
    VehicleListing,
)
from app.services import notifications
from app.services.fipe import get_fipe_client
from app.services.filters import passa_filtros
from app.services.scoring import ScoreInput, ScoreParams, calcular_scores, faixa_de_km
from app.config import settings
from app.services.settings_service import get_score_params

log = logging.getLogger(__name__)
MAX_TIER_AUTO = AccessTier.HTTP  # MVP só escala até o nível 1 (httpx)


# --------------------------------------------------------------------------- #
# Upsert no mercado global (dedup por hash)
# --------------------------------------------------------------------------- #


def _upsert_lote(db: Session, portal_id: int, lote: list[dict]) -> int:
    """Upsert EM LOTE por hash_dedup: 1 SELECT por bloco de 500 hashes (antes era
    1 SELECT por anúncio — centenas de idas e voltas ao Postgres remoto por busca).
    Retorna quantos anúncios são NOVOS."""
    if not lote:
        return 0
    agora = datetime.now(timezone.utc)
    hashes = list({d["hash_dedup"] for d in lote})
    existentes: dict[str, VehicleListing] = {}
    for i in range(0, len(hashes), 500):
        q = select(VehicleListing).where(VehicleListing.hash_dedup.in_(hashes[i:i + 500]))
        for l in db.scalars(q).all():
            existentes[l.hash_dedup] = l
    novos = 0
    for dados in lote:
        ex = existentes.get(dados["hash_dedup"])
        if ex is not None:
            ex.preco = dados["preco"]
            ex.km = dados["km"]
            # campos que podem ter melhorado entre coletas (ex.: foto que era lazy)
            if dados.get("foto_url"):
                ex.foto_url = dados["foto_url"]
            if dados.get("cidade") and not ex.cidade:
                ex.cidade = dados["cidade"]
                ex.uf = dados.get("uf") or ex.uf
            ex.ultimo_visto_em = agora
            ex.ativo = True
            continue
        novo = VehicleListing(portal_id=portal_id, primeiro_visto_em=agora,
                              ultimo_visto_em=agora, **dados)
        db.add(novo)
        existentes[dados["hash_dedup"]] = novo  # duplicata no mesmo lote → vira update
        novos += 1
    db.flush()
    return novos


# --------------------------------------------------------------------------- #
# Busca AO VIVO (on-demand) — entra em todos os portais em paralelo
# A VARREDURA dos monitores usa este MESMO pipeline (run_active_monitors).
# --------------------------------------------------------------------------- #


def normalizar_criterios(criterios: dict) -> dict:
    """Critérios prontos p/ coleta + filtro, venham da Busca ou de um monitor salvo.

    - tira chaves vazias (None/""/[]),
    - marca FIPE → canônica ('VW - VolksWagen' → 'Volkswagen'): sem isso a URL dos
      portais e o pós-filtro não casam nada (monitor criado pelo formulário guarda
      o rótulo da FIPE no criterios_json).
    """
    crit = {k: v for k, v in (criterios or {}).items() if v not in (None, "", [])}
    if crit.get("marca"):
        crit["marca"] = marca_canonica(crit["marca"])
    return crit


def _fetch_portal_raws(portal: Portal, criteria: SearchCriteria):
    """Coleta de UM portal (só rede, sem DB — seguro para rodar em thread)."""
    conn = get_connector(portal.slug)
    t0 = time.monotonic()
    tier = AccessTier(portal.min_tier)
    if not conn:
        return [], "sem_conector", "conector não registrado", 0
    try:
        if tier > MAX_TIER_AUTO:
            raise FetchError(f"requer nível {tier} (não habilitado)")
        raws = conn.search(criteria, fetcher_para_tier(tier))
        return raws, "ok", None, int((time.monotonic() - t0) * 1000)
    except (FetchError, NotImplementedError) as e:
        return [], "falha", str(e), int((time.monotonic() - t0) * 1000)
    except Exception as e:  # parsing inesperado
        log.exception("busca ao vivo: erro no portal %s", portal.slug)
        return [], "erro", f"{type(e).__name__}: {e}", int((time.monotonic() - t0) * 1000)


def _grupo_modelo(l: VehicleListing) -> str:
    """Chave modelo+ano (mesmo carro, qualquer versão) — 2º nível da referência.

    A família é o 1º token-NOME do modelo/versão: pula cilindrada ('1.0 16v')
    e a marca repetida no título ('Volkswagen Gol ...' → 'gol'). Sem família
    identificável, NÃO agrupa além da versão (evita juntar carros diferentes).
    """
    marca = (l.marca or "").lower()
    base = l.modelo or l.versao or ""
    fam = None
    for t in base.split():
        if any(c.isdigit() for c in t):
            continue  # cilindrada/ano/16v
        tl = t.lower().strip(".-")
        if marca and (tl == marca or tl in marca.split()):
            continue  # marca repetida no título
        fam = tl
        break
    if not fam:
        return f"{marca}|{l.grupo_chave or '?'}"
    return f"{marca}|{fam}|{l.ano_modelo or '?'}"


def _calcular(listings: list[VehicleListing], params: ScoreParams,
              usar_fipe: bool = True) -> dict:
    """Núcleo do score SEM banco (puro): referência hierárquica (versão+ano →
    modelo+ano) e, só p/ quem não tem comparável em nível nenhum, a FIPE (1x por
    grupo, com teto p/ não travar a busca — no Render o circuit-breaker pula tudo).
    Preenche fipe_valor/faixa_km nos anúncios e devolve {id: ScoreResult}."""
    n_versao: dict[str, int] = {}
    n_modelo: dict[str, int] = {}
    gm_de: dict[int, str] = {}  # _grupo_modelo calculado 1x por anúncio
    for l in listings:
        chave = l.grupo_chave or "?"
        n_versao[chave] = n_versao.get(chave, 0) + 1
        gm = gm_de[id(l)] = _grupo_modelo(l)
        n_modelo[gm] = n_modelo.get(gm, 0) + 1

    MAX_FIPE = 12
    fipe_por_grupo: dict[str, int | None] = {}
    fc = get_fipe_client() if usar_fipe else None
    usa_fipe = bool(fc and fc.valor_disponivel())
    resolvidos = 0
    for l in listings:
        chave = l.grupo_chave or "?"
        if (n_versao[chave] >= params.min_grupo
                or n_modelo[gm_de[id(l)]] >= params.min_grupo
                or chave in fipe_por_grupo):
            continue
        if usa_fipe and resolvidos < MAX_FIPE and l.marca and l.ano_modelo:
            val, _cod = fc.resolver(l.marca, l.modelo, l.ano_modelo, l.versao)
            fipe_por_grupo[chave] = val
            resolvidos += 1

    inputs = []
    for l in listings:
        chave = l.grupo_chave or "?"
        l.fipe_valor = fipe_por_grupo.get(chave)
        l.faixa_km = faixa_de_km(l.km, params.faixas_km)
        if l.preco:
            inputs.append(ScoreInput(id=l.id, grupo_versao=chave,
                                     grupo_modelo=gm_de[id(l)],
                                     preco=l.preco, km=l.km, fipe_valor=l.fipe_valor))
    return {r.id: r for r in calcular_scores(inputs, params)}


def _score_focado(db: Session, listings: list[VehicleListing], params: ScoreParams) -> None:
    """Scoreia APENAS o conjunto da busca e grava em listing_scores (em lote)."""
    if not listings:
        return
    resultados = _calcular(listings, params)
    ids = [l.id for l in listings]
    existentes: dict[int, ListingScore] = {}
    for i in range(0, len(ids), 1000):
        q = select(ListingScore).where(ListingScore.listing_id.in_(ids[i:i + 1000]))
        for sc in db.scalars(q).all():
            existentes[sc.listing_id] = sc
    agora = datetime.now(timezone.utc)
    for lid, r in resultados.items():
        sc = existentes.get(lid)
        if sc is None:
            sc = ListingScore(listing_id=lid)
            db.add(sc)
        sc.preco_ref, sc.desconto = r.preco_ref, r.desconto
        sc.origem_score, sc.score, sc.calculado_em = r.origem_score, r.score, agora
    db.commit()


def _coletar(portais: list[Portal], criteria: SearchCriteria) -> list[tuple]:
    """Coleta paralela (só rede, sem DB nas threads) → [(portal, raws, status, erro, ms)]."""
    if not portais:
        return []
    out = []
    with ThreadPoolExecutor(max_workers=min(8, len(portais))) as ex:
        futs = {ex.submit(_fetch_portal_raws, p, criteria): p for p in portais}
        for fut in as_completed(futs):
            out.append((futs[fut], *fut.result()))
    return out


def _ordenar(rows: list, ordenar: str) -> list:
    """rows = [(listing, score, slug)] na ordem pedida."""
    if ordenar == "desconto":
        # custo-benefício: maior desconto primeiro; sem-ref por preço no fim
        com = sorted([r for r in rows if r[1].score is not None],
                     key=lambda r: r[1].score, reverse=True)
        sem = sorted([r for r in rows if r[1].score is None],
                     key=lambda r: r[0].preco or 10**12)
        return com + sem
    if ordenar == "preco_desc":
        return sorted(rows, key=lambda r: r[0].preco or 0, reverse=True)
    return sorted(rows, key=lambda r: r[0].preco or 10**12)  # preco_asc (igual aos portais)


CACHE_MIN = 30  # resultados coletados há menos que isso são servidos do cache (instantâneo)
MERCADO_DIAS = 45   # só considera anúncios vistos nos últimos N dias
MERCADO_MAX = 4000  # teto de linhas carregadas (evita OOM no free tier ao crescer o banco)


def _mercado_ativo(db: Session, criterios: dict) -> list[VehicleListing]:
    """Anúncios ativos e RECENTES p/ o critério — filtra no SQL (não carrega o banco
    inteiro na memória). Filtra por marca (comparáveis de score são da mesma marca)
    e recência; teto de segurança de memória. O `passa_filtros` refina em Python.
    """
    corte = datetime.now(timezone.utc) - timedelta(days=MERCADO_DIAS)
    q = select(VehicleListing).where(
        VehicleListing.ativo.is_(True),
        VehicleListing.ultimo_visto_em >= corte,
    )
    if criterios.get("marca"):
        q = q.where(VehicleListing.marca.ilike(f"%{criterios['marca']}%"))
    q = q.order_by(VehicleListing.ultimo_visto_em.desc()).limit(MERCADO_MAX)
    return list(db.scalars(q).all())


def _falhas_recentes(db: Session, horas: int = 6) -> list[dict]:
    """Portais ativos cuja ÚLTIMA coleta (nas últimas `horas`) falhou — p/ a resposta
    servida do cache também avisar "sem resultados do CarroSP (bloqueou o servidor)"."""
    corte = datetime.now(timezone.utc) - timedelta(hours=horas)
    linhas = db.execute(
        select(ScrapeLog.status, ScrapeLog.erro, Portal.slug)
        .join(Portal, Portal.id == ScrapeLog.portal_id)
        .where(Portal.ativo.is_(True), ScrapeLog.executado_em >= corte)
        .order_by(ScrapeLog.executado_em.desc()).limit(100)
    ).all()
    ultimo: dict[str, tuple] = {}
    for status, erro, slug in linhas:
        ultimo.setdefault(slug, (status, erro))
    return [{"portal": slug, "status": st, "qtd": 0, "erro": erro}
            for slug, (st, erro) in ultimo.items() if st in ("falha", "erro")]


def buscar_ao_vivo(db: Session, criterios: dict, ordenar: str = "preco_asc",
                   forcar: bool = False) -> dict:
    """Busca multi-portal com CACHE-FIRST.

    Se já há resultados recentes (< CACHE_MIN) para o critério, devolve na hora.
    Senão (ou se `forcar`), coleta ao vivo em paralelo, persiste e scoreia.
    """
    params = get_score_params(db)
    criterios = normalizar_criterios(criterios)
    criteria = SearchCriteria.from_dict(criterios)

    def _naive(dt):
        return dt.replace(tzinfo=None) if (dt and dt.tzinfo) else dt

    # cache-first: olha o mercado já coletado (filtrado no SQL p/ não estourar memória)
    todos = _mercado_ativo(db, criterios)
    matched_listings = [l for l in todos if passa_filtros(l, criterios)]
    corte = datetime.utcnow() - timedelta(minutes=CACHE_MIN)
    frescos = [l for l in matched_listings if l.ultimo_visto_em and _naive(l.ultimo_visto_em) >= corte]
    cacheado = (not forcar) and len(frescos) >= 10

    if cacheado:
        portais_status = [{"portal": "cache", "status": "cache",
                           "qtd": len(matched_listings), "erro": None},
                          *_falhas_recentes(db)]
    else:
        # coleta paralela (rede, sem DB nas threads) → upsert em lote → re-filtra
        portais = db.scalars(select(Portal).where(Portal.ativo.is_(True))).all()
        portais_status = []
        for p, raws, status, erro, dur in _coletar(list(portais), criteria):
            _upsert_lote(db, p.id, [to_listing_dict(r) for r in raws])
            db.add(ScrapeLog(portal_id=p.id, tier_usado=int(p.min_tier), status=status,
                             qtd_resultados=len(raws), erro=erro, duracao_ms=dur))
            portais_status.append({"portal": p.slug, "status": status,
                                   "qtd": len(raws), "erro": erro})
        db.commit()
        todos = _mercado_ativo(db, criterios)
        matched_listings = [l for l in todos if passa_filtros(l, criterios)]

    _score_focado(db, matched_listings, params)

    # 4) monta retorno rankeado
    rows = db.execute(
        select(VehicleListing, ListingScore, Portal.slug)
        .join(ListingScore, ListingScore.listing_id == VehicleListing.id)
        .join(Portal, Portal.id == VehicleListing.portal_id)
        .where(VehicleListing.id.in_([l.id for l in matched_listings]))
    ).all()
    rows = _ordenar(rows, ordenar)
    return {"portais": portais_status, "total": len(rows), "rows": rows}


def buscar_sem_banco(criterios: dict, ordenar: str = "preco_asc",
                     motivo: str = "banco de dados indisponível") -> dict:
    """Busca ao vivo SEM banco (modo degradado). Se o Postgres cair, a busca segue
    funcionando: coleta nos portais padrão, filtra e calcula o Preço de Mercado só
    com os anúncios desta coleta. Nada é gravado (sem cache/histórico)."""
    from app.constants import DEFAULT_SCORE_PARAMS
    from app.seed import PORTAIS

    params = ScoreParams.from_dict(DEFAULT_SCORE_PARAMS)
    criterios = normalizar_criterios(criterios)
    criteria = SearchCriteria.from_dict(criterios)
    portais = [Portal(id=i, nome=nome, slug=slug, min_tier=int(tier), ativo=True)
               for i, (nome, slug, tier, ativo) in enumerate(PORTAIS, start=1) if ativo]
    agora = datetime.now(timezone.utc)
    vistos: set[str] = set()
    listings: list[VehicleListing] = []
    slug_de: dict[int, str] = {}
    portais_status = []
    for p, raws, status, erro, _dur in _coletar(portais, criteria):
        portais_status.append({"portal": p.slug, "status": status,
                               "qtd": len(raws), "erro": erro})
        for raw in raws:
            dados = to_listing_dict(raw)
            if dados["hash_dedup"] in vistos:
                continue
            vistos.add(dados["hash_dedup"])
            l = VehicleListing(portal_id=p.id, primeiro_visto_em=agora,
                               ultimo_visto_em=agora, ativo=True, **dados)
            if not passa_filtros(l, criterios):
                continue
            l.id = -(len(listings) + 1)  # id provisório (não persistido)
            slug_de[l.id] = p.slug
            listings.append(l)

    resultados = _calcular(listings, params, usar_fipe=False)
    rows = []
    for l in listings:
        r = resultados.get(l.id)
        sc = ListingScore(listing_id=l.id,
                          preco_ref=r.preco_ref if r else None,
                          desconto=r.desconto if r else None,
                          origem_score=r.origem_score if r else None,
                          score=r.score if r else None)
        rows.append((l, sc, slug_de[l.id]))
    portais_status.append({"portal": "banco", "status": "indisponivel",
                           "qtd": 0, "erro": motivo})
    rows = _ordenar(rows, ordenar)
    return {"portais": portais_status, "total": len(rows), "rows": rows}


def _vencido(m: Monitor, agora: datetime) -> bool:
    """O monitor já passou da sua frequência desde a última execução?"""
    if not m.ultima_exec_em:
        return True
    ultima = m.ultima_exec_em
    if ultima.tzinfo is None:
        ultima = ultima.replace(tzinfo=timezone.utc)
    return agora - ultima >= timedelta(minutes=max(15, m.frequencia_min or 60))


def run_active_monitors(db: Session, progresso=None, user_id: int | None = None,
                        somente_vencidos: bool = True) -> dict:
    """Varredura dos monitores = o MESMO pipeline da busca ao vivo, por monitor.

    Cada monitor roda `buscar_ao_vivo` com seus critérios (coleta paralela,
    filtros no servidor do CarroSP, cache-first, score focado) e os carros NOVOS
    acima do limite viram alertas + UM e-mail-resumo por monitor.

    - `user_id`: só os monitores desse usuário (botão "Varrer agora").
    - `somente_vencidos`: o agendador passa True → cada monitor respeita a
      própria `frequencia_min`; o botão manual passa False (roda já).
    Monitores sem dono (legado anônimo) não rodam mais.
    `progresso(dict)`: callback opcional p/ reportar andamento (status na UI).
    """
    avisa = progresso or (lambda _d: None)
    params = get_score_params(db)
    agora = datetime.now(timezone.utc)
    q = select(Monitor).where(Monitor.status == MonitorStatus.ATIVO.value,
                              Monitor.user_id.isnot(None))
    if user_id is not None:
        q = q.where(Monitor.user_id == user_id)
    ativos = [m for m in db.scalars(q).all() if not somente_vencidos or _vencido(m, agora)]
    avisa({"monitores_total": len(ativos), "monitores_feitos": 0})

    total_resultados = 0
    notificados = 0
    for i, m in enumerate(ativos, start=1):
        avisa({"monitor_atual": m.nome or f"monitor #{m.id}"})
        try:
            resultado = buscar_ao_vivo(db, dict(m.criterios_json or {}),
                                       ordenar="desconto")
        except Exception:
            log.exception("varredura do monitor %s falhou — segue p/ o próximo", m.id)
            db.rollback()
            avisa({"monitores_feitos": i})
            continue
        total_resultados += resultado["total"]

        threshold = (m.threshold_desconto if m.threshold_desconto is not None
                     else params.threshold_desconto)
        candidatos = [(l, s) for (l, s, _slug) in resultado["rows"]
                      if s.desconto is not None and s.desconto >= threshold]
        novos = []
        for pos, (listing, score) in enumerate(candidatos, start=1):
            if notifications.registrar_match(db, m, listing, score.desconto, pos):
                novos.append((listing, score))
        if novos and "email" in (m.canais_notif or []):
            if notifications.enviar_resumo(db, m, novos):
                notificados += len(novos)
        m.ultima_exec_em = datetime.now(timezone.utc)
        db.commit()
        avisa({"monitores_feitos": i})

    resumo = {"monitores": len(ativos), "resultados": total_resultados,
              "notificados": notificados}
    log.info("varredura concluída: %s", resumo)
    return resumo


def limpeza(db: Session) -> dict:
    """Manutenção diária: anúncios não vistos há muito saem do mercado e logs
    antigos são apagados — mantém o banco (Aiven free) pequeno e as buscas rápidas."""
    from sqlalchemy import delete, update

    agora = datetime.now(timezone.utc)
    corte_anuncio = agora - timedelta(days=settings.limpeza_anuncios_dias)
    corte_log = agora - timedelta(days=settings.limpeza_logs_dias)
    inativados = db.execute(
        update(VehicleListing)
        .where(VehicleListing.ativo.is_(True), VehicleListing.ultimo_visto_em < corte_anuncio)
        .values(ativo=False)
    ).rowcount
    apagados = db.execute(delete(ScrapeLog).where(ScrapeLog.executado_em < corte_log)).rowcount
    db.commit()
    res = {"anuncios_inativados": inativados or 0, "logs_apagados": apagados or 0}
    log.info("limpeza: %s", res)
    return res
