# AGENTS.md

Guia para agentes de IA e desenvolvedores que trabalham neste repositório. Leia antes de alterar código.

## Visão geral

Sistema web de gestão de estoque, empréstimos, vendas (PDV), crediário, simulador de preços e assinaturas SaaS, multi-tenant (vários clientes na mesma base, isolados por `empresa`). É um monolito Django com interface server-side.

## Stack

- Python 3.12 (imagem Docker), Django 5.x (`requirements.txt`: `Django>=5.0,<6.0`).
- PostgreSQL 15 em Docker e produção. SQLite (`db.sqlite3`) como fallback local.
- Templates Django com Bootstrap 5, Crispy Forms (`bootstrap5`), Chart.js e TomSelect.
- WhiteNoise para estáticos, gunicorn em produção, django-axes para rate limit de login, SDK do Mercado Pago para cobranças.
- Implantação: Vercel (`vercel.json` aponta para `setup/wsgi.py`) e Docker (`docker-compose.yml` usa a imagem publicada `joaogfro/sistema-estoque`).

## Estrutura

- `setup/`: configurações do projeto. `settings.py` lê o `.env` manualmente, sem `python-dotenv`. Também tem `urls.py` raiz, `wsgi.py` e `asgi.py`.
- `estoque/`: app de negócio. É o único app do projeto.
  - `models.py`: modelos.
  - `views.py`: toda a lógica de views, com mais de 5.000 linhas. Use `grep -n "def nome"` para localizar.
  - `forms.py`, `urls.py`, `admin.py`.
  - `mercadopago_service.py`: checkout e webhook, com validação HMAC.
  - `middleware.py`: `AssinaturaMiddleware`, que controla trial, vigência e bloqueio.
  - `decorators.py`: `@requer_modulo`.
  - `context_processors.py`: expõe `modulos` por empresa.
  - `migrations/`: migrações 0001 a 0022.
  - `tests.py`: testes com Django `TestCase`.
  - `templates/estoque/`: templates. Login fica em `templates/registration/login.html`.
  - Orçamentos (pré-venda): modelos `Orcamento` e `ItemOrcamento` em `models.py`, views `*_orcamento` no fim de `views.py` (rotas `orcamentos/...` em `urls.py`) e templates `lista_orcamentos`, `form_orcamento`, `detalhe_orcamento` e `orcamento_pdf`.
- `backups/`: dumps JSON com dados reais. Não versionar.
- `media/notas_fiscais/`: uploads de notas fiscais. Não versionar.
- `staticfiles/`: saída do `collectstatic`. Gerada, não editar à mão.
- `MAPA_SISTEMA.md`: índice antigo de rotas, modelos e templates. Está desatualizado: diz 34 rotas, mas há 83 em `estoque/urls.py`. Confira com `grep` antes de confiar nos números de linha.

## Comandos

Desenvolvimento local, sem Docker:

