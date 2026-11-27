"""Histórico de remanejamentos: filtros, documento de respaldo e exportação."""
import csv
import io
from decimal import Decimal
from unittest import mock

import pytest
from freezegun import freeze_time

from apps.core.storage import get_storage
from apps.core.tests.factories import RoleFactory, StateFactory, TerritoryFactory, UserFactory
from apps.sgp.budget.documentos import nova_chave
from apps.sgp.models import BudgetPool, BudgetTransfer
from apps.sgp.tests.factories import BudgetPoolFactory, BudgetRubricaFactory

pytestmark = pytest.mark.django_db

TRANSFERENCIAS = "/api/v1/sgd/remanejamentos/transferencias/"
EXPORTAR = f"{TRANSFERENCIAS}exportar/"
OPCOES_DE_USUARIOS = "/api/v1/sgd/opcoes/usuarios/"


@pytest.fixture
def storage_local(settings, tmp_path):
    settings.STORAGE_BACKEND = "local"
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def cenario(db):
    """Um pool estadual do RN que remaneja para dois territórios, em datas e com aprovadores diferentes."""
    rubrica = BudgetRubricaFactory(slug="diarias", nome="Diárias")
    outra_rubrica = BudgetRubricaFactory(slug="material", nome="Material de consumo")
    estado = StateFactory(sigla="RN", nome="Rio Grande do Norte")
    sertao = TerritoryFactory(nome="Sertão do Apodi", estados=["RN"])
    agreste = TerritoryFactory(nome="Agreste Potiguar", estados=["RN"])
    estadual = BudgetPoolFactory(
        rubrica=rubrica, nivel=BudgetPool.Nivel.ESTADUAL, estado=estado, territorio=None, valor_alocado=10_000,
    )
    pool_sertao = BudgetPoolFactory(rubrica=rubrica, territorio=sertao, valor_alocado=1_000)
    pool_agreste = BudgetPoolFactory(rubrica=rubrica, territorio=agreste, valor_alocado=1_000)
    estadual_material = BudgetPoolFactory(
        rubrica=outra_rubrica, nivel=BudgetPool.Nivel.ESTADUAL, estado=estado, territorio=None,
        valor_alocado=10_000,
    )
    pool_agreste_material = BudgetPoolFactory(rubrica=outra_rubrica, territorio=agreste, valor_alocado=0)
    papel_ugp = RoleFactory(slug="ugp", nome="UGP")
    aprovadora = UserFactory(email="aprovadora@test.com", nome="Ana Aprovadora", profiles=[(papel_ugp, None)])
    aprovador = UserFactory(email="aprovador@test.com", nome="Bruno Aprovador", profiles=[(papel_ugp, None)])

    def transferir(origem, destino, aprovado_por, quando, **extra):
        with freeze_time(quando):
            return BudgetTransfer.objects.create(
                tipo=BudgetTransfer.Tipo.ENTRE_NIVEIS, pool_origem=origem, pool_destino=destino,
                valor=Decimal("100.00"), motivo="Remanejamento de teste.",
                saldo_origem_antes=Decimal("10000.00"), saldo_origem_depois=Decimal("9900.00"),
                saldo_destino_antes=Decimal("1000.00"), saldo_destino_depois=Decimal("1100.00"),
                aprovado_por=aprovado_por, **extra,
            )

    return {
        "territorio_sertao": sertao,
        "territorio_agreste": agreste,
        "aprovadora": aprovadora,
        "aprovador": aprovador,
        "para_o_sertao": transferir(estadual, pool_sertao, aprovadora, "2026-10-01 10:00:00"),
        "para_o_agreste": transferir(estadual, pool_agreste, aprovador, "2026-10-15 23:30:00"),
        # 01:30 UTC de 1º/11 ainda é 31/10 em Brasília.
        "do_agreste": transferir(pool_agreste, pool_sertao, aprovadora, "2026-11-01 01:30:00"),
        "material": transferir(estadual_material, pool_agreste_material, aprovador, "2026-11-10 09:00:00"),
    }


def _ids(resposta):
    assert resposta.status_code == 200, resposta.data
    return {linha["id"] for linha in resposta.data["results"]}


