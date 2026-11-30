"""Remanejamento de saldo estadual ou nacional para o pool territorial do solicitante.

Um serviço só para as duas formas que o SGD tem de cobrir saldo com outro nível: a
decisão do recurso extra, que eleva o limite individual, e o excedente pontual que a
UGP autoriza na própria demanda (remanejamento emergencial), que não eleva.

Ordem de lock: `SpendingLimit` → `BudgetPool` (em ordem de pk), a de
`backend/docs/orcamento.md`.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal

from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.core.signals.audit import get_audit_context
from apps.sgd.exceptions import RegraDeNegocio
from apps.sgd.services import auditoria as auditoria_service
from apps.sgd.services import balance as balance_service
from apps.sgd.services import notifications as notifications_service
from apps.sgd.services import orcamento as orcamento_service
from apps.core.models.user import User
from apps.sgp.models import BudgetPool, BudgetTransfer

ZERO = Decimal("0")

ENTIDADE_REMANEJAMENTO = "BudgetTransfer"

Escopo = BudgetTransfer.Escopo


def exigir_origem_acima_do_territorio(origem: BudgetPool, destino: BudgetPool | None = None) -> None:
    """Com `destino`, confere também a hierarquia dos pools: o saldo estadual só
    cobre territórios do próprio estado; o nacional cobre qualquer um."""
    if origem.nivel not in (orcamento_service.Nivel.ESTADUAL, orcamento_service.Nivel.NACIONAL):
        raise RegraDeNegocio("O remanejamento só pode vir de saldo estadual ou nacional.", campo="origem_allocation")
    if destino is None or origem.nivel != orcamento_service.Nivel.ESTADUAL:
        return
    estados_do_destino = (destino.territorio.estados or []) if destino.territorio else []
    if origem.estado is None or origem.estado.sigla not in estados_do_destino:
        raise RegraDeNegocio(
            "O saldo estadual só cobre territórios do próprio estado. Use a alocação do estado do "
            "território ou uma nacional.",
            campo="origem_allocation",
        )


def remanejar_para_pool(*, origem: BudgetPool, destino: BudgetPool, valor: Decimal, motivo: str,
                        usuario, escopo: str, increase_request=None, demanda_id: str | None = None,
                        solicitacao_id: str | None = None) -> BudgetTransfer:
    """`origem` e `destino` já travados por quem chama, que também já decidiu `valor`."""
    origem_antes, destino_antes = orcamento_service.saldo_do_pool(origem), orcamento_service.saldo_do_pool(destino)
    orcamento_service.remanejar(origem=origem, destino=destino, valor=valor, usuario=usuario, justificativa=motivo)
    origem.refresh_from_db()
    destino.refresh_from_db()

    transferencia = BudgetTransfer.objects.create(
        tipo=BudgetTransfer.Tipo.ENTRE_NIVEIS, escopo=escopo, pool_origem=origem, pool_destino=destino,
        valor=valor, motivo=motivo,
        saldo_origem_antes=origem_antes, saldo_origem_depois=orcamento_service.saldo_do_pool(origem),
        saldo_destino_antes=destino_antes, saldo_destino_depois=orcamento_service.saldo_do_pool(destino),
        aprovado_por=usuario, ip=get_audit_context()["ip"], increase_request=increase_request,
        demanda_id=demanda_id, solicitacao_id=solicitacao_id,
    )
    auditoria_service.registrar_evento(
        acao="remanejamento.efetivado", entidade=ENTIDADE_REMANEJAMENTO, entidade_id=transferencia.pk,
        usuario=usuario,
        anteriores={"saldo_origem": str(origem_antes), "saldo_destino": str(destino_antes)},
        novos={
            "valor": str(valor), "escopo": escopo,
            "pedido": increase_request.pk if increase_request is not None else None,
            "demanda": demanda_id, "solicitacao": solicitacao_id,
            "origem": origem.pk, "destino": destino.pk,
            "saldo_origem": str(transferencia.saldo_origem_depois),
            "saldo_destino": str(transferencia.saldo_destino_depois),
        },
    )
    destinatarios = {
        u.pk: u for pool in (origem, destino) for u in orcamento_service.responsaveis_do_pool(pool)
    }
    notifications_service.notificar_remanejamento_efetivado(transferencia, list(destinatarios.values()))
    return transferencia


def calcular_excedente(*, aumento: Decimal, saldo_limite: Decimal, saldo_pool: Decimal) -> tuple[Decimal, Decimal]:
    """(parte acima do limite individual, valor a remanejar): remaneja o maior entre o
    que passa do limite e o que falta no pool. Saldo negativo no limite vem de
    excedente autorizado antes deste fluxo e não cobre nada."""
    if aumento <= ZERO:
        return ZERO, ZERO
    acima_do_limite = max(aumento - max(saldo_limite, ZERO), ZERO)
    acima_do_pool = max(aumento - saldo_pool, ZERO)
    return acima_do_limite, max(acima_do_limite, acima_do_pool)


def exigir_origem_da_solicitacao(
    origem: BudgetPool, solicitacao, destino: BudgetPool | None = None,
) -> None:
    exigir_origem_acima_do_territorio(origem, destino)
    if origem.rubrica_id != solicitacao.rubrica_id:
        raise RegraDeNegocio(
            "A alocação de origem precisa ser da mesma rubrica da solicitação que excede.",
            campo="origem_allocation",
        )


def cobrir_excedente(solicitacao, novo_valor: Decimal, *, origem: BudgetPool, justificativa: str,
                     usuario) -> tuple[Decimal, BudgetTransfer | None]:
    """Remaneja de `origem` o que o aumento da reserva para `novo_valor` passa do limite
    individual ou do pool territorial (o maior dos dois). Devolve a parte acima do
    limite individual, que `ajustar_duas_travas` deixa fora do limite, e a
    transferência.

    Sem nada acima do limite nem do pool, não remaneja: (zero, None)."""
    exigir_origem_da_solicitacao(origem, solicitacao)
    limite = balance_service.travar_limite_da_solicitacao(solicitacao)
    balance_service.reler_reserva(solicitacao)
    aumento = novo_valor - solicitacao.valor_reservado
    if limite is None or not solicitacao.reserva_ativa or aumento <= ZERO:
        return ZERO, None

    # O pool da reserva, que é o que o ajuste move, e não o do perfil atual do
    # solicitante, que pode ter mudado depois da submissão.
    destino = orcamento_service.pool_da_reserva(solicitacao)
    if destino is None:
        raise RegraDeNegocio(f"A solicitação #{solicitacao.pk} não tem reserva no pool territorial.")
    travadas = orcamento_service.travar_pools({origem.pk, destino.pk})
    origem, destino = travadas[origem.pk], travadas[destino.pk]
    exigir_origem_acima_do_territorio(origem, destino)
    acima_do_limite, valor = calcular_excedente(
        aumento=aumento, saldo_limite=limite.saldo_disponivel, saldo_pool=orcamento_service.saldo_do_pool(destino),
    )
    if valor == ZERO:
        return ZERO, None

    transferencia = remanejar_para_pool(
        origem=origem, destino=destino, valor=valor, usuario=usuario, escopo=Escopo.PONTUAL,
        motivo=f"Excedente autorizado na demanda #{solicitacao.demanda_id}: {justificativa}",
        demanda_id=str(solicitacao.demanda_id), solicitacao_id=str(solicitacao.pk),
    )
    return acima_do_limite, transferencia


# ---------------------------------------------------------------------------
# Histórico de remanejamentos: listagem e exportação
# ---------------------------------------------------------------------------

COLUNAS_DA_EXPORTACAO = (
    ("criado_em", "Data"),
    ("rubrica", "Rubrica"),
    ("tipo", "Tipo"),
    ("escopo", "Escopo"),
    ("origem", "Origem"),
    ("destino", "Destino"),
    ("valor", "Valor (R$)"),
    ("saldo_origem_antes", "Saldo da origem antes (R$)"),
    ("saldo_origem_depois", "Saldo da origem depois (R$)"),
    ("saldo_destino_antes", "Saldo do destino antes (R$)"),
    ("saldo_destino_depois", "Saldo do destino depois (R$)"),
    ("aprovado_por", "Aprovado por"),
    ("motivo", "Motivo"),
    ("documento", "Documento de respaldo"),
)


def filtrar_transferencias(filtros: dict) -> QuerySet[BudgetTransfer]:
    """`filtros` já validados por `TransferenciasQuerySerializer`."""
    qs = BudgetTransfer.objects.select_related(
        "pool_origem__estado", "pool_origem__territorio",
        "pool_destino__estado", "pool_destino__territorio", "pool_destino__rubrica",
        "aprovado_por",
    )
    if (demanda := filtros.get("demanda")) is not None:
        # `demanda_id` é texto: compara com o id normalizado ("041" → "41").
        qs = qs.filter(demanda_id=str(demanda))
    if escopo := filtros.get("escopo"):
        qs = qs.filter(escopo=escopo)
    if rubrica := filtros.get("rubrica"):
        qs = qs.filter(pool_destino__rubrica__slug=rubrica)
    if (territorio := filtros.get("territorio")) is not None:
        qs = qs.filter(Q(pool_origem__territorio_id=territorio) | Q(pool_destino__territorio_id=territorio))
    if inicio := filtros.get("periodo_inicio"):
        qs = qs.filter(criado_em__date__gte=inicio)
    if fim := filtros.get("periodo_fim"):
        qs = qs.filter(criado_em__date__lte=fim)
    if (aprovado_por := filtros.get("aprovado_por")) is not None:
        qs = qs.filter(aprovado_por_id=aprovado_por)
    return qs.order_by("-criado_em", "-id")


def aprovadores() -> list[dict]:
    """Quem já efetivou algum remanejamento, para o filtro `aprovado_por` do histórico.
    Sem o filtro de ativo: quem já saiu continua no histórico e no filtro dele."""
    return list(
        User.objects.filter(remanejamentos_aprovados__isnull=False)
        .distinct().order_by("nome", "pk").values("id", "nome")
    )


def _local_do_pool(pool: BudgetPool) -> str:
    if pool.territorio_id:
        return f"{pool.get_nivel_display()} — {pool.territorio.nome}"
    if pool.estado_id:
        return f"{pool.get_nivel_display()} — {pool.estado.sigla}"
    return pool.get_nivel_display()


# Texto que começa com um destes vira fórmula ao abrir o arquivo no Excel ou no LibreOffice.
INICIO_DE_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _sem_formula(texto: str) -> str:
    return f"'{texto}" if texto.startswith(INICIO_DE_FORMULA) else texto


def linhas_da_exportacao(transferencias: QuerySet[BudgetTransfer]) -> Iterator[dict]:
    for transferencia in transferencias.iterator(chunk_size=500):
        yield {
            "criado_em": timezone.localtime(transferencia.criado_em).strftime("%Y-%m-%d %H:%M"),
            "rubrica": transferencia.pool_destino.rubrica.nome,
            "tipo": transferencia.get_tipo_display(),
            "escopo": transferencia.get_escopo_display() if transferencia.escopo else "Direto da coordenação",
            "origem": _local_do_pool(transferencia.pool_origem),
            "destino": _local_do_pool(transferencia.pool_destino),
            "valor": f"{transferencia.valor:.2f}",
            "saldo_origem_antes": f"{transferencia.saldo_origem_antes:.2f}",
            "saldo_origem_depois": f"{transferencia.saldo_origem_depois:.2f}",
            "saldo_destino_antes": f"{transferencia.saldo_destino_antes:.2f}",
            "saldo_destino_depois": f"{transferencia.saldo_destino_depois:.2f}",
            "aprovado_por": _sem_formula(transferencia.aprovado_por.nome) if transferencia.aprovado_por else "",
            "motivo": _sem_formula(transferencia.motivo),
            "documento": transferencia.documento_url,
        }
