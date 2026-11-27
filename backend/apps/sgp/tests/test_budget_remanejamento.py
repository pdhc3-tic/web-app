import threading
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TransactionTestCase

from apps.core.tests.factories import StateFactory, UserFactory
from apps.sgp.budget import services as budget_service
from apps.sgp.models import BudgetPool, BudgetTransaction, BudgetTransfer
from apps.sgp.tests.factories import BudgetPoolFactory, BudgetRubricaFactory

pytestmark = pytest.mark.django_db

Nivel = BudgetPool.Nivel
Tipo = BudgetTransaction.Tipo

REMANEJAR_URL = "/api/v1/sgp/orcamento/remanejamentos/"


def transacoes_url(pk):
    return f"/api/v1/sgp/orcamento/alocacoes/{pk}/transacoes/"


def dois_pools_da_mesma_rubrica(*, valor_origem=Decimal("1000"), valor_destino=Decimal("500")):
    rubrica = BudgetRubricaFactory()
    estado_a = StateFactory(sigla="RN", nome="Rio Grande do Norte")
    estado_b = StateFactory(sigla="CE", nome="Ceará")
    origem = BudgetPoolFactory(
        rubrica=rubrica, nivel=Nivel.ESTADUAL,
        estado=estado_a, territorio=None, valor_alocado=valor_origem,
    )
    destino = BudgetPoolFactory(
        rubrica=rubrica, nivel=Nivel.ESTADUAL,
        estado=estado_b, territorio=None, valor_alocado=valor_destino,
    )
    return origem, destino


class TestRemanejamentoValido:
    def test_fica_no_historico_com_saldos_e_aprovador(self, auth_client_super_admin, usuario_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "300.00", "justificativa": "Demanda emergencial na CE.",
            },
            format="json",
        )

        assert response.status_code == 201
        registro = BudgetTransfer.objects.get()
        assert (registro.pool_origem_id, registro.pool_destino_id) == (origem.pk, destino.pk)
        assert registro.tipo == BudgetTransfer.Tipo.ENTRE_TERRITORIOS
        assert registro.escopo == ""
        assert registro.motivo == "Demanda emergencial na CE."
        assert (registro.saldo_origem_antes, registro.saldo_origem_depois) == (Decimal("1000"), Decimal("700"))
        assert (registro.saldo_destino_antes, registro.saldo_destino_depois) == (Decimal("500"), Decimal("800"))
        assert registro.aprovado_por == usuario_super_admin

    def test_remanejamento_valido(self, auth_client_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "300.00", "justificativa": "Demanda emergencial na CE.",
            },
            format="json",
        )

        assert response.status_code == 201
        origem.refresh_from_db()
        destino.refresh_from_db()
        assert origem.valor_alocado == Decimal("700.00")
        assert destino.valor_alocado == Decimal("800.00")
        assert len(response.data) == 2
        assert {t["tipo"] for t in response.data} == {"remanejamento"}
        debito, credito = response.data
        assert debito["justificativa"] == credito["justificativa"] == "Demanda emergencial na CE."
        assert debito["criado_por"] == credito["criado_por"]
        assert Decimal(debito["valor"]) == Decimal("-300.00")
        assert Decimal(credito["valor"]) == Decimal("300.00")

    def test_remanejamento_entre_niveis_diferentes(self, auth_client_super_admin, state_rn, territory_rn):
        # o cenário que motiva a feature (SGP §6.7): UGP cobre um território
        # sem saldo usando o saldo do próprio estado — não é estadual↔estadual.
        rubrica = BudgetRubricaFactory()
        estadual = BudgetPoolFactory(
            rubrica=rubrica, nivel=Nivel.ESTADUAL,
            estado=state_rn, territorio=None, valor_alocado=Decimal("500"),
        )
        territorial = BudgetPoolFactory(
            rubrica=rubrica, nivel=Nivel.TERRITORIAL,
            territorio=territory_rn, valor_alocado=Decimal("100"),
            valor_comprometido=Decimal("100"),  # saldo territorial zerado
        )

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": estadual.pk, "destino_allocation": territorial.pk,
                "valor": "50.00", "justificativa": "Território sem saldo, estado cobre.",
            },
            format="json",
        )

        assert response.status_code == 201
        estadual.refresh_from_db()
        territorial.refresh_from_db()
        assert estadual.valor_alocado == Decimal("450.00")
        assert territorial.valor_alocado == Decimal("150.00")

    def test_exige_justificativa(self, auth_client_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {"origem_allocation": origem.pk, "destino_allocation": destino.pk, "valor": "100.00"},
            format="json",
        )

        assert response.status_code == 400
        assert "justificativa" in response.data

    def test_justificativa_vazia_rejeitada(self, auth_client_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "100.00", "justificativa": "   ",
            },
            format="json",
        )

        assert response.status_code == 400
        assert "justificativa" in response.data


