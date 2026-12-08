"""
Download seguro do anexo (nota fiscal) de uma entrada de estoque (Lote).

[SEGURANÇA] O /media/ NÃO é exposto publicamente: o arquivo só é entregue a usuários
autenticados e somente quando o lote pertence à empresa do usuário. O arquivo é aberto pelo
storage do Django (nunca por caminho montado à mão) e o tipo é decidido por uma lista fixa de
extensões, sempre com X-Content-Type-Options: nosniff.
"""
import os
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_safe

from .models import Lote
from .views import get_empresa_usuario

# Extensões exibidas no navegador (inline) e o respectivo Content-Type.
_TIPOS_INLINE = {
    '.pdf': 'application/pdf',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
}

_MSG_ARQUIVO_AUSENTE = (
    "O arquivo da nota fiscal não foi encontrado no servidor. "
    "Você pode enviá-lo novamente em \"Editar entrada\"."
)


def _nome_seguro(nome_armazenado):
    """Apenas o nome base, sem aspas, barras invertidas nem caracteres de controle."""
    nome = os.path.basename(str(nome_armazenado or '').replace('\\', '/'))
    nome = re.sub(r'[\x00-\x1f\x7f"\\]', '_', nome).strip()
    return nome or 'nota-fiscal'


@login_required
@require_safe
def ver_nota_fiscal(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    # [SEGURANÇA] Isolamento por empresa: lote de outra empresa responde 404.
    lote = get_object_or_404(Lote, pk=pk, produto__empresa=empresa)

    anexo = lote.nota_fiscal
    if not anexo or not anexo.name:
        messages.error(request, _MSG_ARQUIVO_AUSENTE)
        return redirect('lista_lotes')

    try:
        if not anexo.storage.exists(anexo.name):
            raise FileNotFoundError(anexo.name)
        arquivo = anexo.storage.open(anexo.name, 'rb')
    except (FileNotFoundError, OSError, ValueError):
        messages.error(request, _MSG_ARQUIVO_AUSENTE)
        return redirect('lista_lotes')

    nome = _nome_seguro(anexo.name)
    extensao = os.path.splitext(nome)[1].lower()
    if not extensao and nome.startswith('.'):
        # splitext('.pdf') devolve extensao vazia; deriva igual ao formulario (rsplit).
        extensao = '.' + nome.rsplit('.', 1)[-1].lower()
    tipo = _TIPOS_INLINE.get(extensao)

    if tipo:
        resposta = FileResponse(arquivo, content_type=tipo, as_attachment=False, filename=nome)
    else:
        # Extensão fora da lista: nunca renderiza no navegador, apenas baixa.
        resposta = FileResponse(arquivo, content_type='application/octet-stream',
                                as_attachment=True, filename=nome)

    resposta['X-Content-Type-Options'] = 'nosniff'
    resposta['Cache-Control'] = 'private, no-cache'
    return resposta
