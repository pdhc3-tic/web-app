from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, OpenApiTypes, extend_schema, extend_schema_view
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.response import Response

from apps.core.permissions import (
    IsADTInTerritory,
    IsArticuladorEstadual,
    IsAuthenticatedActiveAccess,
    IsFGD,
    IsSuperAdmin,
    IsUGP,
)
from apps.core.services.permissions import user_has_role, user_role_slugs, user_states
from apps.sgd.constants import PERFIS_NACIONAIS
from apps.sgd.serializers.remanejamento import (
    AtualizarRemanejamentoSerializer,
    BudgetIncreaseRequestSerializer,
    BudgetTransferSerializer,
    DecidirRemanejamentoSerializer,
    DecisaoRemanejamentoRespostaSerializer,
    DevolverRemanejamentoSerializer,
    ParecerSerializer,
    SolicitarRecursoExtraSerializer,
    TransferenciasExportacaoQuerySerializer,
    TransferenciasQuerySerializer,
)
from apps.sgd.exceptions import RegraDeNegocio
from apps.sgd.serializers.erros import ERRO_DE_DOMINIO
from apps.sgd.services import contexto
from apps.sgd.services import recurso_extra as recurso_extra_service
from apps.sgd.services import remanejamento as remanejamento_service
from apps.sgp.models import BudgetIncreaseRequest
from apps.sgp.services.exportacao import CONTENT_TYPES, Arquivo, gerar_arquivo
from apps.sgp.views.exportacao import arquivo_response

PERFIS_DA_DECISAO = {"super-admin", "ugp"}


class RemanejamentoPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100


def pedidos_visiveis(user):
    """UGP, FGD (leitura) e Super Admin veem tudo; o Articulador, os pedidos dos seus
    estados; os demais, só os próprios."""
    qs = BudgetIncreaseRequest.objects.select_related(
        "user", "rubrica", "parecer_por", "decidido_por", contexto.CAMINHO_ESTADO,
    )
    perfis = user_role_slugs(user, ("super-admin", "ugp", "fgd", "articulador-estadual"))
    if perfis & PERFIS_NACIONAIS:
        return qs
    if "articulador-estadual" in perfis:
        return qs.filter(contexto.filtro_de_pedido_por_estado(user_states(user)))
    return qs.filter(user=user)


def _exigir_dono(pedido, user) -> None:
    if pedido.user_id != user.pk and not user_has_role(user, "super-admin"):
        raise PermissionDenied("Só o solicitante pode alterar o pedido.")


def _filtros_do_historico(serializer_class, request) -> dict:
    """Recusa o parâmetro que não conhece: um filtro ignorado em silêncio devolveria o
    histórico nacional inteiro como se estivesse filtrado. `limit` e `offset` passam também
    na exportação, que os ignora, para o link poder reaproveitar a querystring da tela."""
    desconhecidos = sorted(set(request.query_params) - {*serializer_class().fields, "limit", "offset"})
    if desconhecidos:
        raise RegraDeNegocio("Parâmetro(s) não aceito(s): " + ", ".join(desconhecidos) + ".")
    entrada = serializer_class(data=request.query_params)
    entrada.is_valid(raise_exception=True)
    return entrada.validated_data