class TestFiltros:
    def test_territorio_encontra_pela_origem_ou_pelo_destino(self, auth_client_ugp, cenario):
        ids = _ids(auth_client_ugp.get(TRANSFERENCIAS, {"territorio": cenario["territorio_agreste"].pk}))

        assert ids == {cenario["para_o_agreste"].pk, cenario["do_agreste"].pk, cenario["material"].pk}

    def test_periodo_inclui_os_dois_extremos_na_data_local(self, auth_client_ugp, cenario):
        ids = _ids(auth_client_ugp.get(
            TRANSFERENCIAS, {"periodo_inicio": "2026-10-15", "periodo_fim": "2026-10-31"},
        ))

        assert ids == {cenario["para_o_agreste"].pk, cenario["do_agreste"].pk}

    def test_so_inicio_ou_so_fim(self, auth_client_ugp, cenario):
        a_partir = _ids(auth_client_ugp.get(TRANSFERENCIAS, {"periodo_inicio": "2026-11-01"}))
        ate = _ids(auth_client_ugp.get(TRANSFERENCIAS, {"periodo_fim": "2026-10-01"}))

        assert a_partir == {cenario["material"].pk}
        assert ate == {cenario["para_o_sertao"].pk}

    def test_aprovado_por(self, auth_client_ugp, cenario):
        ids = _ids(auth_client_ugp.get(TRANSFERENCIAS, {"aprovado_por": cenario["aprovadora"].pk}))

        assert ids == {cenario["para_o_sertao"].pk, cenario["do_agreste"].pk}

    def test_filtros_combinados_com_a_rubrica(self, auth_client_ugp, cenario):
        ids = _ids(auth_client_ugp.get(TRANSFERENCIAS, {
            "territorio": cenario["territorio_agreste"].pk, "rubrica": "diarias", "aprovado_por": cenario["aprovador"].pk,
        }))

        assert ids == {cenario["para_o_agreste"].pk}

    @pytest.mark.parametrize("filtros, campo", [
        ({"territorio": "abc"}, "territorio"),
        ({"aprovado_por": "abc"}, "aprovado_por"),
        ({"periodo_inicio": "31/10/2026"}, "periodo_inicio"),
        ({"periodo_inicio": "2026-10-31", "periodo_fim": "2026-10-01"}, "periodo_fim"),
        ({"escopo": "inexistente"}, "escopo"),
        ({"demanda": "abc"}, "demanda"),
    ])
    def test_filtro_invalido_responde_400(self, auth_client_ugp, cenario, filtros, campo):
        resposta = auth_client_ugp.get(TRANSFERENCIAS, filtros)

        assert resposta.status_code == 400
        assert campo in resposta.data


    @pytest.mark.parametrize("url", [TRANSFERENCIAS, EXPORTAR])
    @pytest.mark.parametrize("parametro", ["territorio_id", "responsavel"])
    def test_parametro_desconhecido_responde_400_em_vez_de_trazer_tudo(
        self, auth_client_ugp, cenario, url, parametro,
    ):
        resposta = auth_client_ugp.get(url, {parametro: cenario["territorio_agreste"].pk})

        assert resposta.status_code == 400
        assert resposta.data == {
            "code": "BUSINESS_RULE", "detail": f"Parâmetro(s) não aceito(s): {parametro}.",
        }

    def test_paginacao_nao_conta_como_parametro_desconhecido(self, auth_client_ugp, cenario):
        resposta = auth_client_ugp.get(TRANSFERENCIAS, {"limit": 1, "offset": 1})

        assert resposta.status_code == 200
        assert len(resposta.data["results"]) == 1

    def test_exportacao_aceita_a_querystring_da_tela_paginada_e_traz_tudo(self, auth_client_ugp, cenario):
        resposta = auth_client_ugp.get(EXPORTAR, {"aprovado_por": cenario["aprovadora"].pk, "limit": 1, "offset": 1})

        assert resposta.status_code == 200
        linhas = list(csv.reader(io.StringIO(resposta.content.decode("utf-8-sig"))))
        assert len(linhas) == 3