class TestPermissoes:
    # auth_client_* compartilham a mesma instância de APIClient (fixture
    # api_client é escopo função, sem parametrização) — dois na mesma
    # assinatura faz o último force_authenticate() valer pros dois. Por isso
    # dois testes, não um com as duas chamadas.
    def test_articulador_403(self, auth_client_articulador_rn):
        origem, destino = dois_pools_da_mesma_rubrica()
        payload = {
            "origem_allocation": origem.pk, "destino_allocation": destino.pk,
            "valor": "100.00", "justificativa": "x",
        }

        response = auth_client_articulador_rn.post(REMANEJAR_URL, payload, format="json")

        assert response.status_code == 403

    def test_adt_403(self, auth_client_adt_rn):
        origem, destino = dois_pools_da_mesma_rubrica()
        payload = {
            "origem_allocation": origem.pk, "destino_allocation": destino.pk,
            "valor": "100.00", "justificativa": "x",
        }

        response = auth_client_adt_rn.post(REMANEJAR_URL, payload, format="json")

        assert response.status_code == 403

    def test_ugp_no_super_admin_executa(self, auth_client):
        # auth_client é perfil "ugp" puro, não "super-admin" — o critério
        # nomeia os dois papéis, não só o mais permissivo.
        origem, destino = dois_pools_da_mesma_rubrica()

        response = auth_client.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "100.00", "justificativa": "x",
            },
            format="json",
        )

        assert response.status_code == 201


class TestValidacaoDeCombinacao:
    def test_rubricas_diferentes_rejeitado(self, auth_client_super_admin):
        estado_a = StateFactory(sigla="RN", nome="Rio Grande do Norte")
        estado_b = StateFactory(sigla="CE", nome="Ceará")
        origem = BudgetPoolFactory(
            nivel=Nivel.ESTADUAL, estado=estado_a, territorio=None, valor_alocado=Decimal("1000"),
        )
        destino = BudgetPoolFactory(
            nivel=Nivel.ESTADUAL, estado=estado_b, territorio=None, valor_alocado=Decimal("500"),
        )  # rubrica diferente (default da factory: nova a cada chamada)

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "100.00", "justificativa": "x",
            },
            format="json",
        )

        assert response.status_code == 400

    def test_valor_zerado_e_recusado(self, auth_client_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "0.00", "justificativa": "x",
            },
            format="json",
        )

        assert response.status_code == 400
        assert not BudgetTransaction.objects.filter(pool__in=[origem, destino]).exists()

    def test_acima_do_saldo_da_origem(self, auth_client_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica(valor_origem=Decimal("100"))

        response = auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "150.00", "justificativa": "x",
            },
            format="json",
        )

        assert response.status_code == 400
        assert response.data["code"] == "INSUFFICIENT_BALANCE"
        assert response.data["trava"] == "origem"
        assert response.data["rubrica"] == origem.rubrica.slug
        assert response.data["disponivel"] == "100.00"
        assert response.data["solicitado"] == "150.00"
        assert response.data["valor_faltante"] == "50.00"
        assert response.data["acao_sugerida"] == "informar_outra_origem"
        assert response.data["detail"]
        assert "valor" in response.data
        origem.refresh_from_db()
        destino.refresh_from_db()
        assert origem.valor_alocado == Decimal("100")
        assert destino.valor_alocado == Decimal("500")


class TestAtomicidade:
    def test_atomicidade(self):
        origem, destino = dois_pools_da_mesma_rubrica()
        usuario = UserFactory()

        original_create = BudgetTransaction.objects.create
        chamadas = {"n": 0}

        def create_que_falha_na_segunda(*args, **kwargs):
            chamadas["n"] += 1
            if chamadas["n"] == 2:
                raise RuntimeError("falha forçada no crédito")
            return original_create(*args, **kwargs)

        with patch.object(BudgetTransaction.objects, "create", side_effect=create_que_falha_na_segunda):
            with pytest.raises(RuntimeError):
                budget_service.remanejar(
                    origem=origem, destino=destino, valor=Decimal("100"),
                    usuario=usuario, justificativa="teste de atomicidade",
                )

        origem.refresh_from_db()
        destino.refresh_from_db()
        assert origem.valor_alocado == Decimal("1000")
        assert destino.valor_alocado == Decimal("500")
        assert not BudgetTransaction.objects.filter(pool__in=[origem, destino]).exists()


