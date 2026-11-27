"""Documento de respaldo do remanejamento: o PDF vai direto ao storage por URL
pré-assinada, e o remanejamento recebe só a key."""

import logging
import re
from typing import NamedTuple
from uuid import uuid4

from rest_framework.exceptions import APIException, ValidationError
from rest_framework.request import Request

from apps.core.storage import StorageObjectNotFound, get_storage

logger = logging.getLogger(__name__)

CONTENT_TYPE_DO_DOCUMENTO = "application/pdf"
TAMANHO_MAXIMO_DO_DOCUMENTO = 10 * 1024 * 1024
VALIDADE_DO_LINK = 300
PREFIXO_DA_CHAVE = "orcamento/remanejamentos/"
PADRAO_DA_CHAVE = re.compile(rf"{re.escape(PREFIXO_DA_CHAVE)}[0-9a-f-]{{36}}\.pdf")


class StorageIndisponivel(APIException):
    status_code = 503
    default_detail = "O armazenamento de documentos está fora do ar. Tente de novo em instantes."
    default_code = "storage_indisponivel"


def nova_chave() -> str:
    return f"{PREFIXO_DA_CHAVE}{uuid4()}.pdf"


class ErroNoDocumento(NamedTuple):
    campo: str
    mensagem: str


def erro_no_documento(content_type: str, tamanho: int) -> ErroNoDocumento | None:
    """O campo do pedido de upload que falhou e a mensagem."""
    if content_type != CONTENT_TYPE_DO_DOCUMENTO:
        return ErroNoDocumento("content_type", "O documento de respaldo precisa ser um PDF.")
    if tamanho > TAMANHO_MAXIMO_DO_DOCUMENTO:
        return ErroNoDocumento("size", "O documento excede o tamanho máximo de 10 MB.")
    return None


def conferir_documento(key: str) -> None:
    """Consulta o storage: é uma chamada de rede, então fica fora de qualquer trava.
    O arquivo recusado sai do storage, como nos outros envios de documento."""
    if not PADRAO_DA_CHAVE.fullmatch(key or ""):
        raise ValidationError({"documento_key": "Chave de upload inválida."})
    storage = get_storage()
    try:
        metadata = storage.head_object(key)
    except StorageObjectNotFound:
        raise ValidationError({"documento_key": "Upload do documento não confirmado. Envie o PDF de novo."})
    except Exception as exc:
        raise StorageIndisponivel() from exc
    erro = erro_no_documento(
        metadata.get("ContentType") or CONTENT_TYPE_DO_DOCUMENTO, metadata.get("ContentLength") or 0,
    )
    if erro:
        try:
            storage.delete_object(key)
        except Exception:
            logger.warning("Documento de remanejamento recusado ficou no storage: key=%s.", key, exc_info=True)
        raise ValidationError({"documento_key": erro.mensagem})


def url_publica(key: str) -> str:
    return get_storage().get_public_url(key) if key else ""


def url_absoluta(url: str, request: Request | None) -> str:
    """O storage local devolve caminhos relativos; o R2, URLs completas."""
    if url.startswith("/") and request is not None:
        return request.build_absolute_uri(url)
    return url


def link_de_upload(key: str, content_type: str, tamanho: int, request: Request) -> str:
    url = get_storage().generate_presigned_put(key, content_type, tamanho, VALIDADE_DO_LINK)
    return url_absoluta(url, request)


def link_de_leitura(key: str, request: Request | None = None, storage=None) -> str | None:
    """`storage` permite reaproveitar o cliente numa listagem: cada `get_storage()` abre
    uma conexão nova com o R2."""
    if not key:
        return None
    storage = storage or get_storage()
    return url_absoluta(storage.generate_presigned_get(key, VALIDADE_DO_LINK), request)