class TestDocumentoNaListagem:
    def test_link_de_leitura_com_documento_e_nulo_sem(self, auth_client_ugp, cenario, storage_local):
        key = nova_chave()
        get_storage().save_from_bytes(key, b"%PDF-1.4")
        com_documento = BudgetTransfer.objects.create(
            tipo=BudgetTransfer.Tipo.ENTRE_TERRITORIOS,
            pool_origem=cenario["para_o_sertao"].pool_origem, pool_destino=cenario["para_o_sertao"].pool_destino,
            valor=Decimal("50.00"), motivo="Com aditivo.", documento_key=key,
            documento_url=get_storage().get_public_url(key),
            saldo_origem_antes=Decimal("0"), saldo_origem_depois=Decimal("0"),
            saldo_destino_antes=Decimal("0"), saldo_destino_depois=Decimal("0"),
        )

        resposta = auth_client_ugp.get(TRANSFERENCIAS, {"limit": 100})

        assert resposta.status_code == 200
        por_id = {linha["id"]: linha for linha in resposta.data["results"]}
        link = por_id[com_documento.pk]["documento_url"]
        assert link.startswith("http")
        assert "signature=" in link
        assert por_id[cenario["para_o_sertao"].pk]["documento_url"] is None


    def test_storage_criado_uma_vez_por_listagem(self, auth_client_ugp, cenario, storage_local):
        origem, destino = cenario["para_o_sertao"].pool_origem, cenario["para_o_sertao"].pool_destino
        for _ in range(3):
            key = nova_chave()
            get_storage().save_from_bytes(key, b"%PDF-1.4")
            BudgetTransfer.objects.create(
                tipo=BudgetTransfer.Tipo.ENTRE_TERRITORIOS, pool_origem=origem, pool_destino=destino,
                valor=Decimal("50.00"), motivo="Com aditivo.", documento_key=key,
                documento_url=get_storage().get_public_url(key),
                saldo_origem_antes=Decimal("0"), saldo_origem_depois=Decimal("0"),
                saldo_destino_antes=Decimal("0"), saldo_destino_depois=Decimal("0"),
            )

        with mock.patch(
            "apps.sgd.serializers.remanejamento.get_storage", wraps=get_storage,
        ) as criar_storage:
            resposta = auth_client_ugp.get(TRANSFERENCIAS, {"limit": 100})

        assert resposta.status_code == 200
        assert sum(1 for linha in resposta.data["results"] if linha["documento_url"]) == 3
        assert criar_storage.call_count == 1