```
python -m venv .venv
.venv\Scripts\activate        # Windows; no bash use: source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

Sem `DB_HOST`, `POSTGRES_URL` nem `DATABASE_URL`, o projeto usa `db.sqlite3`.

Desenvolvimento com Docker, com o código montado no container:

```
docker compose -f docker-compose-dev.yml up --build
```

O servidor sobe na porta 8000. O container roda `migrate` antes do `runserver`.

Testes:

```
python manage.py test estoque
```

Sem `POSTGRES_URL` nem `DATABASE_URL`, os testes usam SQLite em memória (ver a lógica em `setup/settings.py`). Se alguma dessas variáveis estiver definida, os testes rodam no banco configurado. Confirme antes de rodar.

Migrações:

```
python manage.py makemigrations estoque
python manage.py migrate
```

Build da imagem: `docker build -t joaogfro/sistema-estoque:<versão> .`. Antes de publicar, confirme a tag em `docker-compose.yml`. Não publique sem validação do responsável.

## Convenções de código

- Idioma: português (pt-BR) em mensagens, comentários, nomes de modelos, campos, rotas e templates. Mantenha o padrão existente. Termos técnicos do Django ficam em inglês.
- Views são funções, com `@login_required`. Operações de estoque usam `@transaction.atomic` e `select_for_update()`.
- Isolamento por empresa: toda query precisa filtrar pela empresa do usuário autenticado. Use `get_empresa_usuario(request.user)` e `get_object_or_404(Modelo, pk=pk, empresa=empresa)`, ou `produto__empresa=` quando o vínculo for indireto. Evite `Modelo.objects.get(pk=pk)` sem escopo.
- Permissões: `e_dono` (em `UserProfile`) para gestão da empresa. `is_superuser` para o painel superadmin. Funcionalidades opcionais usam `@requer_modulo('modulo_...')`.
- Exclusão: prefira inativação (`ativo=False`, ou status `ESGOTADO` no lote) a `delete()`. Trate `ProtectedError` quando houver FK protegida.
- Estoque: o saldo de um produto é a soma de `quantidade_atual` dos lotes com status `ATIVO`. Alterações de saldo devem seguir o mesmo padrão das views existentes de saída, empréstimo e devolução, com transação e `select_for_update()`.
- Saídas originadas de venda (código de grupo começando com `VD-`) não podem ser estornadas pela tela de saídas. O estorno é feito pelo cancelamento da venda.
- Orçamentos: status `ABERTO`, `CONVERTIDO`, `CANCELADO` e `EXPIRADO`. `EXPIRADO` é calculado por `esta_expirado` (ABERTO com `validade_ate` vencida), não é gravado. Orçamento não reserva estoque e não gera financeiro. Só `ABERTO` e não expirado pode ser editado (`pode_editar`). Editar, converter, renovar e cancelar exigem `_pode_gerir_orcamento` (dono da empresa, criador do orçamento ou superusuário). Orçamento vencido volta a ser editável pela rota `renovar_orcamento` (POST; data vazia = hoje + 7 dias; máximo de 365 dias à frente). Valores usam `Decimal`.
- Conversão em venda: só pelo PDV, abrindo `vendas/nova/?orcamento=<id>`. O formulário envia o campo oculto `orcamento_id` e `registrar_venda` marca o orçamento como `CONVERTIDO` e grava `venda` na mesma transação da venda, relendo-o com `select_for_update()`. Se a venda de origem for cancelada (`cancelar_venda`), o orçamento volta para `ABERTO` com `venda=None` na mesma transação do estorno e pode ser convertido de novo. Não duplique a lógica de estoque ou pagamento fora do PDV.
- PDF do orçamento: impressão do navegador (`window.print()` em `orcamento_pdf.html`, A4). Não há biblioteca de PDF no projeto.
- Busca em Entradas: `lista_lotes` aceita `?q=` (produto, SKU, EAN, lote, fornecedor, nota fiscal), pagina de 20 em 20 e preserva `q` nos links.
- Respostas JSON das APIs: use dicionários. Em sucesso, inclua `"status": "success"`.
- Formulários: filtre os querysets de `Categoria` e `Localizacao` pela empresa dentro de `__init__`.
- Comentários de segurança usam tags como `[SEGURANÇA M1]`. Mantenha essas tags ao editar código existente.
- Configuração: não coloque segredos novos no código. Leia de variáveis de ambiente.

## Regras de segurança (obrigatórias)

- Nunca imprima, copie nem versione valores do `.env`. Use apenas os nomes das chaves.
- Não versione `.env`, `db.sqlite3`, `backups/` nem `media/` com dados reais. O `.gitignore` cobre a maioria. Exceção: `backups/backup_jgtech_2026-06-03_17-47-51.json` está rastreado pelo git, apesar do `.gitignore`. Não adicione mais backups ao git.
- `setup/settings.py` tem valores sensíveis como fallback: `SECRET_KEY` e credenciais do Mercado Pago. Não copie esses valores para outros arquivos. Quando mexer nisso, substitua o fallback por variável de ambiente.
- O webhook do Mercado Pago valida a assinatura HMAC somente se `MERCADO_PAGO_WEBHOOK_SECRET` estiver definida. Não remova essa checagem.
- Rotas de superadmin exigem `is_superuser`. `migrate`, `dumpdata` e `loaddata` não podem ficar acessíveis a usuários comuns.

## Armadilhas conhecidas

- Quebras de linha mistas. CRLF: `views.py`, `urls.py`, `tests.py`, `base.html` e os templates de orçamento. LF: `models.py` e `form_venda.html`. Preserve a quebra de cada arquivo ao editar, senão o git mostra o arquivo inteiro como alterado.
- `Lote.status = 'VENCIDO'` existe nas opções do campo, mas nenhum código o atribui. Para lotes vencidos, filtre por `data_validade`.
- `setup/wsgi.py` executa `migrate` automaticamente ao ser importado. Em serverless, isso acontece na inicialização.
- `views.py` tem DDL manual em `_garantir_coluna_order_id`. Se alterar `PagamentoAssinatura`, revise esse helper.
- `README.md` diz que o projeto usa SQLite. Em produção e no Docker o banco é PostgreSQL.
- O `Dockerfile` usa `runserver` como comando padrão. A produção usa gunicorn, definido no `docker-compose.yml`.
- `MAPA_SISTEMA.md` contém links `file:///c:/...` e números de linha desatualizados.

## Fluxo de trabalho

1. Localize o código com `grep` antes de abrir arquivos grandes.
2. Para criar uma rota, siga esta ordem: `estoque/urls.py`, depois a view em `estoque/views.py`, depois o template e por fim o teste em `estoque/tests.py`.
3. Para alterar um modelo, rode `makemigrations` e revise o arquivo gerado. Não edite migrações já aplicadas.
4. Rode `python manage.py test estoque` antes de concluir uma tarefa.
5. Não faça commit nem push sem pedido explícito.