class TestHistoricoDeTransacoes:
    def test_historico_respeita_escopo_territorial(self, auth_client_articulador_rn):
        origem, destino = dois_pools_da_mesma_rubrica()  # origem=RN, destino=CE

        resposta_no_escopo = auth_client_articulador_rn.get(transacoes_url(origem.pk))
        resposta_fora_do_escopo = auth_client_articulador_rn.get(transacoes_url(destino.pk))

        assert resposta_no_escopo.status_code == 200
        assert resposta_fora_do_escopo.status_code == 403

    def test_historico_de_transacoes(self, auth_client_super_admin):
        origem, destino = dois_pools_da_mesma_rubrica()

        auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "100.00", "justificativa": "primeiro remanejamento",
            },
            format="json",
        )
        auth_client_super_admin.post(
            REMANEJAR_URL,
            {
                "origem_allocation": origem.pk, "destino_allocation": destino.pk,
                "valor": "50.00", "justificativa": "segundo remanejamento",
            },
            format="json",
        )

        response = auth_client_super_admin.get(transacoes_url(origem.pk))

        assert response.status_code == 200
        valores = [Decimal(t["valor"]) for t in response.data]
        assert len(valores) == 2
        # ordem cronológica decrescente — a mais recente (segunda) primeiro.
        datas = [t["criado_em"] for t in response.data]
        assert datas == sorted(datas, reverse=True)


class TestConcorrenciaRemanejamento(TransactionTestCase):
    """Duas threads remanejando em direções opostas (A→B e B→A) travando as
    mesmas duas linhas em ordem potencialmente invertida — sem lock por pk
    crescente em `remanejar`, isso é candidato a deadlock do Postgres."""

    def setUp(self):
        self.usuario = UserFactory()
        rubrica = BudgetRubricaFactory()
        estado_a = StateFactory(sigla="RN", nome="Rio Grande do Norte")
        estado_b = StateFactory(sigla="CE", nome="Ceará")
        self.pool_a = BudgetPoolFactory(
            rubrica=rubrica, nivel=Nivel.ESTADUAL,
            estado=estado_a, territorio=None, valor_alocado=Decimal("1000"),
        )
        self.pool_b = BudgetPoolFactory(
            rubrica=rubrica, nivel=Nivel.ESTADUAL,
            estado=estado_b, territorio=None, valor_alocado=Decimal("1000"),
        )

    def test_direcoes_opostas_nao_geram_deadlock(self):
        erros = []

        def remanejar(origem, destino):
            connection.close()
            try:
                budget_service.remanejar(
                    origem=origem, destino=destino, valor=Decimal("50"),
                    usuario=self.usuario, justificativa="concorrência",
                )
            except Exception as exc:
                erros.append(exc)

        t1 = threading.Thread(target=remanejar, args=(self.pool_a, self.pool_b))
        t2 = threading.Thread(target=remanejar, args=(self.pool_b, self.pool_a))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert erros == []
        self.pool_a.refresh_from_db()
        self.pool_b.refresh_from_db()
        assert self.pool_a.valor_alocado == Decimal("1000")
        assert self.pool_b.valor_alocado == Decimal("1000")


UPLOAD_DO_DOCUMENTO_URL = "/api/v1/sgp/orcamento/remanejamentos/documento/upload-url/"


@pytest.fixture
def storage_local(settings, tmp_path):
    settings.STORAGE_BACKEND = "local"
    settings.MEDIA_ROOT = tmp_path


def _documento_enviado(conteudo=b"%PDF-1.4 aditivo"):
    from apps.core.storage import get_storage
    from apps.sgp.budget.documentos import nova_chave

    key = nova_chave()
    get_storage().save_from_bytes(key, conteudo)
    return key


def _remanejar(cliente, origem, destino, **extra):
    return cliente.post(
        REMANEJAR_URL,
        {
            "origem_allocation": origem.pk, "destino_allocation": destino.pk,
            "valor": "300.00", "justificativa": "Aditivo assinado com o MDA.", **extra,
        },
        format="json",
    )