class TestExportacao:
    def _linhas(self, resposta):
        assert resposta.status_code == 200
        texto = resposta.content.decode("utf-8-sig")
        return list(csv.reader(io.StringIO(texto)))

    def test_csv_com_as_colunas_da_tela_e_os_filtros_da_listagem(self, auth_client_ugp, cenario):
        linhas = self._linhas(auth_client_ugp.get(EXPORTAR, {"aprovado_por": cenario["aprovadora"].pk}))

        assert linhas[0] == [
            "Data", "Rubrica", "Tipo", "Escopo", "Origem", "Destino", "Valor (R$)",
            "Saldo da origem antes (R$)", "Saldo da origem depois (R$)",
            "Saldo do destino antes (R$)", "Saldo do destino depois (R$)",
            "Aprovado por", "Motivo", "Documento de respaldo",
        ]
        assert len(linhas) == 3
        mais_recente = linhas[1]
        assert mais_recente[1] == "Diárias"
        assert mais_recente[3] == "Direto da coordenação"
        assert mais_recente[4] == "Territorial — Agreste Potiguar"
        assert mais_recente[5] == "Territorial — Sertão do Apodi"
        assert mais_recente[6] == "100.00"
        assert mais_recente[11] == "Ana Aprovadora"
        assert mais_recente[13] == ""
        assert linhas[2][4] == "Estadual — RN"

    def test_coluna_do_documento_traz_a_url_gravada(self, auth_client_ugp, cenario, storage_local):
        key = nova_chave()
        com_documento = BudgetTransfer.objects.create(
            tipo=BudgetTransfer.Tipo.ENTRE_TERRITORIOS,
            pool_origem=cenario["para_o_sertao"].pool_origem, pool_destino=cenario["para_o_sertao"].pool_destino,
            valor=Decimal("50.00"), motivo="Com aditivo.", documento_key=key,
            documento_url=f"https://arquivos.exemplo.invalido/{key}",
            saldo_origem_antes=Decimal("0"), saldo_origem_depois=Decimal("0"),
            saldo_destino_antes=Decimal("0"), saldo_destino_depois=Decimal("0"),
        )

        linhas = self._linhas(auth_client_ugp.get(EXPORTAR))

        por_motivo = {linha[12]: linha for linha in linhas[1:]}
        assert por_motivo["Com aditivo."][13] == com_documento.documento_url

    def test_motivo_que_comeca_como_formula_sai_como_texto(self, auth_client_ugp, cenario):
        BudgetTransfer.objects.create(
            tipo=BudgetTransfer.Tipo.ENTRE_TERRITORIOS,
            pool_origem=cenario["para_o_sertao"].pool_origem, pool_destino=cenario["para_o_sertao"].pool_destino,
            valor=Decimal("50.00"), motivo='=HYPERLINK("http://exemplo.invalido";"ver")',
            saldo_origem_antes=Decimal("0"), saldo_origem_depois=Decimal("0"),
            saldo_destino_antes=Decimal("0"), saldo_destino_depois=Decimal("0"),
        )

        linhas = self._linhas(auth_client_ugp.get(EXPORTAR))

        motivos = [linha[12] for linha in linhas[1:]]
        assert "'=HYPERLINK(\"http://exemplo.invalido\";\"ver\")" in motivos
        assert not any(motivo.startswith("=") for motivo in motivos)

    def test_csv_e_o_formato_padrao(self, auth_client_ugp, cenario):
        resposta = auth_client_ugp.get(EXPORTAR)

        assert resposta.status_code == 200
        assert resposta["Content-Type"].startswith("text/csv")
        assert ".csv" in resposta["Content-Disposition"]

    def test_xlsx(self, auth_client_ugp, cenario):
        resposta = auth_client_ugp.get(EXPORTAR, {"formato": "xlsx"})

        assert resposta.status_code == 200
        assert ".xlsx" in resposta["Content-Disposition"]

    def test_filtro_invalido_responde_400(self, auth_client_ugp, cenario):
        assert auth_client_ugp.get(EXPORTAR, {"formato": "pdf"}).status_code == 400
        assert auth_client_ugp.get(EXPORTAR, {"territorio": "abc"}).status_code == 400


class TestPermissoes:
    @pytest.mark.parametrize("cliente", ["auth_client_ugp", "auth_client_fgd", "auth_client_super_admin"])
    @pytest.mark.parametrize("url", [TRANSFERENCIAS, EXPORTAR])
    def test_coordenacao_e_fgd_leem(self, request, cenario, cliente, url):
        assert request.getfixturevalue(cliente).get(url).status_code == 200

    @pytest.mark.parametrize("cliente", ["auth_client_articulador_rn", "auth_client_solicitante"])
    @pytest.mark.parametrize("url", [TRANSFERENCIAS, EXPORTAR])
    def test_articulador_e_adt_recebem_403(self, request, cenario, cliente, url):
        assert request.getfixturevalue(cliente).get(url).status_code == 403


class TestOpcoesDeAprovador:
    def test_lista_so_quem_aprovou_inclusive_inativo(self, auth_client_ugp, usuario_ugp, cenario):
        cenario["aprovador"].ativo = False
        cenario["aprovador"].save(update_fields=["ativo"])

        resposta = auth_client_ugp.get(OPCOES_DE_USUARIOS, {"papel": "aprovador_remanejamento"})

        assert resposta.status_code == 200
        assert resposta.data == [
            {"id": cenario["aprovadora"].pk, "nome": "Ana Aprovadora"},
            {"id": cenario["aprovador"].pk, "nome": "Bruno Aprovador"},
        ]

    @pytest.mark.parametrize("cliente", ["auth_client_fgd", "auth_client_super_admin"])
    def test_fgd_e_super_admin_leem(self, request, cenario, cliente):
        resposta = request.getfixturevalue(cliente).get(OPCOES_DE_USUARIOS, {"papel": "aprovador_remanejamento"})

        assert resposta.status_code == 200
        assert len(resposta.data) == 2

    def test_articulador_recebe_403(self, auth_client_articulador_rn, cenario):
        resposta = auth_client_articulador_rn.get(OPCOES_DE_USUARIOS, {"papel": "aprovador_remanejamento"})

        assert resposta.status_code == 403