class RecursoExtraMixin:
    """Atalho 'Solicitar recurso extra' da demanda bloqueada pelas duas travas (SGD §4.1)."""

    def get_permissions(self):
        if self.action == "solicitar_recurso_extra":
            return [IsAuthenticatedActiveAccess(), (IsADTInTerritory | IsSuperAdmin)()]
        return super().get_permissions()

    @extend_schema(
        request=SolicitarRecursoExtraSerializer,
        responses={201: BudgetIncreaseRequestSerializer, 400: ERRO_DE_DOMINIO},
        description="Pedido de recurso extra para a demanda barrada pelo limite individual (SGD §4.1).",
    )
    @action(detail=True, methods=["post"], url_path="solicitar-recurso-extra")
    def solicitar_recurso_extra(self, request, pk=None):
        demanda = get_object_or_404(self.get_queryset(), pk=pk)
        if demanda.solicitante_id != request.user.pk and not user_has_role(request.user, "super-admin"):
            raise PermissionDenied("Só o solicitante pode pedir recurso extra para a demanda.")
        entrada = SolicitarRecursoExtraSerializer(data=request.data)
        entrada.is_valid(raise_exception=True)
        pedido = recurso_extra_service.criar(demanda=demanda, usuario=request.user, **entrada.validated_data)
        return Response(BudgetIncreaseRequestSerializer(pedido).data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "status", OpenApiTypes.STR, many=True, explode=True,
                enum=[*sorted(BudgetIncreaseRequest.Status.values), "todos"],
                description=(
                    "Repetível. Sem o parâmetro, UGP e Super Admin recebem só os pedidos com parecer; "
                    "`todos` desliga o filtro."
                ),
            ),
            OpenApiParameter("demanda", OpenApiTypes.INT, description="Id da demanda."),
        ],
        responses={200: BudgetIncreaseRequestSerializer(many=True), 400: ERRO_DE_DOMINIO},
    ),
    retrieve=extend_schema(responses=BudgetIncreaseRequestSerializer),
    partial_update=extend_schema(
        request=AtualizarRemanejamentoSerializer,
        responses={200: BudgetIncreaseRequestSerializer, 400: ERRO_DE_DOMINIO},
    ),
)
class RemanejamentoViewSet(viewsets.ViewSet):
    """Pedidos de recurso extra e a fila de decisão da UGP."""

    # Num ViewSet não genérico, só para o drf-spectacular: o tipo do `{id}` e o
    # envelope paginado da listagem e de `transferencias`.
    queryset = BudgetIncreaseRequest.objects.none()
    pagination_class = RemanejamentoPagination

    PERMISSAO_POR_ACAO = {
        "partial_update": (IsADTInTerritory | IsSuperAdmin),
        "submeter": (IsADTInTerritory | IsSuperAdmin),
        "parecer": (IsArticuladorEstadual | IsSuperAdmin),
        "devolver": (IsArticuladorEstadual | IsSuperAdmin),
        "decidir": (IsUGP | IsSuperAdmin),
        # Remanejamento é da coordenação; a FGD acompanha em leitura.
        "transferencias": (IsUGP | IsSuperAdmin | IsFGD),
        "exportar_transferencias": (IsUGP | IsSuperAdmin | IsFGD),
    }

    def get_permissions(self):
        permissao = self.PERMISSAO_POR_ACAO.get(self.action)
        if permissao is None:
            return [IsAuthenticatedActiveAccess()]
        return [IsAuthenticatedActiveAccess(), permissao()]

    def _pedido(self, request, pk):
        return get_object_or_404(pedidos_visiveis(request.user), pk=pk)

    def list(self, request):
        qs = pedidos_visiveis(request.user)
        filtros = request.query_params.getlist("status")
        if not filtros and user_role_slugs(request.user, tuple(PERFIS_DA_DECISAO)):
            filtros = [BudgetIncreaseRequest.Status.COM_PARECER]
        if filtros and "todos" not in filtros:
            qs = qs.filter(status__in=filtros)
        demanda = request.query_params.get("demanda")
        if demanda:
            try:
                demanda_id = int(demanda)
            except ValueError:
                raise ValidationError({"demanda": "Informe o id numérico da demanda."})
            # `demanda_id` é texto no pedido: compara com o id normalizado ("041" → "41").
            qs = qs.filter(demanda_id=str(demanda_id))
        paginador = RemanejamentoPagination()
        pagina = paginador.paginate_queryset(qs.order_by("-criado_em", "-id"), request)
        return paginador.get_paginated_response(BudgetIncreaseRequestSerializer(pagina, many=True).data)

    @extend_schema(
        parameters=[TransferenciasQuerySerializer],
        responses={200: BudgetTransferSerializer(many=True), 400: ERRO_DE_DOMINIO},
    )
    @action(detail=False, methods=["get"], url_path="transferencias")
    def transferencias(self, request):
        """Remanejamentos efetivados: o excedente autorizado na demanda (`pontual`), o
        que cobriu o pool na decisão de recurso extra (`elevacao_limite`) e o feito
        direto pela coordenação (escopo em branco)."""
        entrada = _filtros_do_historico(TransferenciasQuerySerializer, request)
        qs = remanejamento_service.filtrar_transferencias(entrada)
        paginador = RemanejamentoPagination()
        pagina = paginador.paginate_queryset(qs, request)
        return paginador.get_paginated_response(
            BudgetTransferSerializer(pagina, many=True, context={"request": request}).data,
        )

    @extend_schema(
        parameters=[TransferenciasExportacaoQuerySerializer],
        responses={
            (200, "text/csv"): OpenApiResponse(OpenApiTypes.BINARY, description="Arquivo CSV."),
            (200, CONTENT_TYPES["xlsx"]): OpenApiResponse(OpenApiTypes.BINARY, description="Arquivo XLSX."),
            400: ERRO_DE_DOMINIO,
        },
    )
    @action(detail=False, methods=["get"], url_path="transferencias/exportar")
    def exportar_transferencias(self, request):
        """O histórico de remanejamentos com os filtros da listagem, para a prestação de contas."""
        entrada = _filtros_do_historico(TransferenciasExportacaoQuerySerializer, request)
        formato = entrada["formato"]
        qs = remanejamento_service.filtrar_transferencias(entrada)
        conteudo = gerar_arquivo(
            remanejamento_service.COLUNAS_DA_EXPORTACAO, remanejamento_service.linhas_da_exportacao(qs),
            formato, "Remanejamentos",
        )
        carimbo = timezone.localtime().strftime("%Y-%m-%d_%H-%M-%S")
        return arquivo_response(Arquivo(
            conteudo=conteudo, nome=f"remanejamentos_{carimbo}.{formato}", content_type=CONTENT_TYPES[formato],
        ))

    def retrieve(self, request, pk=None):
        return Response(BudgetIncreaseRequestSerializer(self._pedido(request, pk)).data)

    def partial_update(self, request, pk=None):
        pedido = self._pedido(request, pk)
        _exigir_dono(pedido, request.user)
        entrada = AtualizarRemanejamentoSerializer(data=request.data, partial=True)
        entrada.is_valid(raise_exception=True)
        pedido = recurso_extra_service.editar(pedido, usuario=request.user, **entrada.validated_data)
        return Response(BudgetIncreaseRequestSerializer(pedido).data)

    @extend_schema(request=None, responses={200: BudgetIncreaseRequestSerializer, 400: ERRO_DE_DOMINIO})
    @action(detail=True, methods=["post"], url_path="submeter")
    def submeter(self, request, pk=None):
        pedido = self._pedido(request, pk)
        _exigir_dono(pedido, request.user)
        pedido = recurso_extra_service.submeter_pedido(pedido, usuario=request.user)
        return Response(BudgetIncreaseRequestSerializer(pedido).data)

    @extend_schema(request=ParecerSerializer, responses={200: BudgetIncreaseRequestSerializer, 400: ERRO_DE_DOMINIO})
    @action(detail=True, methods=["post"], url_path="parecer")
    def parecer(self, request, pk=None):
        pedido = self._pedido(request, pk)
        entrada = ParecerSerializer(data=request.data)
        entrada.is_valid(raise_exception=True)
        pedido = recurso_extra_service.emitir_parecer(pedido, usuario=request.user, **entrada.validated_data)
        return Response(BudgetIncreaseRequestSerializer(pedido).data)

    @extend_schema(
        request=DevolverRemanejamentoSerializer,
        responses={200: BudgetIncreaseRequestSerializer, 400: ERRO_DE_DOMINIO},
    )
    @action(detail=True, methods=["post"], url_path="devolver")
    def devolver(self, request, pk=None):
        pedido = self._pedido(request, pk)
        entrada = DevolverRemanejamentoSerializer(data=request.data)
        entrada.is_valid(raise_exception=True)
        pedido = recurso_extra_service.devolver_pedido(pedido, usuario=request.user, **entrada.validated_data)
        return Response(BudgetIncreaseRequestSerializer(pedido).data)

    @extend_schema(
        request=DecidirRemanejamentoSerializer,
        responses={200: DecisaoRemanejamentoRespostaSerializer, 400: ERRO_DE_DOMINIO},
    )
    @action(detail=True, methods=["post"], url_path="decidir")
    def decidir(self, request, pk=None):
        pedido = self._pedido(request, pk)
        entrada = DecidirRemanejamentoSerializer(data=request.data)
        entrada.is_valid(raise_exception=True)
        resultado = recurso_extra_service.decidir(pedido, usuario=request.user, **entrada.validated_data)
        transferencia = resultado["transferencia"]
        return Response({
            **BudgetIncreaseRequestSerializer(resultado["pedido"]).data,
            "transferencia_id": transferencia.pk if transferencia else None,
        })