class TestPedidoDeUploadDoDocumento:
    PDF = {"filename": "aditivo.pdf", "content_type": "application/pdf", "size": 1024}

    def test_devolve_url_e_key_no_prefixo_do_remanejamento(self, auth_client, storage_local):
        response = auth_client.post(UPLOAD_DO_DOCUMENTO_URL, self.PDF, format="json")

        assert response.status_code == 200, response.data
        assert response.data["key"].startswith("orcamento/remanejamentos/")
        assert response.data["key"].endswith(".pdf")
        assert response.data["url"]
        assert response.data["expires_in"] == 300

    @pytest.mark.parametrize("campo, valor", [
        ("content_type", "image/png"),
        ("size", 10 * 1024 * 1024 + 1),
    ])
    def test_recusa_o_que_nao_e_pdf_ou_passa_de_10_mb(self, auth_client, storage_local, campo, valor):
        response = auth_client.post(UPLOAD_DO_DOCUMENTO_URL, {**self.PDF, campo: valor}, format="json")

        assert response.status_code == 400
        assert campo in response.data

    @pytest.mark.parametrize("cliente", [
        "auth_client_articulador_rn", "auth_client_adt_rn", "auth_client_fgd",
    ])
    def test_so_quem_remaneja_pede_o_upload(self, request, cliente, storage_local):
        response = request.getfixturevalue(cliente).post(UPLOAD_DO_DOCUMENTO_URL, self.PDF, format="json")

        assert response.status_code == 403


class TestDocumentoDeRespaldo:
    def test_remanejamento_com_documento_grava_a_key_e_a_url(self, auth_client_super_admin, storage_local):
        origem, destino = dois_pools_da_mesma_rubrica()
        key = _documento_enviado()

        response = _remanejar(auth_client_super_admin, origem, destino, documento_key=key)

        assert response.status_code == 201, response.data
        registro = BudgetTransfer.objects.get()
        assert registro.documento_key == key
        assert registro.documento_url.endswith(key)

    def test_sem_documento_continua_aceito(self, auth_client_super_admin, storage_local):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = _remanejar(auth_client_super_admin, origem, destino)

        assert response.status_code == 201, response.data
        registro = BudgetTransfer.objects.get()
        assert (registro.documento_key, registro.documento_url) == ("", "")

    @pytest.mark.parametrize("key", [
        "demandas/1/documentos/00000000-0000-0000-0000-000000000000.pdf",
        "orcamento/remanejamentos/../ted.pdf",
        "orcamento/remanejamentos/00000000-0000-0000-0000-000000000000.pdf",
    ])
    def test_key_invalida_ou_sem_upload_nao_grava_nada(self, auth_client_super_admin, storage_local, key):
        origem, destino = dois_pools_da_mesma_rubrica()

        response = _remanejar(auth_client_super_admin, origem, destino, documento_key=key)

        assert response.status_code == 400
        assert "documento_key" in response.data
        assert not BudgetTransfer.objects.exists()
        assert not BudgetTransaction.objects.filter(tipo=Tipo.REMANEJAMENTO).exists()
        origem.refresh_from_db()
        assert origem.valor_alocado == Decimal("1000")

    def test_documento_acima_de_10_mb_e_recusado_e_sai_do_storage(self, auth_client_super_admin, storage_local):
        from apps.core.storage import StorageObjectNotFound, get_storage

        origem, destino = dois_pools_da_mesma_rubrica()
        key = _documento_enviado(b"0" * (10 * 1024 * 1024 + 1))

        response = _remanejar(auth_client_super_admin, origem, destino, documento_key=key)

        assert response.status_code == 400
        assert not BudgetTransfer.objects.exists()
        with pytest.raises(StorageObjectNotFound):
            get_storage().head_object(key)

    def test_storage_fora_do_ar_responde_503(self, auth_client_super_admin, storage_local):
        origem, destino = dois_pools_da_mesma_rubrica()
        key = _documento_enviado()

        with patch("apps.core.storage.r2.LocalStorage.head_object", side_effect=OSError("timeout")):
            response = _remanejar(auth_client_super_admin, origem, destino, documento_key=key)

        assert response.status_code == 503
        assert not BudgetTransfer.objects.exists()


def test_chave_com_quebra_de_linha_no_fim_e_recusada(storage_local):
    from rest_framework.exceptions import ValidationError

    from apps.sgp.budget.documentos import conferir_documento

    key = _documento_enviado()

    conferir_documento(key)
    with pytest.raises(ValidationError):
        conferir_documento(f"{key}\n")
