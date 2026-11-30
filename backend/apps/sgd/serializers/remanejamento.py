from functools import cached_property

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.core.storage import get_storage
from apps.sgp.budget.documentos import link_de_leitura
from apps.sgp.models import BudgetIncreaseRequest, BudgetPool, BudgetRubrica, BudgetTransfer, ExportJob
from apps.sgd.services.recurso_extra import DECISOES

# Nome fixo no schema (`DecisaoRecursoExtraEnum`, em `ENUM_NAME_OVERRIDES`).
DECISOES_DO_RECURSO_EXTRA = sorted(DECISOES)


class BudgetIncreaseRequestSerializer(serializers.ModelSerializer):
    solicitante_nome = serializers.CharField(source="user.nome", read_only=True)
    rubrica = serializers.SlugRelatedField(slug_field="slug", read_only=True)
    rubrica_nome = serializers.CharField(source="rubrica.nome", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    transicoes_permitidas = serializers.SerializerMethodField()
    parecer_por_nome = serializers.CharField(source="parecer_por.nome", read_only=True, allow_null=True)
    decidido_por_nome = serializers.CharField(source="decidido_por.nome", read_only=True, allow_null=True)

    class Meta:
        model = BudgetIncreaseRequest
        fields = [
            "id", "user", "solicitante_nome", "rubrica", "rubrica_nome", "valor_solicitado",
            "valor_aprovado", "periodo_aplicacao", "activity", "demanda_id", "justificativa",
            "status", "status_display", "transicoes_permitidas",
            "parecer_articulador", "parecer_por", "parecer_por_nome",
            "justificativa_decisao", "decidido_por", "decidido_por_nome", "decidido_em",
            "criado_em", "atualizado_em",
        ]
        read_only_fields = fields

    def get_transicoes_permitidas(self, obj) -> list[str]:
        return sorted(obj.get_transicoes_permitidas())


class DecisaoRemanejamentoRespostaSerializer(BudgetIncreaseRequestSerializer):
    """Resposta de `decidir`: o pedido e o remanejamento que cobriu o pool, se houve."""

    transferencia_id = serializers.IntegerField(allow_null=True, read_only=True)

    class Meta(BudgetIncreaseRequestSerializer.Meta):
        fields = [*BudgetIncreaseRequestSerializer.Meta.fields, "transferencia_id"]
        read_only_fields = fields


class SolicitarRecursoExtraSerializer(serializers.Serializer):
    rubrica = serializers.SlugRelatedField(slug_field="slug", queryset=BudgetRubrica.objects.filter(ativo=True))
    valor_solicitado = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False,
        help_text="No mínimo o que falta no limite individual; omitido, assume esse valor.",
    )
    justificativa = serializers.CharField()
    periodo_aplicacao = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    submeter = serializers.BooleanField(required=False, default=True)


class AtualizarRemanejamentoSerializer(serializers.Serializer):
    valor_solicitado = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False)
    justificativa = serializers.CharField(required=False)
    periodo_aplicacao = serializers.CharField(max_length=100, required=False, allow_blank=True)


class ParecerSerializer(serializers.Serializer):
    parecer = serializers.CharField()


class DevolverRemanejamentoSerializer(serializers.Serializer):
    justificativa = serializers.CharField()


class DecidirRemanejamentoSerializer(serializers.Serializer):
    decisao = serializers.ChoiceField(choices=DECISOES_DO_RECURSO_EXTRA)
    valor_aprovado = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=0, required=False,
        help_text="Só na aprovação parcial.",
    )
    justificativa = serializers.CharField()
    origem_allocation = serializers.PrimaryKeyRelatedField(
        queryset=BudgetPool.objects.all(), required=False, allow_null=True, default=None,
        help_text="Pool estadual ou nacional que cobre o que faltar no pool territorial.",
    )


class PoolDoRemanejamentoSerializer(serializers.ModelSerializer):
    estado = serializers.CharField(source="estado.sigla", read_only=True, allow_null=True)
    territorio = serializers.CharField(source="territorio.nome", read_only=True, allow_null=True)

    class Meta:
        model = BudgetPool
        fields = ["id", "nivel", "estado", "territorio"]
        read_only_fields = fields


class BudgetTransferSerializer(serializers.ModelSerializer):
    """Remanejamento efetivado. Sem o IP de quem aprovou: é dado pessoal,
    e a trilha de auditoria só o mostra ao Super Admin."""

    origem = PoolDoRemanejamentoSerializer(source="pool_origem", read_only=True)
    destino = PoolDoRemanejamentoSerializer(source="pool_destino", read_only=True)
    rubrica = serializers.SlugRelatedField(source="pool_destino.rubrica", slug_field="slug", read_only=True)
    escopo_display = serializers.CharField(source="get_escopo_display", read_only=True)
    aprovado_por_nome = serializers.CharField(source="aprovado_por.nome", read_only=True, allow_null=True)
    pedido = serializers.IntegerField(source="increase_request_id", read_only=True, allow_null=True)
    documento_url = serializers.SerializerMethodField()

    class Meta:
        model = BudgetTransfer
        fields = [
            "id", "tipo", "escopo", "escopo_display", "origem", "destino", "rubrica", "valor", "motivo",
            "saldo_origem_antes", "saldo_origem_depois", "saldo_destino_antes", "saldo_destino_depois",
            "aprovado_por", "aprovado_por_nome", "pedido", "demanda_id", "solicitacao_id", "documento_url",
            "criado_em",
        ]
        read_only_fields = fields

    @cached_property
    def _storage(self):
        # Numa listagem o serializer filho é um só: o storage é criado uma vez por resposta.
        return get_storage()

    @extend_schema_field(serializers.CharField(
        allow_null=True,
        help_text="Link de leitura do documento de respaldo, válido por 5 minutos. Nulo sem documento.",
    ))
    def get_documento_url(self, obj):
        if not obj.documento_key:
            return None
        return link_de_leitura(obj.documento_key, self.context.get("request"), self._storage)


class TransferenciasQuerySerializer(serializers.Serializer):
    demanda = serializers.IntegerField(
        required=False, error_messages={"invalid": "Informe o id numérico da demanda."},
    )
    escopo = serializers.ChoiceField(choices=sorted(BudgetTransfer.Escopo.values), required=False)
    rubrica = serializers.SlugField(required=False, help_text="Slug da rubrica.")
    territorio = serializers.IntegerField(
        required=False, help_text="Id do território da origem ou do destino.",
    )
    periodo_inicio = serializers.DateField(required=False, help_text="Efetivados a partir desta data.")
    periodo_fim = serializers.DateField(required=False, help_text="Efetivados até esta data, inclusive.")
    aprovado_por = serializers.IntegerField(required=False, help_text="Id de quem efetivou.")

    def validate(self, attrs):
        inicio, fim = attrs.get("periodo_inicio"), attrs.get("periodo_fim")
        if inicio and fim and fim < inicio:
            raise serializers.ValidationError({"periodo_fim": "Deve ser igual ou posterior a `periodo_inicio`."})
        return attrs


class TransferenciasExportacaoQuerySerializer(TransferenciasQuerySerializer):
    formato = serializers.ChoiceField(
        choices=sorted(ExportJob.Formato.values), default=ExportJob.Formato.CSV, required=False,
    )
