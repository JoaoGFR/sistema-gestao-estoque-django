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
  - `migrations/`: migrações 0001 a 0025.
  - `tests.py`: testes com Django `TestCase`. `test_notas_fiscais.py` (nota fiscal) também é descoberto por `manage.py test estoque`.
  - `views_notas.py`: `ver_nota_fiscal`, download protegido do anexo da entrada (rota `estoque/nota-fiscal/<pk>/`).
  - `templatetags/orcamento_extras.py`: filtro `preco4` (preço unitário com 2 a 4 casas).
  - `templates/estoque/`: templates. Login fica em `templates/registration/login.html`.
  - Orçamentos (pré-venda): modelos `Orcamento` e `ItemOrcamento` em `models.py`, views `*_orcamento` no fim de `views.py` (rotas `orcamentos/...` em `urls.py`) e templates `lista_orcamentos`, `form_orcamento`, `detalhe_orcamento` e `orcamento_pdf`.
- `backups/`: dumps JSON com dados reais. Não versionar.
- `media/notas_fiscais/`: uploads de notas fiscais. Não versionar. O `docker-compose.yml` monta o volume `media_data:/app/media` para os anexos sobreviverem à recriação do container.
- `staticfiles/`: saída do `collectstatic`. Gerada, não editar à mão.
- `MAPA_SISTEMA.md`: índice antigo de rotas, modelos e templates. Está desatualizado: a tabela rápida de views não lista todas as rotas (há 91 `path(` em `estoque/urls.py`). Confira com `grep` antes de confiar nos números de linha.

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
- Desconto de negociação no crediário (migração 0025): `registrar_adiantamento_venda` e `baixar_parcela` aceitam `desconto_negociacao` + `motivo_desconto` (obrigatório). Só dono/superusuário (`_pode_dar_desconto_crediario`; o campo nem aparece para os demais). Vale também em pagamento parcial; recebido + desconto não pode exceder o saldo. O desconto vira `PagamentoVenda(tipo='DESCONTO', forma='DESCONTO')` (conta em `total_pago`, então zera o saldo da venda) e reduz `ContaReceber.valor_parcela` (assim `valor_parcela - valor_pago` continua certo nos painéis); `ContaReceber.desconto_concedido` guarda o quanto foi abatido. NÃO gera `PagamentoCrediario`: "Total recebido" só soma dinheiro de fato. Num adiantamento com várias parcelas o desconto abate primeiro as mais antigas. Venda com desconto não pode ser cancelada (mesma regra de adiantamentos).
- "Total do item" (PDV e orçamento): quando o preço unitário é dízima (dúzia 496 -> 41,3333...), `qtd x unitário de 4 casas` pode errar 1 centavo (240 x 41,3333 = 9.919,99). Por isso cada item aceita `total_item` opcional (2 casas): ele vira o subtotal do item e o unitário (4 casas) é derivado (`total / qtd`); em venda com vários lotes cada parte usa o preço exato e a última recebe o resto. A tela guarda `preco_exato` no JS e só manda `total_item` quando o vendedor informou o total (ou quando o orçamento já tinha subtotal diferente de qtd x preço); a conversão orçamento -> PDV carrega o `total_item`. Testes em `estoque/test_total_item.py`.
- Preço no orçamento: `ItemOrcamento.preco_unitario` tem 4 casas (`max_digits=14`, migração 0023) para aceitar preço quebrado (ex.: 41,3333 × 120 = 4.960,00). Subtotal do item, subtotal, desconto, acréscimo e total têm 2 casas. O arredondamento é `ROUND_HALF_UP`. O PDV (`registrar_venda`) usa a mesma regra em `Decimal`: preço unitário com 4 casas, subtotal do item e total com 2 casas `ROUND_HALF_UP`, e em baixa por vários lotes a última parte recebe o resto, para a soma bater com o subtotal do item. `ItemVenda.preco_unitario` e `SaidaEstoque.valor_venda` também têm 4 casas (migração 0024); os templates mostram o preço com o filtro `preco4`. O JS do PDV usa `calcSubtotal` (aritmética inteira) e `escHtml` ao montar o carrinho.
- Produtos no orçamento: o formulário lista TODOS os produtos ativos da empresa, no mesmo critério do PDV, com os marcados "para venda" primeiro. `disponivel_venda` não bloqueia orçamento nem conversão em venda.
- Nota fiscal (anexo da entrada): o `/media/` NÃO é público; só é servido por `static()` com `DEBUG=True` em `setup/urls.py`. Em templates, nunca use `lote.nota_fiscal.url`: use `{% url 'ver_nota_fiscal' lote.pk %}`, que exige login e entrega apenas lotes da empresa do usuário. O upload é validado em `LoteForm.clean_nota_fiscal` (PDF, JPG ou PNG, até 5 MB, com conferência da assinatura do conteúdo).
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

- Quebras de linha mistas. Na pasta de trabalho do usuário: CRLF em `views.py`, `urls.py`, `tests.py`, `base.html` e nos templates de orçamento; LF em `form_venda.html`. Preserve a quebra de cada arquivo ao editar (edite em modo binário), senão o git mostra o arquivo inteiro como alterado.
- Quebras de linha no git: o repositório mistura blobs em LF e em CRLF. No histórico, `views.py` e `urls.py` estão em CRLF, enquanto `tests.py`, `base.html` e `lista_lotes.html` estão em LF. O Git do Windows do usuário usa `core.autocrlf=true`. Ao commitar a partir de um shell Linux, confira `git diff --cached --stat` para não registrar arquivos inteiros como alterados e normalize cada arquivo para a quebra que ele tem no `HEAD` (`git show HEAD:<arquivo> | grep -c $'\r'`).
- `Produto.disponivel_venda` vem DESLIGADO por padrão no cadastro. Não use esse campo para esconder produtos de telas de venda ou de orçamento, ou a lista aparece vazia para quem não marcou nenhum produto.
- A nota fiscal anexada não persiste na Vercel: o disco é efêmero. No Docker ela persiste só com o volume `media_data`.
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
