"""Painel consolidado do SGD (Issue 315 / SGD-BE-11) — a visão "home".

Tudo parte de `demand_visibility_scope` (mesmo recorte do RBAC/RLS de
`sgd_demand`); nada aqui abre o universo de demandas por conta própria.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.core.models.user_profile import UserProfile
from apps.core.services.permissions import user_role_slugs, user_states
from apps.sgd.constants import PERFIS_NACIONAIS
from apps.sgd.models.demand import STATUS_CHOICES, STATUS_TERMINAIS, Demand
from apps.sgd.services import business_days, contexto
from apps.sgd.services.approval import demand_visibility_scope, demandas_aguardando_acao
from apps.sgd.services import orcamento as orcamento_service

ZERO = Decimal("0")
LIMITE_FILA = 50
LIMITE_SEM_MOVIMENTACAO = 50

# Status que cada perfil acompanha nos contadores. Perfis sem entrada aqui
# (super-admin, ADT/ACR) veem todos os status.
STATUS_RELEVANTES_POR_PERFIL = {
    "articulador-estadual": ("submetida", "devolvida", "pre_autorizada"),
    "ugp": ("pre_autorizada", "autorizada", "recusada"),
    "fgd": ("autorizada", "em_atendimento", "concluida"),
}
TODOS_OS_STATUS = tuple(valor for valor, _ in STATUS_CHOICES)
ROTULOS_STATUS = dict(STATUS_CHOICES)



def _demandas_do_escopo(user):
    """Subquery por `pk__in` em vez de `.distinct()`: o escopo do Articulador
    junta `etapas`, e um join duplicaria linhas em qualquer `Sum`/`Count`."""
    scope = demand_visibility_scope(user)
    if scope is None:
        return Demand.objects.all()
    return Demand.objects.filter(pk__in=Demand.objects.filter(scope).values("pk"))


def fila_aguardando_acao(user, base_qs, *, limite: int = LIMITE_FILA) -> dict:
    """Mais antiga primeiro; em empate (mesmo dia de espera), maior valor
    primeiro. O empate é por dia — comparar o timestamp exato nunca empataria."""
    qs = (
        demandas_aguardando_acao(user, base_qs)
        .annotate(dia_da_espera=TruncDate("status_alterado_em"))
        .select_related(contexto.CAMINHO_ESTADO, contexto.CAMINHO_TERRITORIO)
        .order_by("dia_da_espera", "-valor_estimado_total", "status_alterado_em", "pk")
    )
    total = qs.count()
    hoje = timezone.localdate()
    itens = []
    for demanda in qs[:limite]:
        territorio = contexto.territorio_da_demanda(demanda)
        itens.append({
            "id": demanda.pk,
            "titulo": demanda.titulo,
            "status": demanda.status,
            "status_alterado_em": demanda.status_alterado_em,
            "dias_em_espera": (hoje - timezone.localdate(demanda.status_alterado_em)).days,
            "valor_estimado": demanda.valor_estimado_total,
            "atividade_id": demanda.activity_id,
            "atividade_titulo": demanda.activity.titulo,
            # Abrangência da demanda (território do solicitante), não da atividade.
            "estado": contexto.estado_da_demanda(demanda),
            "territorio": territorio.nome if territorio else None,
        })
    return {"total": total, "itens": itens}


def contagem_por_status(user, base_qs) -> list[dict]:
    slugs = user_role_slugs(user, tuple(STATUS_RELEVANTES_POR_PERFIL))
    relevantes = (
        {s for slug in slugs for s in STATUS_RELEVANTES_POR_PERFIL[slug]} if slugs else set(TODOS_OS_STATUS)
    )
    contagens = {
        linha["status"]: linha["total"]
        for linha in base_qs.filter(status__in=relevantes).values("status").annotate(total=Count("pk"))
    }
    return [
        {"status": status, "rotulo": ROTULOS_STATUS[status], "total": contagens.get(status, 0)}
        for status in TODOS_OS_STATUS if status in relevantes
    ]


def _territorios_do_adt(user) -> list[int]:
    """Todos os territórios dos perfis `adt-acr` do usuário. Perfil sem
    território é ignorado — nunca vira acesso global (mesma regra de
    `budget._territorios_do_adt`)."""
    return sorted(set(
        UserProfile.objects.filter(
            user=user, perfil__slug="adt-acr", territorio__isnull=False,
        ).values_list("territorio_id", flat=True)
    ))


# A linha do painel de orçamento, a sigla do estado e o id do território dela.
LinhaDoEscopo = tuple[dict, str | None, int | None]


def _linhas_orcamento_do_escopo(user) -> list[LinhaDoEscopo]:
    """Linhas por rubrica no nível do usuário, como `(linha, estado_sigla,
    territorio_id)` — o local acompanha cada linha, senão linhas iguais de
    estados/territórios diferentes ficam indistinguíveis: nacional
    (UGP/FGD/super-admin), estadual (Articulador, um bloco por estado) ou
    territorial (ADT/ACR, um bloco por território)."""
    slugs = user_role_slugs(user, PERFIS_NACIONAIS | {"articulador-estadual", "adt-acr"})
    if slugs & PERFIS_NACIONAIS:
        return [
            (linha, None, None)
            for linha in orcamento_service.painel_orcamento(
                nivel=orcamento_service.Nivel.NACIONAL, estado_sigla=None, territorio_id=None,
            )
        ]
    if "articulador-estadual" in slugs:
        return [
            (linha, sigla, None)
            for sigla in sorted(user_states(user))
            for linha in orcamento_service.painel_orcamento(
                nivel=orcamento_service.Nivel.ESTADUAL, estado_sigla=sigla, territorio_id=None,
            )
        ]
    if "adt-acr" in slugs:
        # `painel_orcamento_para_usuario` resolveria um único território (o
        # primeiro do perfil) e esconderia os alertas dos demais.
        return [
            (linha, None, territorio_id)
            for territorio_id in _territorios_do_adt(user)
            for linha in orcamento_service.painel_orcamento(
                nivel=orcamento_service.Nivel.TERRITORIAL, estado_sigla=None, territorio_id=territorio_id,
            )
        ]
    return []


def alertas_de_saldo(linhas: list[LinhaDoEscopo]) -> list[dict]:
    """Rubricas em faixa amarela/vermelha; vermelho primeiro."""
    alertas = []
    for linha, estado_sigla, territorio_id in linhas:
        if linha["semaforo"] not in {"amarelo", "vermelho"}:
            continue
        alertas.append({
            # Mantidos nulos enquanto o front migra: o saldo não depende mais da Meta.
            "meta_id": None,
            "meta_numero": None,
            "rubrica_id": linha["rubrica"].pk,
            "rubrica_slug": linha["rubrica"].slug,
            "rubrica_nome": linha["rubrica"].nome,
            "nivel": linha["nivel"],
            "estado_sigla": estado_sigla,
            "territorio_id": territorio_id,
            "faixa": linha["semaforo"],
            "percentual_comprometido": orcamento_service.percentual_comprometido(
                linha["valor_comprometido"], linha["valor_aprovado"],
            ),
            "valor_aprovado": linha["valor_aprovado"],
            "valor_comprometido": linha["valor_comprometido"],
            "saldo_disponivel": linha["saldo_disponivel"],
        })
    ordem_faixa = {"vermelho": 0, "amarelo": 1}
    alertas.sort(key=lambda a: (
        ordem_faixa[a["faixa"]], -a["percentual_comprometido"], a["rubrica_nome"],
        a["estado_sigla"] or "", a["territorio_id"] or 0,
    ))
    return alertas


def sem_movimentacao(user, base_qs, *, limite: int = LIMITE_SEM_MOVIMENTACAO) -> dict:
    """Demandas sob responsabilidade do usuário paradas há `DIAS_UTEIS_LIMITE`
    dias úteis ou mais. Responsável = quem aguarda a ação (aprovadores) ou o
    solicitante de uma demanda devolvida — o mesmo critério de
    `responsaveis_pela_etapa_atual`.

    O corte em dias corridos no SQL é seguro: dias úteis nunca passam dos dias
    corridos, então nada que atenda ao critério fica de fora. O corte é no
    início do dia, como a contagem de dias úteis: cortar na hora atual deixava
    de fora, até essa hora, a demanda movida num fim de semana."""
    hoje = timezone.localdate()
    corte = timezone.make_aware(
        datetime.combine(hoje - timedelta(days=business_days.DIAS_UTEIS_LIMITE - 1), time.min),
    )
    qs = base_qs.exclude(status__in=STATUS_TERMINAIS | {"rascunho"}).filter(status_alterado_em__lt=corte)
    sob_responsabilidade = demandas_aguardando_acao(user, qs) | qs.filter(solicitante=user, status="devolvida")
    candidatas = list(
        sob_responsabilidade.select_related(contexto.CAMINHO_ESTADO).order_by("status_alterado_em", "pk")
    )

    calendarios: dict[str | None, object] = {}
    paradas = []
    if candidatas:
        mais_antiga = min(timezone.localdate(d.status_alterado_em) for d in candidatas)
        for demanda in candidatas:
            uf = contexto.calendario_da_demanda(demanda)
            if uf not in calendarios:
                calendarios[uf] = business_days.feriados(uf, mais_antiga, hoje)
            referencia = timezone.localdate(demanda.status_alterado_em)
            dias = business_days.dias_uteis_entre(referencia, hoje, feriados_do_periodo=calendarios[uf])
            if dias < business_days.DIAS_UTEIS_LIMITE:
                continue
            paradas.append({
                "id": demanda.pk,
                "titulo": demanda.titulo,
                "status": demanda.status,
                "status_alterado_em": demanda.status_alterado_em,
                "dias_uteis_parada": dias,
                "estado": uf,
            })
    paradas.sort(key=lambda p: (-p["dias_uteis_parada"], p["id"]))
    return {"total": len(paradas), "itens": paradas[:limite]}


def rubricas_com_orcamento(linhas: list[LinhaDoEscopo]) -> int:
    """Zero quer dizer que não há orçamento lançado no escopo, e não que tudo está abaixo da faixa amarela."""
    return sum(1 for linha, _, _ in linhas if linha["valor_aprovado"] > 0)


def montar_dashboard(user) -> dict:
    base_qs = _demandas_do_escopo(user)
    linhas_orcamento = _linhas_orcamento_do_escopo(user)
    return {
        "perfis": sorted(user_role_slugs(user)),
        "fila_aguardando_acao": fila_aguardando_acao(user, base_qs),
        "contagem_por_status": contagem_por_status(user, base_qs),
        "alertas_saldo": alertas_de_saldo(linhas_orcamento),
        "rubricas_com_orcamento": rubricas_com_orcamento(linhas_orcamento),
        "sem_movimentacao": sem_movimentacao(user, base_qs),
    }
