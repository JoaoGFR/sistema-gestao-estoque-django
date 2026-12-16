import csv
import logging
import re
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login, logout
from django.contrib.auth.models import User 
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Sum, F, Q, Case, When, IntegerField
from django.db.models.functions import Coalesce
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.db import transaction
from django.http import JsonResponse, HttpResponse
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache

logger = logging.getLogger(__name__)
from .models import (
    Produto, Emprestimo, HistoricoEmprestimo, SaidaEstoque, Empresa, UserProfile, Lote, Categoria,
    Localizacao, AliquotaImposto, SimulacaoPreco, Cliente, Venda, ItemVenda,
    ContaReceber, PagamentoCrediario, PagamentoAssinatura, HistoricoPreco,
    ConfiguracaoEmpresa, Cheque, PagamentoVenda
)
from .mercadopago_service import (
    criar_preferencia_assinatura, consultar_pagamento_mp,
    consultar_order_mp, verificar_assinatura_webhook,
    processar_aprovacao_assinatura, is_mercadopago_configured,
    sincronizar_pagamentos_pendentes, extrair_detalhes_transacao_mp,
    VALOR_ASSINATURA_PADRAO
)
from django.core.paginator import Paginator
from django.db.models.functions import Coalesce
from django.db import transaction
import json
from django.core.serializers.json import DjangoJSONEncoder
from datetime import timedelta, datetime
from itertools import chain
from operator import attrgetter
from django.db.models import ProtectedError
from .forms import (
    ProdutoForm, EmprestimoForm, SaidaEstoqueForm, CadastroSaaSForm,
    FuncionarioForm, LoteForm, AliquotaImpostoForm, EditarFuncionarioForm,
    ClienteForm, ReceberPagamentoForm, ConfiguracaoModulosForm
)
from .decorators import requer_modulo
import os
from django.conf import settings
from django.core.management import call_command
from django.http import FileResponse, Http404, HttpResponse
import io
from django.contrib import messages
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required


def get_empresa_usuario(user):
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    try:
        return user.userprofile.empresa
    except (ObjectDoesNotExist, AttributeError):
        return None


def landing_page(request):
    empresa = None
    if request.user.is_authenticated:
        empresa = get_empresa_usuario(request.user)
    return render(request, 'estoque/landing.html', {'empresa': empresa})

@transaction.atomic
def cadastro_saas(request):
    if request.user.is_authenticated:
        messages.info(request, "Você já está conectado ao sistema.")
        return redirect('dashboard')

    if request.method == 'POST':
        # [SEGURANÇA] Rate limiting por IP: máximo de 5 cadastros por hora para evitar flooding/DoS
        ip_cliente = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR')
        chave_cache = f"rate_limit_cadastro_{ip_cliente}"
        tentativas = cache.get(chave_cache, 0)
        if tentativas >= 5:
            messages.error(request, "Muitas tentativas de cadastro a partir deste endereço IP. Aguarde uma hora antes de tentar novamente.")
            return render(request, 'estoque/cadastro_saas.html', {'form': CadastroSaaSForm()})

        form = CadastroSaaSForm(request.POST)
        opcao_pagamento = request.POST.get('opcao_pagamento', 'trial')
        if form.is_valid():
            cache.set(chave_cache, tentativas + 1, timeout=3600)
            agora = timezone.now()
            nova_empresa = Empresa.objects.create(
                nome=form.cleaned_data['nome_empresa'],
                cnpj=None,   
                ativo=True,
                status_assinatura='TRIAL',
                trial_fim=agora + timedelta(days=3),
                data_criacao=agora
            )
            email_limpo = form.cleaned_data['email']
            novo_usuario = User.objects.create_user(
                username=email_limpo,
                email=email_limpo,
                password=form.cleaned_data['senha'],
                first_name=form.cleaned_data['nome_completo']
            )
            UserProfile.objects.create(
                user=novo_usuario,
                empresa=nova_empresa,
                e_dono=True
            )
            login(request, novo_usuario, backend='django.contrib.auth.backends.ModelBackend')

            if opcao_pagamento == 'pagar_agora':
                messages.success(request, f"Bem-vindo, {novo_usuario.first_name}! Conclua o pagamento via Pix ou Cartão para ativar sua assinatura.")
                return redirect('iniciar_checkout_mercadopago')

            messages.success(request, f"Bem-vindo, {novo_usuario.first_name}! Sua conta foi criada com 3 dias de acesso grátis completo ao sistema.")
            return redirect('dashboard')
    else:
        form = CadastroSaaSForm()
    return render(request, 'estoque/cadastro_saas.html', {'form': form})

# --- DASHBOARD 
@login_required
def dashboard(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return render(request, 'estoque/dashboard.html', {
            'total_produtos': 0, 
            'total_categorias': 0, 
            'estoque_baixo': 0, 
            'emprestimos_pendentes': 0, 
            'ultimas_saidas': [],
            'valor_total_estoque': Decimal('0.00'), 
            'total_itens_estoque': 0,
            'lotes_vencendo': [],
            'qtd_lotes_vencendo': 0,
            'faturamento_mes': Decimal('0.00'),
            'vendas_hoje_total': Decimal('0.00'),
            'qtd_vendas_hoje': 0,
            'qtd_vendas_mes': 0,
            'ticket_medio': Decimal('0.00'),
            'total_crediario_aberto': Decimal('0.00'),
            'total_crediario_vencido': Decimal('0.00'),
            'qtd_contas_vencidas': 0,
            'total_recebido_mes': Decimal('0.00'),
            'ultimas_vendas': [],
            'produtos_criticos': [],
            'dias_labels_json': '[]',
            'dias_valores_json': '[]',
            'formas_labels_json': '[]',
            'formas_valores_json': '[]',
            'cat_labels_json': '[]',
            'cat_valores_json': '[]',
        })
    
    hoje = timezone.now().date()
    mes_atual = hoje.month
    ano_atual = hoje.year
    daqui_180_dias = hoje + timedelta(days=180)

    # 1. FINANCEIRO DE VENDAS (PDV)
    vendas_mes_qs = Venda.objects.filter(empresa=empresa, data_venda__year=ano_atual, data_venda__month=mes_atual, status='CONCLUIDA')
    faturamento_mes = vendas_mes_qs.aggregate(total=Sum('valor_total'))['total'] or Decimal('0.00')
    qtd_vendas_mes = vendas_mes_qs.count()
    ticket_medio = (faturamento_mes / qtd_vendas_mes) if qtd_vendas_mes > 0 else Decimal('0.00')

    vendas_hoje_qs = Venda.objects.filter(empresa=empresa, data_venda__date=hoje, status='CONCLUIDA')
    vendas_hoje_total = vendas_hoje_qs.aggregate(total=Sum('valor_total'))['total'] or Decimal('0.00')
    qtd_vendas_hoje = vendas_hoje_qs.count()

    # 2. ESTOQUE & PATRIMÔNIO
    total_produtos = Produto.objects.filter(empresa=empresa).count()
    total_categorias = Categoria.objects.filter(empresa=empresa).count()
    
    lotes_ativos = Lote.objects.filter(produto__empresa=empresa, status='ATIVO')
    valor_total_estoque = lotes_ativos.aggregate(
        total=Sum(F('quantidade_atual') * F('preco_compra'))
    )['total'] or Decimal('0.00')
    total_itens_estoque = lotes_ativos.aggregate(total=Sum('quantidade_atual'))['total'] or 0

    # 3. ALERTAS DE ESTOQUE BAIXO
    produtos_anotados = Produto.objects.filter(empresa=empresa).annotate(
        qtd_real=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    )
    produtos_criticos_qs = produtos_anotados.filter(qtd_real__lt=F('estoque_minimo'))
    estoque_baixo = produtos_criticos_qs.count()
    produtos_criticos = produtos_criticos_qs.select_related('categoria')[:5]

    # 4. CREDIÁRIO & CONTAS A RECEBER
    contas_abertas = ContaReceber.objects.filter(empresa=empresa, status__in=['PENDENTE', 'ATRASADO'])
    total_crediario_aberto = contas_abertas.aggregate(
        total=Sum(F('valor_parcela') - F('valor_pago'))
    )['total'] or Decimal('0.00')

    contas_vencidas = ContaReceber.objects.filter(
        empresa=empresa, 
        status='ATRASADO'
    ).select_related('cliente', 'venda').order_by('data_vencimento')
    total_crediario_vencido = contas_vencidas.aggregate(
        total=Sum(F('valor_parcela') - F('valor_pago'))
    )['total'] or Decimal('0.00')
    qtd_contas_vencidas = contas_vencidas.count()

    total_recebido_mes = PagamentoCrediario.objects.filter(
        empresa=empresa,
        data_recebimento__date__gte=hoje.replace(day=1)
    ).aggregate(total=Sum('valor_recebido'))['total'] or Decimal('0.00')

    # 5. EMPRÉSTIMOS PENDENTES
    emprestimos_pendentes = Emprestimo.objects.filter(
        produto__empresa=empresa, 
        devolvido=False
    ).count()

    # 6. VENCIMENTOS PRÓXIMOS (PRÓXIMOS 180 DIAS)
    lotes_vencendo = lotes_ativos.filter(
        quantidade_atual__gt=0,
        data_validade__range=[hoje, daqui_180_dias]
    ).select_related('produto').order_by('data_validade')[:5]
    qtd_lotes_vencendo = lotes_ativos.filter(
        quantidade_atual__gt=0,
        data_validade__range=[hoje, daqui_180_dias]
    ).count()

    # 7. ÚLTIMAS VENDAS E SAÍDAS
    ultimas_vendas = Venda.objects.filter(empresa=empresa).select_related('cliente', 'usuario').order_by('-data_venda')[:6]
    ultimas_saidas = SaidaEstoque.objects.filter(
        produto__empresa=empresa
    ).select_related('produto').order_by('-data')[:6]

    # 8. DADOS PARA GRÁFICOS (Chart.js)
    # Gráfico 1: Vendas dos Últimos 7 Dias
    dias_labels = []
    dias_valores = []
    for i in range(6, -1, -1):
        dia = hoje - timedelta(days=i)
        dias_labels.append(dia.strftime('%d/%m'))
        soma_dia = Venda.objects.filter(
            empresa=empresa, 
            data_venda__date=dia, 
            status='CONCLUIDA'
        ).aggregate(total=Sum('valor_total'))['total'] or Decimal('0.00')
        dias_valores.append(float(soma_dia))

    # Gráfico 2: Formas de Pagamento no Mês
    mapa_formas = {
        'DINHEIRO': 'Dinheiro',
        'PIX': 'PIX',
        'DEBITO': 'Débito',
        'CREDITO': 'Crédito',
        'CHEQUE': 'Cheque',
        'CREDIARIO': 'Crediário',
        'MULTIPLO': 'Combinado',
    }
    formas_qs = Venda.objects.filter(
        empresa=empresa,
        data_venda__year=ano_atual,
        data_venda__month=mes_atual,
        status='CONCLUIDA'
    ).values('forma_pagamento').annotate(total=Sum('valor_total')).order_by('-total')

    formas_labels = []
    formas_valores = []
    for item in formas_qs:
        formas_labels.append(mapa_formas.get(item['forma_pagamento'], item['forma_pagamento']))
        formas_valores.append(float(item['total'] or 0))

    # Gráfico 3: Saldo por Categoria
    categorias_qs = (
        Produto.objects.filter(empresa=empresa, categoria__isnull=False, lotes__status='ATIVO')
        .values('categoria__nome')
        .annotate(qtd_total=Sum('lotes__quantidade_atual'))
        .filter(qtd_total__gt=0)
        .order_by('-qtd_total')[:5]
    )

    cat_labels = [c['categoria__nome'] for c in categorias_qs]
    cat_valores = [c['qtd_total'] for c in categorias_qs]

    contexto = {
        'total_produtos': total_produtos,
        'total_categorias': total_categorias,
        'valor_total_estoque': valor_total_estoque,
        'total_itens_estoque': total_itens_estoque,
        'estoque_baixo': estoque_baixo,
        'produtos_criticos': produtos_criticos,
        'emprestimos_pendentes': emprestimos_pendentes,
        'faturamento_mes': faturamento_mes,
        'vendas_hoje_total': vendas_hoje_total,
        'qtd_vendas_hoje': qtd_vendas_hoje,
        'qtd_vendas_mes': qtd_vendas_mes,
        'ticket_medio': ticket_medio,
        'total_crediario_aberto': total_crediario_aberto,
        'total_crediario_vencido': total_crediario_vencido,
        'qtd_contas_vencidas': qtd_contas_vencidas,
        'total_recebido_mes': total_recebido_mes,
        'lotes_vencendo': lotes_vencendo,
        'qtd_lotes_vencendo': qtd_lotes_vencendo,
        'ultimas_vendas': ultimas_vendas,
        'ultimas_saidas': ultimas_saidas,
        'dias_labels_json': json.dumps(dias_labels),
        'dias_valores_json': json.dumps(dias_valores),
        'formas_labels_json': json.dumps(formas_labels),
        'formas_valores_json': json.dumps(formas_valores),
        'cat_labels_json': json.dumps(cat_labels),
        'cat_valores_json': json.dumps(cat_valores),
    }
    return render(request, 'estoque/dashboard.html', contexto)

# --- PRODUTOS ---
@login_required
def lista_produtos(request):
    empresa = get_empresa_usuario(request.user)
    
    # Parâmetros da URL 
    query = request.GET.get('q', '').strip()
    filtro_critico = request.GET.get('filtro', '')
    categoria_id = request.GET.get('categoria', '')
    filtro_status = request.GET.get('status', 'ativos')
    filtro_tipo = request.GET.get('tipo', '')  # 'venda', 'insumo'

    produtos = Produto.objects.filter(empresa=empresa)

    total_ativos = Produto.objects.filter(empresa=empresa, ativo=True).count()
    total_inativos = Produto.objects.filter(empresa=empresa, ativo=False).count()
    total_produtos = total_ativos + total_inativos
    total_venda = Produto.objects.filter(empresa=empresa, ativo=True, disponivel_venda=True).count()
    total_insumo = Produto.objects.filter(empresa=empresa, ativo=True, disponivel_venda=False).count()

    total_critico = Produto.objects.filter(empresa=empresa, ativo=True).annotate(
        qtd_real=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    ).filter(qtd_real__lte=F('estoque_minimo')).count()

    if filtro_status == 'inativos':
        produtos = produtos.filter(ativo=False)
    elif filtro_status == 'todos':
        pass
    else:  # padrão 'ativos'
        produtos = produtos.filter(ativo=True)

    if filtro_tipo == 'venda':
        produtos = produtos.filter(disponivel_venda=True)
    elif filtro_tipo == 'insumo':
        produtos = produtos.filter(disponivel_venda=False)

    produtos = produtos.annotate(
        qtd_real=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    )

    # 3. Aplica Filtros
    if query:
        produtos = produtos.filter(
            Q(nome__icontains=query) |
            Q(sku__icontains=query) |
            Q(ean__icontains=query)
        )
    
    if categoria_id:
        produtos = produtos.filter(categoria_id=categoria_id)

    if filtro_critico == 'critico':
        produtos = produtos.filter(qtd_real__lte=F('estoque_minimo'))

    # 4. Ordenação
    produtos = produtos.order_by('nome')

    # 5. Paginação (20 itens por página)
    paginator = Paginator(produtos, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    categorias = Categoria.objects.filter(empresa=empresa).order_by('nome')

    return render(request, 'estoque/lista_produtos.html', {
        'page_obj': page_obj,
        'query': query,
        'filtro_critico': filtro_critico,
        'filtro_status': filtro_status,
        'filtro_tipo': filtro_tipo,
        'total_ativos': total_ativos,
        'total_inativos': total_inativos,
        'total_produtos': total_produtos,
        'total_venda': total_venda,
        'total_insumo': total_insumo,
        'total_critico': total_critico,
        'categorias': categorias,
        'categoria_selecionada': int(categoria_id) if categoria_id else None
    })

@login_required
def criar_produto(request):
    empresa = get_empresa_usuario(request.user)
    
    if request.method == 'POST':
        form = ProdutoForm(request.user, request.POST)
        if form.is_valid():
            produto = form.save(commit=False)
            produto.empresa = empresa
            produto.save()
            
            # Registra histórico inicial de preço se houver preço de venda definido
            if produto.preco_venda and produto.preco_venda > 0:
                HistoricoPreco.objects.create(
                    empresa=empresa,
                    produto=produto,
                    preco_anterior=Decimal('0.00'),
                    preco_novo=produto.preco_venda,
                    usuario=request.user,
                    motivo="Definição de preço no cadastro do produto"
                )
                
            messages.success(request, 'Produto cadastrado com sucesso! Agora adicione um Lote para incluir estoque.')
            return redirect('lista_produtos')
    else:
        form = ProdutoForm(request.user)
        
    return render(request, 'estoque/criar_produto.html', {'form': form, 'produto': None})

@login_required
def editar_produto(request, pk):
    empresa = get_empresa_usuario(request.user)
    produto = get_object_or_404(Produto, pk=pk, empresa=empresa)
    preco_anterior = produto.preco_venda
    disponivel_anterior = produto.disponivel_venda
    
    if request.method == 'POST':
        form = ProdutoForm(request.user, request.POST, instance=produto)
        if form.is_valid():
            produto_atualizado = form.save()
            
            # Verifica se o preço mudou ou se o produto passou a ser para venda com preço
            if produto_atualizado.preco_venda != preco_anterior:
                motivo = "Ajuste de preço no cadastro"
                if not disponivel_anterior and produto_atualizado.disponivel_venda:
                    motivo = "Ativação de produto para venda no PDV"
                elif disponivel_anterior and not produto_atualizado.disponivel_venda:
                    motivo = "Desativação de produto para venda"
                    
                HistoricoPreco.objects.create(
                    empresa=empresa,
                    produto=produto_atualizado,
                    preco_anterior=preco_anterior or Decimal('0.00'),
                    preco_novo=produto_atualizado.preco_venda,
                    usuario=request.user,
                    motivo=motivo
                )
                
            messages.success(request, 'Produto atualizado com sucesso!')
            return redirect('lista_produtos')
    else:
        form = ProdutoForm(request.user, instance=produto)
        
    return render(request, 'estoque/criar_produto.html', {'form': form, 'produto': produto})

@login_required
def excluir_produto(request, pk):
    empresa = get_empresa_usuario(request.user)
    produto = get_object_or_404(Produto, pk=pk, empresa=empresa)
    
    # Métricas para orientar o usuário na decisão
    qtd_vendas = ItemVenda.objects.filter(produto=produto).count()
    saldo_estoque = produto.saldo_total
    emprestimos_pendentes = Emprestimo.objects.filter(produto=produto, devolvido=False).count()
    
    if request.method == 'POST':
        acao = request.POST.get('acao', 'excluir')
        
        # Opção 1: Inativar (Preserva histórico perfeitamente e oculta do PDV/Entradas)
        if acao == 'inativar':
            produto.ativo = False
            produto.save(update_fields=['ativo'])
            messages.success(request, f"O produto '{produto.nome}' foi inativado com sucesso. Ele não aparecerá mais no PDV nem nas opções de entrada.")
            return redirect('lista_produtos')
            
        # Opção 2: Excluir definitivamente
        try:
            nome_produto = produto.nome
            with transaction.atomic():
                # Garante que todo histórico de vendas preserve o nome do produto mesmo após a exclusão física
                ItemVenda.objects.filter(produto=produto).update(nome_produto=nome_produto)
                produto.delete()
            messages.success(request, f"Produto '{nome_produto}' excluído com sucesso.")
            return redirect('lista_produtos')
        except ProtectedError:
            messages.error(request, f"Não foi possível excluir o produto '{produto.nome}' diretamente devido a vínculos com outros registros protegidos. Recomendamos inativá-lo.")
            return redirect('lista_produtos')
        except Exception as e:
            messages.error(request, f"Erro ao tentar excluir o produto: {str(e)}")
            return redirect('lista_produtos')
            
    return render(request, 'estoque/confirmar_exclusao.html', {
        'produto': produto,
        'item': produto,
        'qtd_vendas': qtd_vendas,
        'saldo_estoque': saldo_estoque,
        'emprestimos_pendentes': emprestimos_pendentes,
    })

@login_required
def alternar_status_produto(request, pk):
    empresa = get_empresa_usuario(request.user)
    produto = get_object_or_404(Produto, pk=pk, empresa=empresa)
    if request.method == 'POST':
        produto.ativo = not produto.ativo
        produto.save(update_fields=['ativo'])
        status_txt = "ativado" if produto.ativo else "inativado"
        messages.success(request, f"Produto '{produto.nome}' foi {status_txt} com sucesso.")
    return redirect('lista_produtos')

# --- LOTES (ENTRADAS) ---
@login_required
def lista_lotes(request):
    empresa = get_empresa_usuario(request.user)
    query = request.GET.get('q', '').strip()

    lotes = Lote.objects.filter(produto__empresa=empresa).select_related('produto')

    if query:
        lotes = lotes.filter(
            Q(produto__nome__icontains=query) |
            Q(produto__sku__icontains=query) |
            Q(produto__ean__icontains=query) |
            Q(numero_lote__icontains=query) |
            Q(fornecedor__icontains=query) |
            Q(numero_nota_fiscal__icontains=query)
        )

    lotes = lotes.order_by('-data_entrada', '-pk')

    # Paginação (20 itens por página)
    paginator = Paginator(lotes, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'estoque/lista_lotes.html', {
        'page_obj': page_obj,
        'query': query,
        'total_resultados': paginator.count,
    })

@login_required
def entrada_estoque(request):
    empresa = get_empresa_usuario(request.user)
    if request.method == 'POST':
        form = LoteForm(request.user, request.POST, request.FILES)
        if form.is_valid():
            lote = form.save(commit=False)
            if lote.produto.empresa != empresa:
                return redirect('lista_produtos')
            
            lote.quantidade_atual = lote.quantidade_inicial
            lote.save()
            messages.success(request, 'Lote registrado com sucesso!')
            return redirect('lista_lotes')
    else:
        form = LoteForm(user=request.user)
    produtos = Produto.objects.filter(empresa=empresa, ativo=True).select_related('categoria', 'localizacao').order_by('nome')
    return render(request, 'estoque/entrada_estoque.html', {'form': form, 'produtos': produtos})


# --- SAÍDAS (FEFO & BAIXA MÚLTIPLA) ---
@login_required
@never_cache
@transaction.atomic
def registrar_saida(request):
    import json
    import uuid
    empresa = get_empresa_usuario(request.user)
    error_message = None

    if request.method == 'POST':
        itens_json = request.POST.get('itens_json')

        # -----------------------------------------------------------------
        # FLUXO 1: BAIXA MÚLTIPLA (NOVO MOTOR MULTI-ITEM)
        # -----------------------------------------------------------------
        if itens_json:
            try:
                itens = json.loads(itens_json)
                motivo_geral = request.POST.get('motivo', '').strip()
                if not motivo_geral:
                    error_message = "Por favor, informe o motivo ou destino geral da baixa."
                elif not itens or not isinstance(itens, list):
                    error_message = "Adicione ao menos um item à lista de baixa antes de confirmar."
                else:
                    codigo_grupo = f"BX-{timezone.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
                    total_pecas = 0
                    total_itens_processados = 0

                    with transaction.atomic():
                        for idx, item in enumerate(itens, 1):
                            prod_id = item.get('produto_id')
                            qtd_solicitada = int(item.get('quantidade', 0))
                            lote_id = item.get('lote_id')
                            valor_venda = item.get('valor_venda')
                            if valor_venda is not None and valor_venda != '':
                                try:
                                    valor_venda = float(valor_venda)
                                except (ValueError, TypeError):
                                    valor_venda = None
                            else:
                                valor_venda = None

                            if qtd_solicitada <= 0:
                                raise ValueError(f"Quantidade inválida informada para o item #{idx}.")

                            produto = Produto.objects.select_for_update().get(id=prod_id, empresa=empresa)

                            # FLUXO 1.A: Lote Específico Manual
                            if lote_id:
                                lote = Lote.objects.select_for_update().get(id=lote_id, produto=produto)
                                if lote.quantidade_atual < qtd_solicitada:
                                    raise ValueError(f"Saldo insuficiente no Lote '{lote.numero_lote}' do produto '{produto.nome}'. Disponível: {lote.quantidade_atual}, solicitado: {qtd_solicitada}.")

                                lote.quantidade_atual -= qtd_solicitada
                                lote.save()

                                SaidaEstoque.objects.create(
                                    produto=produto,
                                    lote=lote,
                                    quantidade=qtd_solicitada,
                                    motivo=f"{motivo_geral} (Lote: {lote.numero_lote})",
                                    usuario=request.user,
                                    valor_venda=valor_venda,
                                    codigo_grupo=codigo_grupo
                                )
                            # FLUXO 1.B: Baixa Automática (FEFO / FIFO)
                            else:
                                if produto.saldo_total < qtd_solicitada:
                                    raise ValueError(f"Saldo insuficiente para o produto '{produto.nome}'. Total em estoque: {produto.saldo_total}, solicitado: {qtd_solicitada}.")

                                lotes_ativos = Lote.objects.select_for_update().filter(
                                    produto=produto,
                                    status='ATIVO',
                                    quantidade_atual__gt=0
                                ).order_by('data_validade', 'data_entrada')

                                qtd_restante = qtd_solicitada
                                lotes_afetados = []

                                for l in lotes_ativos:
                                    if qtd_restante <= 0:
                                        break
                                    qtd_retirar = min(qtd_restante, l.quantidade_atual)
                                    l.quantidade_atual -= qtd_retirar
                                    l.save()

                                    SaidaEstoque.objects.create(
                                        produto=produto,
                                        lote=l,
                                        quantidade=qtd_retirar,
                                        motivo=f"{motivo_geral} (Auto: Lote {l.numero_lote})",
                                        usuario=request.user,
                                        valor_venda=valor_venda,
                                        codigo_grupo=codigo_grupo
                                    )
                                    qtd_restante -= qtd_retirar
                                    lotes_afetados.append(l.numero_lote)

                            total_pecas += qtd_solicitada
                            total_itens_processados += 1


                    messages.success(request, f"Baixa múltipla confirmada com sucesso! Código #{codigo_grupo} ({total_itens_processados} produto(s) baixados, totalizando {total_pecas} unidade(s)).")
                    return redirect('lista_saidas')

            except (ValueError, Produto.DoesNotExist, Lote.DoesNotExist) as e:
                error_message = str(e)
            except Exception as e:
                error_message = f"Erro técnico ao processar baixa: {str(e)}"

        # -----------------------------------------------------------------
        # FLUXO 2: RETROCOMPATIBILIDADE (BAIXA INDIVIDUAL LEGADO VIA FORM)
        # -----------------------------------------------------------------
        else:
            form = SaidaEstoqueForm(user=request.user, data=request.POST)
            if form.is_valid():
                produto = form.cleaned_data['produto']
                qtd_solicitada = form.cleaned_data['quantidade']
                motivo = form.cleaned_data['motivo']
                lote_escolhido = form.cleaned_data['lote_especifico']
                valor_venda = form.cleaned_data.get('valor_venda')
                
                if produto.empresa != empresa:
                    return redirect('lista_produtos')

                if lote_escolhido:
                    lote_escolhido = Lote.objects.select_for_update().get(id=lote_escolhido.id)
                    if lote_escolhido.produto != produto:
                        error_message = "O lote selecionado não pertence ao produto informado."
                    elif lote_escolhido.quantidade_atual < qtd_solicitada:
                        error_message = f"O Lote {lote_escolhido.numero_lote} só tem {lote_escolhido.quantidade_atual} unidades. Você pediu {qtd_solicitada}."
                    else:
                        lote_escolhido.quantidade_atual -= qtd_solicitada
                        lote_escolhido.save() 
                        
                        SaidaEstoque.objects.create(
                            produto=produto,
                            lote=lote_escolhido,
                            quantidade=qtd_solicitada,
                            motivo=f"{motivo} (Lote Manual: {lote_escolhido.numero_lote})",
                            usuario=request.user,
                            valor_venda=valor_venda 
                        )
                        messages.success(request, f"Saída manual do lote {lote_escolhido.numero_lote} realizada!")
                        return redirect('lista_saidas')
                else: 
                    if produto.saldo_total < qtd_solicitada:
                        error_message = f"Saldo Insuficiente! Total disponível: {produto.saldo_total}"
                    else:
                        lotes = Lote.objects.select_for_update().filter(
                            produto=produto, 
                            status='ATIVO', 
                            quantidade_atual__gt=0
                        ).order_by('data_validade', 'data_entrada')

                        qtd_restante = qtd_solicitada
                        lotes_afetados = []

                        for lote in lotes:
                            if qtd_restante <= 0: 
                                break
                            qtd_retirar = min(qtd_restante, lote.quantidade_atual)
                            lote.quantidade_atual -= qtd_retirar
                            lote.save()
                            
                            SaidaEstoque.objects.create(
                                produto=produto,
                                lote=lote,
                                quantidade=qtd_retirar,
                                motivo=f"{motivo} (Auto: Lote {lote.numero_lote})",
                                usuario=request.user,
                                valor_venda=valor_venda
                            )
                            qtd_restante -= qtd_retirar
                            lotes_afetados.append(lote.numero_lote)

                        messages.success(request, f"Saída automática realizada com sucesso (Lotes: {', '.join(lotes_afetados)}).")
                        return redirect('lista_saidas')

    # Dados para alimentar o seletor rápido no frontend
    produtos_qs = Produto.objects.filter(empresa=empresa).annotate(
        saldo_ativo=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    ).order_by('nome')

    produtos_lista = [
        {
            'id': p.id,
            'nome': p.nome,
            'sku': p.sku or '',
            'unidade': p.get_unidade_display(),
            'saldo': p.saldo_ativo
        }
        for p in produtos_qs
    ]

    form = SaidaEstoqueForm(user=request.user)

    return render(request, 'estoque/form_saida.html', {
        'form': form,
        'produtos': produtos_qs,
        'produtos_json': json.dumps(produtos_lista, default=str),
        'error_message': error_message
    })

@login_required
def lista_saidas(request):
    empresa = get_empresa_usuario(request.user)
    saidas = SaidaEstoque.objects.filter(
        produto__empresa=empresa
    ).select_related('produto', 'lote', 'usuario').order_by('-data')
    return render(request, 'estoque/lista_saidas.html', {'saidas': saidas})


# --- EMPRÉSTIMOS ---
@login_required
@requer_modulo('modulo_emprestimos')
@transaction.atomic
def registrar_emprestimo(request):
    import uuid
    empresa = get_empresa_usuario(request.user)
    
    if request.method == 'POST':
        form = EmprestimoForm(request.user, request.POST)
        if form.is_valid():
            produto = form.cleaned_data['produto']
            lote_especifico = form.cleaned_data.get('lote')
            qtd_solicitada = form.cleaned_data['quantidade']
            solicitante = form.cleaned_data['solicitante']
            observacao = form.cleaned_data.get('observacao') or ''
            codigo_grupo = f"EMP-{uuid.uuid4().hex[:8].upper()}"

            # 1. ALOCAÇÃO EM LOTE ESPECÍFICO SELECIONADO
            if lote_especifico:
                lote = Lote.objects.select_for_update().get(id=lote_especifico.id, produto__empresa=empresa)
                if lote.quantidade_atual < qtd_solicitada:
                    messages.error(
                        request, 
                        f"Estoque insuficiente no lote selecionado! O Lote '{lote.numero_lote}' possui apenas {lote.quantidade_atual} {produto.get_unidade_display()}."
                    )
                else:
                    lote.quantidade_atual -= qtd_solicitada
                    lote.save()

                    emp = Emprestimo.objects.create(
                        produto=produto,
                        lote=lote,
                        quantidade=qtd_solicitada,
                        quantidade_devolvida=Decimal('0.00'),
                        solicitante=solicitante,
                        observacao=observacao,
                        responsavel_saida=request.user,
                        data_saida=timezone.now(),
                        codigo_grupo=codigo_grupo
                    )

                    HistoricoEmprestimo.objects.create(
                        emprestimo=emp,
                        usuario=request.user,
                        tipo_acao='CRIACAO',
                        quantidade=qtd_solicitada,
                        saldo_restante=qtd_solicitada,
                        observacao=f"Saída manual do Lote '{lote.numero_lote}' para {solicitante}." + (f" Obs: {observacao}" if observacao else "")
                    )

                    messages.success(
                        request, 
                        f"Empréstimo de {qtd_solicitada} {produto.get_unidade_display()} (Lote {lote.numero_lote}) registrado com sucesso!"
                    )
                    return redirect('lista_emprestimos')

            # 2. ALOCAÇÃO AUTOMÁTICA (FIFO/FEFO - Lote mais antigo primeiro)
            else:
                estoque_total = Lote.objects.filter(
                    produto=produto, 
                    status='ATIVO', 
                    produto__empresa=empresa 
                ).aggregate(total=Sum('quantidade_atual'))['total'] or 0

                if estoque_total < qtd_solicitada:
                    messages.error(
                        request, 
                        f"Estoque insuficiente! Disponível: {estoque_total} {produto.get_unidade_display()}. Solicitado: {qtd_solicitada}."
                    )
                else:
                    lotes_disponiveis = Lote.objects.select_for_update().filter(
                        produto=produto, 
                        status='ATIVO', 
                        quantidade_atual__gt=0,
                        produto__empresa=empresa 
                    ).order_by('data_validade', 'data_entrada')

                    qtd_restante = qtd_solicitada

                    for lote in lotes_disponiveis:
                        if qtd_restante <= 0:
                            break

                        qtd_a_retirar = min(lote.quantidade_atual, qtd_restante)
                        lote.quantidade_atual -= qtd_a_retirar
                        lote.save()

                        emp = Emprestimo.objects.create(
                            produto=produto,
                            lote=lote,
                            quantidade=qtd_a_retirar,
                            quantidade_devolvida=Decimal('0.00'),
                            solicitante=solicitante,
                            observacao=observacao,
                            responsavel_saida=request.user,
                            data_saida=timezone.now(),
                            codigo_grupo=codigo_grupo
                        )

                        HistoricoEmprestimo.objects.create(
                            emprestimo=emp,
                            usuario=request.user,
                            tipo_acao='CRIACAO',
                            quantidade=qtd_a_retirar,
                            saldo_restante=qtd_a_retirar,
                            observacao=f"Alocação automática (FIFO) do Lote '{lote.numero_lote}' para {solicitante}." + (f" Obs: {observacao}" if observacao else "")
                        )

                        qtd_restante -= qtd_a_retirar

                    messages.success(
                        request, 
                        f"Empréstimo de {qtd_solicitada} {produto.get_unidade_display()} registrado com sucesso!"
                    )
                    return redirect('lista_emprestimos')
    else:
        form = EmprestimoForm(request.user)

    produtos = Produto.objects.filter(empresa=empresa, ativo=True).select_related('categoria', 'localizacao').annotate(
        saldo_ativo=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    ).order_by('nome')
    produtos_data = list(Produto.objects.filter(empresa=empresa, ativo=True).values('id', 'nome', 'categoria_id'))
    import json
    produtos_json = json.dumps(produtos_data, default=str)

    return render(request, 'estoque/registrar_emprestimo.html', {
        'form': form, 
        'produtos': produtos,
        'produtos_json': produtos_json
    })

@login_required
@requer_modulo('modulo_emprestimos')
def lista_emprestimos(request):
    empresa = get_empresa_usuario(request.user)
    busca = request.GET.get('busca', '').strip()
    status_filtro = request.GET.get('status', '').strip()

    qs_base = Emprestimo.objects.filter(
        produto__empresa=empresa
    ).select_related('produto', 'lote', 'responsavel_saida', 'responsavel_devolucao')

    # Métricas para os Cards de Resumo
    total_registros = qs_base.count()
    total_abertos = qs_base.filter(devolvido=False).filter(Q(quantidade_devolvida=Decimal('0.00')) | Q(quantidade_devolvida__isnull=True)).count()
    total_parciais = qs_base.filter(devolvido=False, quantidade_devolvida__gt=Decimal('0.00')).count()
    total_finalizados = qs_base.filter(devolvido=True).count()

    qs = qs_base
    if busca:
        qs = qs.filter(
            Q(solicitante__icontains=busca) |
            Q(produto__nome__icontains=busca) |
            Q(lote__numero_lote__icontains=busca) |
            Q(observacao__icontains=busca) |
            Q(codigo_grupo__icontains=busca)
        )

    if status_filtro == 'aberto':
        qs = qs.filter(devolvido=False).filter(Q(quantidade_devolvida=Decimal('0.00')) | Q(quantidade_devolvida__isnull=True))
    elif status_filtro == 'parcial':
        qs = qs.filter(devolvido=False, quantidade_devolvida__gt=Decimal('0.00'))
    elif status_filtro == 'pendentes':
        qs = qs.filter(devolvido=False)
    elif status_filtro == 'finalizado':
        qs = qs.filter(devolvido=True)

    emprestimos = qs.order_by('-data_saida')

    return render(request, 'estoque/lista_emprestimos.html', {
        'emprestimos': emprestimos,
        'busca': busca,
        'status_filtro': status_filtro,
        'total_registros': total_registros,
        'total_abertos': total_abertos,
        'total_parciais': total_parciais,
        'total_finalizados': total_finalizados,
    })

@login_required
@requer_modulo('modulo_emprestimos')
@transaction.atomic
def devolver_item(request, pk):
    # [SEGURANÇA M4] Filtra pela empresa do usuário para prevenir IDOR
    empresa = get_empresa_usuario(request.user)
    emprestimo = get_object_or_404(Emprestimo.objects.select_for_update(), pk=pk, produto__empresa=empresa)
    
    if request.method == 'POST':
        if not emprestimo.devolvido and emprestimo.quantidade_pendente > Decimal('0.00'):
            qtd_a_devolver = emprestimo.quantidade_pendente
            motivo_devolucao = request.POST.get('observacao', '').strip()
            
            # Devolve as unidades restantes ao lote
            if emprestimo.lote:
                lote = Lote.objects.select_for_update().get(id=emprestimo.lote.id)
                lote.quantidade_atual += qtd_a_devolver
                lote.save()
            else:
                lote_ativo = Lote.objects.filter(produto=emprestimo.produto, status='ATIVO').first()
                if lote_ativo:
                    lote_ativo.quantidade_atual += qtd_a_devolver
                    lote_ativo.save()
                    emprestimo.lote = lote_ativo
                else:
                    novo_lote = Lote.objects.create(
                        produto=emprestimo.produto,
                        numero_lote='RETORNO',
                        quantidade_inicial=qtd_a_devolver,
                        quantidade_atual=qtd_a_devolver,
                        status='ATIVO'
                    )
                    emprestimo.lote = novo_lote

            emprestimo.quantidade_devolvida = emprestimo.quantidade
            emprestimo.devolvido = True
            emprestimo.data_devolucao = timezone.now()
            emprestimo.responsavel_devolucao = request.user
            emprestimo.save()
            
            obs_texto = f"Devolução total de {qtd_a_devolver} {emprestimo.produto.get_unidade_display()} confirmada."
            if motivo_devolucao:
                obs_texto += f" Obs: {motivo_devolucao}"
            
            HistoricoEmprestimo.objects.create(
                emprestimo=emprestimo,
                usuario=request.user,
                tipo_acao='DEVOLUCAO_TOTAL',
                quantidade=qtd_a_devolver,
                saldo_restante=Decimal('0.00'),
                observacao=obs_texto
            )
            
            messages.success(request, f"Devolução total de {qtd_a_devolver} {emprestimo.produto.get_unidade_display()} confirmada com sucesso!")
        else:
            messages.warning(request, "Este empréstimo já foi finalizado.")
            
    return redirect('lista_emprestimos')

@login_required
@requer_modulo('modulo_emprestimos')
@transaction.atomic
def devolver_emprestimo_parcial(request, pk):
    """Realiza devolução parcial de um empréstimo, devolvendo saldo ao lote e auditando no histórico"""
    empresa = get_empresa_usuario(request.user)
    emprestimo = get_object_or_404(Emprestimo.objects.select_for_update(), pk=pk, produto__empresa=empresa)
    
    if request.method == 'POST':
        if emprestimo.devolvido or emprestimo.quantidade_pendente <= Decimal('0.00'):
            messages.warning(request, "Este empréstimo já está totalmente finalizado.")
            return redirect('lista_emprestimos')

        raw_qtd = request.POST.get('quantidade', '').strip().replace(',', '.')
        observacao = request.POST.get('observacao', '').strip()

        try:
            qtd_a_devolver = Decimal(raw_qtd)
        except (ValueError, TypeError, InvalidOperation):
            messages.error(request, "Informe um valor numérico válido para a quantidade a devolver.")
            return redirect('lista_emprestimos')

        if qtd_a_devolver <= Decimal('0.00'):
            messages.error(request, "A quantidade a devolver deve ser maior que zero.")
            return redirect('lista_emprestimos')

        if qtd_a_devolver > emprestimo.quantidade_pendente:
            messages.error(
                request, 
                f"A quantidade a devolver ({qtd_a_devolver}) não pode ultrapassar o saldo pendente ({emprestimo.quantidade_pendente})."
            )
            return redirect('lista_emprestimos')

        # 1. Restaura estoque no lote
        if emprestimo.lote:
            lote = Lote.objects.select_for_update().get(id=emprestimo.lote.id)
            lote.quantidade_atual += qtd_a_devolver
            lote.save()
        else:
            lote_ativo = Lote.objects.filter(produto=emprestimo.produto, status='ATIVO').first()
            if lote_ativo:
                lote_ativo.quantidade_atual += qtd_a_devolver
                lote_ativo.save()
                emprestimo.lote = lote_ativo
            else:
                novo_lote = Lote.objects.create(
                    produto=emprestimo.produto,
                    numero_lote='RETORNO',
                    quantidade_inicial=qtd_a_devolver,
                    quantidade_atual=qtd_a_devolver,
                    status='ATIVO'
                )
                emprestimo.lote = novo_lote

        # 2. Atualiza empréstimo
        emprestimo.quantidade_devolvida = (emprestimo.quantidade_devolvida or Decimal('0.00')) + qtd_a_devolver
        emprestimo.responsavel_devolucao = request.user
        emprestimo.data_devolucao = timezone.now()

        is_finalizado = emprestimo.quantidade_devolvida >= emprestimo.quantidade
        if is_finalizado:
            emprestimo.devolvido = True
            tipo_acao = 'DEVOLUCAO_TOTAL'
            msg = f"Devolução concluída! Todas as {emprestimo.quantidade} unidades do item foram devolvidas ao estoque."
        else:
            tipo_acao = 'DEVOLUCAO_PARCIAL'
            msg = f"Devolução parcial de {qtd_a_devolver} {emprestimo.produto.get_unidade_display()} confirmada! Saldo restante: {emprestimo.quantidade_pendente}."

        emprestimo.save()

        # 3. Registra na trilha de auditoria
        obs_texto = f"Devolução parcial de {qtd_a_devolver} {emprestimo.produto.get_unidade_display()}. Restante pendente: {emprestimo.quantidade_pendente}."
        if observacao:
            obs_texto += f" Obs: {observacao}"

        HistoricoEmprestimo.objects.create(
            emprestimo=emprestimo,
            usuario=request.user,
            tipo_acao=tipo_acao,
            quantidade=qtd_a_devolver,
            saldo_restante=emprestimo.quantidade_pendente,
            observacao=obs_texto
        )

        messages.success(request, msg)

    return redirect('lista_emprestimos')

@login_required
@never_cache
@requer_modulo('modulo_emprestimos')
def api_historico_emprestimo(request, pk):
    """Retorna o histórico de eventos e auditoria de um empréstimo em formato JSON"""
    empresa = get_empresa_usuario(request.user)
    emprestimo = get_object_or_404(Emprestimo, pk=pk, produto__empresa=empresa)

    historicos = emprestimo.historicos.all().select_related('usuario').order_by('-data_registro')
    
    # Retrocompatibilidade com registros legados
    if not historicos.exists():
        qtd_ini = emprestimo.quantidade if emprestimo.quantidade is not None else Decimal('1.00')
        HistoricoEmprestimo.objects.create(
            emprestimo=emprestimo,
            usuario=emprestimo.responsavel_saida,
            tipo_acao='CRIACAO',
            quantidade=qtd_ini,
            saldo_restante=Decimal('0.00') if emprestimo.devolvido else qtd_ini,
            observacao=f"Empréstimo inicial para {emprestimo.solicitante}.",
            data_registro=emprestimo.data_saida or timezone.now()
        )
        if emprestimo.devolvido:
            HistoricoEmprestimo.objects.create(
                emprestimo=emprestimo,
                usuario=emprestimo.responsavel_devolucao or emprestimo.responsavel_saida,
                tipo_acao='DEVOLUCAO_TOTAL',
                quantidade=qtd_ini,
                saldo_restante=Decimal('0.00'),
                observacao="Devolução total confirmada.",
                data_registro=emprestimo.data_devolucao or emprestimo.data_saida or timezone.now()
            )
        historicos = emprestimo.historicos.all().select_related('usuario').order_by('-data_registro')

    dados_historico = []
    for h in historicos:
        h_qtd = h.quantidade if h.quantidade is not None else Decimal('0.00')
        h_saldo = h.saldo_restante if h.saldo_restante is not None else Decimal('0.00')
        dados_historico.append({
            'id': h.id,
            'tipo_acao': h.tipo_acao,
            'tipo_acao_display': h.get_tipo_acao_display(),
            'quantidade': f"{h_qtd:.2f}".rstrip('0').rstrip('.') if h_qtd % 1 == 0 else f"{h_qtd:.2f}",
            'saldo_restante': f"{h_saldo:.2f}".rstrip('0').rstrip('.') if h_saldo % 1 == 0 else f"{h_saldo:.2f}",
            'usuario': (h.usuario.get_full_name() or h.usuario.username) if h.usuario else 'Sistema',
            'data': h.data_registro.strftime('%d/%m/%Y %H:%M') if h.data_registro else '-',
            'observacao': h.observacao or '',
        })

    qtd_total = emprestimo.quantidade if emprestimo.quantidade is not None else Decimal('0.00')
    qtd_dev = emprestimo.quantidade_devolvida if emprestimo.quantidade_devolvida is not None else Decimal('0.00')
    qtd_pend = emprestimo.quantidade_pendente if emprestimo.quantidade_pendente is not None else Decimal('0.00')

    resp = JsonResponse({
        'sucesso': True,
        'emprestimo_id': emprestimo.id,
        'codigo_grupo': emprestimo.codigo_grupo or f"EMP-{emprestimo.id}",
        'produto': emprestimo.produto.nome if emprestimo.produto else 'Sem Produto',
        'unidade': emprestimo.produto.get_unidade_display() if emprestimo.produto else 'UN',
        'solicitante': emprestimo.solicitante,
        'lote': emprestimo.lote.numero_lote if emprestimo.lote else 'N/A',
        'quantidade_total': f"{qtd_total:.2f}".rstrip('0').rstrip('.') if qtd_total % 1 == 0 else f"{qtd_total:.2f}",
        'quantidade_devolvida': f"{qtd_dev:.2f}".rstrip('0').rstrip('.') if qtd_dev % 1 == 0 else f"{qtd_dev:.2f}",
        'quantidade_pendente': f"{qtd_pend:.2f}".rstrip('0').rstrip('.') if qtd_pend % 1 == 0 else f"{qtd_pend:.2f}",
        'status': emprestimo.status_emprestimo,
        'percentual': emprestimo.percentual_devolvido,
        'data_saida': emprestimo.data_saida.strftime('%d/%m/%Y %H:%M') if emprestimo.data_saida else '-',
        'responsavel_saida': (emprestimo.responsavel_saida.get_full_name() or emprestimo.responsavel_saida.username) if emprestimo.responsavel_saida else 'Sistema',
        'historicos': dados_historico,
    })
    resp['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0, private'
    resp['Pragma'] = 'no-cache'
    resp['Expires'] = '0'
    return resp

# --- EQUIPE ---
@login_required
def lista_funcionarios(request):
    empresa = get_empresa_usuario(request.user)
    if not request.user.userprofile.e_dono:
        messages.error(request, "Acesso restrito.")
        return redirect('dashboard')
        
    funcionarios = UserProfile.objects.filter(empresa=empresa)
    return render(request, 'estoque/lista_funcionarios.html', {'funcionarios': funcionarios})

@login_required
def criar_funcionario(request):
    empresa = get_empresa_usuario(request.user)
    if not request.user.userprofile.e_dono:
        return redirect('dashboard')


    prefixo_empresa = slugify(empresa.nome).replace('-', '')

    if request.method == 'POST':
        form = FuncionarioForm(request.POST)
        if form.is_valid():
          
            user = form.save(commit=False)
            
            sufixo = form.cleaned_data['username'].lower()
            
            
            login_final = f"{prefixo_empresa}.{sufixo}"
            
            
            if User.objects.filter(username=login_final).exists():
                form.add_error('username', f"O usuário '{login_final}' já existe nesta empresa.")
            else:
                user.username = login_final
                user.set_password(form.cleaned_data['password'])
                user.save()
                UserProfile.objects.create(user=user, empresa=empresa, e_dono=False)
                
                messages.success(request, f"Funcionário criado! Login de acesso: {login_final}")
                return redirect('lista_funcionarios')
    else:
        form = FuncionarioForm()

    return render(request, 'estoque/criar_funcionario.html', {
        'form': form,
        'prefixo': prefixo_empresa 
    })


@login_required
@transaction.atomic
def editar_funcionario(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not (hasattr(request.user, 'userprofile') and request.user.userprofile.e_dono):
        messages.error(request, "Acesso restrito a administradores.")
        return redirect('dashboard')

    funcionario_profile = get_object_or_404(UserProfile, user_id=pk, empresa=empresa)
    funcionario_user = funcionario_profile.user

    if request.method == 'POST':
        form = EditarFuncionarioForm(request.POST, user_instance=funcionario_user)
        if form.is_valid():
            novo_e_dono = form.cleaned_data['e_dono']
            novo_is_active = form.cleaned_data['is_active']

            # Trava de segurança anti-lockout: se for o próprio usuário e ele for o único dono ativo
            if funcionario_user == request.user:
                outros_donos_ativos = UserProfile.objects.filter(
                    empresa=empresa,
                    e_dono=True,
                    user__is_active=True
                ).exclude(user=request.user).exists()

                if not outros_donos_ativos:
                    if not novo_e_dono:
                        form.add_error('e_dono', 'Você é o único administrador ativo e não pode revogar seu próprio acesso de administrador.')
                    if not novo_is_active:
                        form.add_error('is_active', 'Você é o único administrador ativo e não pode desativar a sua própria conta.')

            if not form.errors:
                funcionario_user.first_name = form.cleaned_data['first_name']
                funcionario_user.last_name = form.cleaned_data['last_name']
                funcionario_user.email = form.cleaned_data['email']
                funcionario_user.is_active = novo_is_active

                nova_senha = form.cleaned_data.get('nova_senha')
                if nova_senha:
                    funcionario_user.set_password(nova_senha)

                funcionario_user.save()

                funcionario_profile.e_dono = novo_e_dono
                funcionario_profile.save()

                messages.success(request, f"Cadastro do usuário '{funcionario_user.get_full_name() or funcionario_user.username}' atualizado com sucesso! O histórico de ações permanece 100% preservado.")
                return redirect('lista_funcionarios')
    else:
        initial_data = {
            'first_name': funcionario_user.first_name,
            'last_name': funcionario_user.last_name,
            'email': funcionario_user.email,
            'e_dono': funcionario_profile.e_dono,
            'is_active': funcionario_user.is_active,
        }
        form = EditarFuncionarioForm(initial=initial_data, user_instance=funcionario_user)

    return render(request, 'estoque/editar_funcionario.html', {
        'form': form,
        'funcionario_user': funcionario_user,
        'funcionario_profile': funcionario_profile,
    })


@login_required
def historico_produto(request, pk):
    empresa = get_empresa_usuario(request.user)
    produto = get_object_or_404(Produto, pk=pk, empresa=empresa)
    
    # 1. Entradas (Lotes)
    lotes = Lote.objects.filter(produto=produto).order_by('data_entrada')
    
    # 2. Saídas (Baixas e Vendas)
    saidas = SaidaEstoque.objects.filter(produto=produto).select_related('lote', 'usuario').order_by('-data')
    
    # 3. Auditoria de Alterações da Tabela de Preços
    historico_precos = produto.historico_precos.select_related('usuario').order_by('-data_alteracao')
    
    # 4. Métricas Financeiras e Operacionais
    total_entradas_qtd = sum(l.quantidade_inicial for l in lotes)
    total_saidas_qtd = sum(s.quantidade for s in saidas)
    total_investido = sum(float(l.quantidade_inicial) * float(l.preco_compra) for l in lotes)
    
    saidas_com_valor = [s for s in saidas if s.valor_venda is not None]
    total_faturado = sum(float(s.quantidade) * float(s.valor_venda) for s in saidas_com_valor)
    
    custo_medio = float(produto.preco_medio)
    if custo_medio == 0 and total_entradas_qtd > 0:
        custo_medio = round(total_investido / total_entradas_qtd, 2)
        
    margem_atual = None
    markup_atual = None
    lucro_unitario = None
    preco_venda_float = float(produto.preco_venda) if produto.preco_venda else 0.0
    if produto.disponivel_venda and preco_venda_float > 0 and custo_medio > 0:
        lucro_unit = preco_venda_float - custo_medio
        lucro_unitario = round(lucro_unit, 2)
        margem_atual = round((lucro_unit / preco_venda_float) * 100, 1)
        markup_atual = round((lucro_unit / custo_medio) * 100, 1)

    # 5. Construção da Timeline Unificada para os Gráficos
    timeline_dict = {}
    
    for lote in lotes:
        d_str = lote.data_entrada.strftime("%Y-%m-%d")
        if d_str not in timeline_dict:
            timeline_dict[d_str] = {
                'display': lote.data_entrada.strftime("%d/%m/%Y"),
                'custo_sum': float(lote.preco_compra) * float(lote.quantidade_inicial),
                'custo_qtd': float(lote.quantidade_inicial),
                'custo': float(lote.preco_compra),
                'venda_sum': 0.0,
                'venda_qtd': 0.0,
                'venda': None,
                'tabela': None,
                'qtd_entrada': lote.quantidade_inicial,
                'qtd_saida': 0
            }
        else:
            timeline_dict[d_str]['custo_sum'] += float(lote.preco_compra) * float(lote.quantidade_inicial)
            timeline_dict[d_str]['custo_qtd'] += float(lote.quantidade_inicial)
            timeline_dict[d_str]['qtd_entrada'] += lote.quantidade_inicial
            if timeline_dict[d_str]['custo_qtd'] > 0:
                timeline_dict[d_str]['custo'] = round(timeline_dict[d_str]['custo_sum'] / timeline_dict[d_str]['custo_qtd'], 2)
            else:
                timeline_dict[d_str]['custo'] = float(lote.preco_compra)
            
    for s in saidas.order_by('data'):
        d_str = s.data.strftime("%Y-%m-%d")
        val_venda = float(s.valor_venda) if s.valor_venda is not None else None
        if d_str not in timeline_dict:
            timeline_dict[d_str] = {
                'display': s.data.strftime("%d/%m/%Y"),
                'custo_sum': 0.0,
                'custo_qtd': 0.0,
                'custo': None,
                'venda_sum': (val_venda * float(s.quantidade)) if val_venda is not None else 0.0,
                'venda_qtd': float(s.quantidade) if val_venda is not None else 0.0,
                'venda': val_venda,
                'tabela': None,
                'qtd_entrada': 0,
                'qtd_saida': s.quantidade
            }
        else:
            timeline_dict[d_str]['qtd_saida'] += s.quantidade
            if val_venda is not None:
                timeline_dict[d_str]['venda_sum'] += val_venda * float(s.quantidade)
                timeline_dict[d_str]['venda_qtd'] += float(s.quantidade)
                if timeline_dict[d_str]['venda_qtd'] > 0:
                    timeline_dict[d_str]['venda'] = round(timeline_dict[d_str]['venda_sum'] / timeline_dict[d_str]['venda_qtd'], 2)
            
    for hp in produto.historico_precos.order_by('data_alteracao'):
        d_str = hp.data_alteracao.strftime("%Y-%m-%d")
        if d_str not in timeline_dict:
            timeline_dict[d_str] = {
                'display': hp.data_alteracao.strftime("%d/%m/%Y"),
                'custo_sum': 0.0,
                'custo_qtd': 0.0,
                'custo': None,
                'venda_sum': 0.0,
                'venda_qtd': 0.0,
                'venda': None,
                'tabela': float(hp.preco_novo),
                'qtd_entrada': 0,
                'qtd_saida': 0
            }
        else:
            timeline_dict[d_str]['tabela'] = float(hp.preco_novo)
            
    sorted_dates = sorted(timeline_dict.keys())
    chart_labels = [timeline_dict[k]['display'] for k in sorted_dates]
    chart_custo = [timeline_dict[k]['custo'] for k in sorted_dates]
    chart_venda = [timeline_dict[k]['venda'] for k in sorted_dates]
    chart_tabela = [timeline_dict[k]['tabela'] for k in sorted_dates]
    chart_qtd_entrada = [timeline_dict[k]['qtd_entrada'] for k in sorted_dates]
    chart_qtd_saida = [timeline_dict[k]['qtd_saida'] for k in sorted_dates]
    
    # Retrocompatibilidade
    dados_compra = [
        {'x': lote.data_entrada.strftime("%Y-%m-%d"), 'x_display': lote.data_entrada.strftime("%d/%m/%Y"), 'y': float(lote.preco_compra)}
        for lote in lotes
    ]
    dados_venda = [
        {'x': s.data.strftime("%Y-%m-%d"), 'x_display': s.data.strftime("%d/%m/%Y"), 'y': float(s.valor_venda)}
        for s in saidas_com_valor
    ]

    context = {
        'produto': produto,
        'lotes': lotes.order_by('-data_entrada'),
        'saidas': saidas,
        'historico_precos': historico_precos,
        'total_entradas_qtd': total_entradas_qtd,
        'total_saidas_qtd': total_saidas_qtd,
        'total_investido': total_investido,
        'total_faturado': total_faturado,
        'custo_medio': custo_medio,
        'margem_atual': margem_atual,
        'markup_atual': markup_atual,
        'lucro_unitario': lucro_unitario,
        'chart_labels_json': json.dumps(chart_labels),
        'chart_custo_json': json.dumps(chart_custo),
        'chart_venda_json': json.dumps(chart_venda),
        'chart_tabela_json': json.dumps(chart_tabela),
        'chart_qtd_entrada_json': json.dumps(chart_qtd_entrada),
        'chart_qtd_saida_json': json.dumps(chart_qtd_saida),
        'dados_compra_json': json.dumps(dados_compra, cls=DjangoJSONEncoder),
        'dados_venda_json': json.dumps(dados_venda, cls=DjangoJSONEncoder),
    }
    
    return render(request, 'estoque/historico_produto.html', context)

@login_required
@never_cache
def api_detalhes_produto(request, pk):
    """Retorna JSON com configurações do produto para o Frontend"""
    try:
        empresa = get_empresa_usuario(request.user)
        produto = Produto.objects.get(pk=pk, empresa=empresa)
        resp = JsonResponse({
            'controla_lote': produto.controla_lote,
            'unidade': produto.unidade,
            'disponivel_venda': produto.disponivel_venda,
            'preco_venda': f"{produto.preco_venda:.2f}",
            'preco_medio': f"{produto.preco_medio:.2f}",
        })
        resp['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0, private'
        resp['Pragma'] = 'no-cache'
        resp['Expires'] = '0'
        return resp
    except Produto.DoesNotExist:
        return JsonResponse({'error': 'Produto não encontrado'}, status=404)
    

@login_required
@never_cache
def api_lotes_produto(request, pk):
    """Retorna os lotes ativos de um produto para o dropdown (sem cache)"""
    empresa = get_empresa_usuario(request.user)
    lotes = Lote.objects.filter(
        produto_id=pk, 
        produto__empresa=empresa, 
        status='ATIVO', 
        quantidade_atual__gt=0
    ).order_by('data_validade', 'data_entrada') 
    
    data = []
    for l in lotes:
        texto = f"Lote: {l.numero_lote} | Qtd: {l.quantidade_atual}"
        if l.data_validade:
            texto += f" | Val: {l.data_validade.strftime('%d/%m/%Y')}"
        
        data.append({
            'id': l.id,
            'texto': texto,
            'qtd_disponivel': l.quantidade_atual
        })
    
    resp = JsonResponse(data, safe=False)
    resp['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0, private'
    resp['Pragma'] = 'no-cache'
    resp['Expires'] = '0'
    return resp

@login_required
def criar_categoria_api(request):
    if request.method == 'POST':
        empresa = get_empresa_usuario(request.user)
        nome = request.POST.get('nome')
        
        if nome:
            nova_cat = Categoria.objects.create(empresa=empresa, nome=nome)
            return JsonResponse({
                'id': nova_cat.id, 
                'nome': nova_cat.nome,
                'status': 'success'
            })
            
    return JsonResponse({'status': 'error'}, status=400)

@login_required
def criar_localizacao_api(request):
    try:
        if request.method == 'POST':
            empresa = get_empresa_usuario(request.user)
            if not empresa:
                return JsonResponse({'status': 'error', 'message': 'Empresa não encontrada.'}, status=400)

            nome = request.POST.get('nome')
            
            if nome:
                nova_loc = Localizacao.objects.create(empresa=empresa, nome=nome)
                return JsonResponse({
                    'id': nova_loc.id, 
                    'nome': nova_loc.nome,
                    'status': 'success'
                })
            else:
                return JsonResponse({'status': 'error', 'message': 'Nome obrigatório.'}, status=400)
                
        return JsonResponse({'status': 'error', 'message': 'Método inválido.'}, status=400)

    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)
    
@login_required
@transaction.atomic
def editar_lote(request, pk):
    if not request.user.userprofile.e_dono:
        messages.error(request, "Apenas administradores podem editar lançamentos passados.")
        return redirect('lista_lotes')
    empresa = get_empresa_usuario(request.user)
    lote = get_object_or_404(Lote, pk=pk, produto__empresa=empresa)

    qtd_inicial_antiga = lote.quantidade_inicial

    if request.method == 'POST':
        form = LoteForm(request.user, request.POST, request.FILES, instance=lote)
        
        if form.is_valid():
            lote_editado = form.save(commit=False)
            
            
            diferenca = lote_editado.quantidade_inicial - qtd_inicial_antiga
            
            
            nova_qtd_atual = lote_editado.quantidade_atual + diferenca
            
        
            if nova_qtd_atual < 0:
                messages.error(request, f"Não é possível reduzir tanto a quantidade. Já foram vendidos itens deste lote. O mínimo aceitável seria {qtd_inicial_antiga - lote_editado.quantidade_atual}.")
            else:
                lote_editado.quantidade_atual = nova_qtd_atual
                lote_editado.save()
                messages.success(request, "Lote atualizado com sucesso! O estoque foi recalculado.")
                return redirect('lista_lotes')
                
    else:
        form = LoteForm(request.user, instance=lote)

    return render(request, 'estoque/editar_lote.html', {'form': form, 'lote': lote})

@login_required
def relatorios_gerais(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    hoje = timezone.now().date()
    inicio_mes = hoje.replace(day=1)

    # 1. Indicadores do Mês Comercial
    vendas_mes = Venda.objects.filter(empresa=empresa, status='CONCLUIDA', data_venda__date__gte=inicio_mes)
    total_faturado_mes = vendas_mes.aggregate(total=Sum('valor_total'))['total'] or Decimal('0.00')
    qtd_vendas_mes = vendas_mes.count()
    ticket_medio_mes = (total_faturado_mes / qtd_vendas_mes) if qtd_vendas_mes > 0 else Decimal('0.00')

    # 2. Indicadores de Estoque Atual
    lotes_ativos = Lote.objects.filter(produto__empresa=empresa, quantidade_atual__gt=0)
    total_itens_estoque = lotes_ativos.aggregate(s=Sum('quantidade_atual'))['s'] or 0
    valor_estoque = lotes_ativos.annotate(v=F('quantidade_atual') * F('preco_compra')).aggregate(s=Sum('v'))['s'] or Decimal('0.00')
    lotes_vencendo_30d = lotes_ativos.filter(data_validade__isnull=False, data_validade__gte=hoje, data_validade__lte=hoje + timedelta(days=30)).count()

    # 3. Indicadores de Recebíveis (Cheques a Compensar + Crediário Aberto)
    cheques_pendentes = Cheque.objects.filter(empresa=empresa, status='PENDENTE').aggregate(s=Sum('valor'))['s'] or Decimal('0.00')
    contas_abertas = ContaReceber.objects.filter(empresa=empresa, status__in=['PENDENTE', 'ATRASADO'])
    crediario_pendente = sum((Decimal(str(c.saldo_restante)) for c in contas_abertas), Decimal('0.00'))
    total_recebiveis = cheques_pendentes + crediario_pendente

    # Módulos ativos da empresa
    modulos, _ = ConfiguracaoEmpresa.objects.get_or_create(empresa=empresa)

    return render(request, 'estoque/relatorios_index.html', {
        'empresa': empresa,
        'total_faturado_mes': total_faturado_mes,
        'qtd_vendas_mes': qtd_vendas_mes,
        'ticket_medio_mes': ticket_medio_mes,
        'total_itens_estoque': total_itens_estoque,
        'valor_estoque': valor_estoque,
        'lotes_vencendo_30d': lotes_vencendo_30d,
        'cheques_pendentes': cheques_pendentes,
        'crediario_pendente': crediario_pendente,
        'total_recebiveis': total_recebiveis,
        'modulos': modulos,
        'hoje': hoje,
    })


def _obter_filtros_relatorio_vendas(request, empresa):
    vendas_qs = Venda.objects.filter(empresa=empresa).select_related('cliente', 'usuario').prefetch_related('itens', 'itens__produto', 'pagamentos')

    hoje = timezone.now().date()
    periodo_predefinido = request.GET.get('periodo', '').strip()
    data_inicio_str = request.GET.get('data_inicio', '').strip()
    data_fim_str = request.GET.get('data_fim', '').strip()

    data_inicio = None
    data_fim = None

    if periodo_predefinido == 'hoje':
        data_inicio = hoje
        data_fim = hoje
    elif periodo_predefinido == 'ontem':
        ontem = hoje - timedelta(days=1)
        data_inicio = ontem
        data_fim = ontem
    elif periodo_predefinido == '7dias':
        data_inicio = hoje - timedelta(days=7)
        data_fim = hoje
    elif periodo_predefinido == '30dias':
        data_inicio = hoje - timedelta(days=30)
        data_fim = hoje
    elif periodo_predefinido == 'este_mes':
        data_inicio = hoje.replace(day=1)
        data_fim = hoje
    elif periodo_predefinido == 'mes_passado':
        primeiro_deste_mes = hoje.replace(day=1)
        ultimo_mes_passado = primeiro_deste_mes - timedelta(days=1)
        data_inicio = ultimo_mes_passado.replace(day=1)
        data_fim = ultimo_mes_passado
    elif periodo_predefinido == 'este_ano':
        data_inicio = hoje.replace(month=1, day=1)
        data_fim = hoje
    elif periodo_predefinido == 'tudo':
        data_inicio = None
        data_fim = None
    else:
        # Se nenhuma data enviada e nenhum período predefinido na requisição inicial, assume mês corrente
        if not data_inicio_str and not data_fim_str and 'data_inicio' not in request.GET and 'data_fim' not in request.GET:
            data_inicio = hoje.replace(day=1)
            data_fim = hoje
            periodo_predefinido = 'este_mes'
        else:
            if data_inicio_str:
                try:
                    data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').date()
                except ValueError:
                    data_inicio = None
            if data_fim_str:
                try:
                    data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').date()
                except ValueError:
                    data_fim = None

    if data_inicio:
        vendas_qs = vendas_qs.filter(data_venda__date__gte=data_inicio)
    if data_fim:
        vendas_qs = vendas_qs.filter(data_venda__date__lte=data_fim)

    cliente_id = request.GET.get('cliente', '').strip()
    if cliente_id:
        if cliente_id == 'sem_cliente':
            vendas_qs = vendas_qs.filter(cliente__isnull=True)
        else:
            try:
                vendas_qs = vendas_qs.filter(cliente_id=int(cliente_id))
            except ValueError:
                pass

    vendedor_id = request.GET.get('vendedor', '').strip()
    if vendedor_id:
        try:
            vendas_qs = vendas_qs.filter(usuario_id=int(vendedor_id))
        except ValueError:
            pass

    forma_pagamento = request.GET.get('forma_pagamento', '').strip()
    if forma_pagamento:
        vendas_qs = vendas_qs.filter(forma_pagamento=forma_pagamento)

    status_pagamento = request.GET.get('status_pagamento', '').strip()
    if status_pagamento:
        vendas_qs = vendas_qs.filter(status_pagamento=status_pagamento)

    status_venda = request.GET.get('status_venda', 'CONCLUIDA').strip()
    if status_venda in ['CONCLUIDA', 'CANCELADA']:
        vendas_qs = vendas_qs.filter(status=status_venda)
    elif status_venda == 'TODAS':
        pass
    else:
        status_venda = 'CONCLUIDA'
        vendas_qs = vendas_qs.filter(status='CONCLUIDA')

    produto_id = request.GET.get('produto', '').strip()
    if produto_id:
        try:
            vendas_qs = vendas_qs.filter(itens__produto_id=int(produto_id)).distinct()
        except ValueError:
            pass

    q = request.GET.get('q', '').strip()
    if q:
        vendas_qs = vendas_qs.filter(
            Q(codigo_venda__icontains=q) |
            Q(cliente__nome__icontains=q) |
            Q(cliente__cpf_cnpj__icontains=q) |
            Q(observacoes__icontains=q)
        ).distinct()

    ordenacao = request.GET.get('ordenacao', '-data_venda').strip()
    campos_ordenacao_validos = ['-data_venda', 'data_venda', '-valor_total', 'valor_total', '-desconto', 'codigo_venda']
    if ordenacao not in campos_ordenacao_validos:
        ordenacao = '-data_venda'
    vendas_qs = vendas_qs.order_by(ordenacao)

    filtros_dict = {
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'periodo_predefinido': periodo_predefinido,
        'cliente_id': cliente_id,
        'vendedor_id': vendedor_id,
        'forma_pagamento': forma_pagamento,
        'status_pagamento': status_pagamento,
        'status_venda': status_venda,
        'produto_id': produto_id,
        'q': q,
        'ordenacao': ordenacao,
    }
    return vendas_qs, filtros_dict


@login_required
@requer_modulo('modulo_vendas_pdv')
def relatorio_vendas(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    vendas_qs, filtros = _obter_filtros_relatorio_vendas(request, empresa)
    total_registros = vendas_qs.count()

    # Métricas agregadas do conjunto completo filtrado
    vendas_concluidas = vendas_qs.filter(status='CONCLUIDA')

    stats = vendas_concluidas.aggregate(
        total_subtotal=Sum('valor_subtotal'),
        total_desconto=Sum('desconto'),
        total_adicional=Sum('valor_adicional'),
        total_liquido=Sum('valor_total'),
    )

    faturamento_bruto = stats['total_subtotal'] or Decimal('0.00')
    total_descontos = stats['total_desconto'] or Decimal('0.00')
    total_adicionais = stats['total_adicional'] or Decimal('0.00')
    faturamento_liquido = stats['total_liquido'] or Decimal('0.00')

    qtd_vendas_concluidas = vendas_concluidas.count()
    qtd_vendas_canceladas = vendas_qs.filter(status='CANCELADA').count()
    ticket_medio = (faturamento_liquido / qtd_vendas_concluidas) if qtd_vendas_concluidas > 0 else Decimal('0.00')

    itens_vendidos_total = ItemVenda.objects.filter(venda__in=vendas_concluidas).aggregate(total=Sum('quantidade'))['total'] or 0

    total_liquidado = sum((v.total_pago for v in vendas_concluidas), Decimal('0.00'))
    total_aberto_pendente = sum((v.saldo_restante for v in vendas_concluidas), Decimal('0.00'))

    # Distribuição por forma de pagamento
    distribuicao_pagamentos = {}
    for fp_key, fp_label in Venda.FORMAS_PAGAMENTO:
        vendas_fp = vendas_concluidas.filter(forma_pagamento=fp_key)
        total_fp = vendas_fp.aggregate(s=Sum('valor_total'))['s'] or Decimal('0.00')
        qtd_fp = vendas_fp.count()
        if qtd_fp > 0 or total_fp > 0:
            perc = (float(total_fp) / float(faturamento_liquido) * 100) if faturamento_liquido > 0 else 0
            distribuicao_pagamentos[fp_key] = {
                'label': fp_label,
                'total': total_fp,
                'qtd': qtd_fp,
                'percentual': round(perc, 1)
            }

    # Top 10 Produtos Mais Vendidos
    top_produtos = (
        ItemVenda.objects.filter(venda__in=vendas_concluidas)
        .values('produto__id', 'produto__nome', 'nome_produto')
        .annotate(
            qtd_total=Sum('quantidade'),
            valor_total=Sum('subtotal')
        )
        .order_by('-qtd_total')[:10]
    )

    # Limite / Paginação
    limite = request.GET.get('limite', '50').strip()
    if limite == 'todos':
        vendas_exibicao = list(vendas_qs)
        paginator = None
        page_obj = None
    else:
        try:
            limite_int = int(limite)
        except ValueError:
            limite_int = 50
        paginator = Paginator(vendas_qs, limite_int)
        page_num = request.GET.get('page', 1)
        page_obj = paginator.get_page(page_num)
        vendas_exibicao = page_obj.object_list

    clientes = Cliente.objects.filter(empresa=empresa, ativo=True).order_by('nome')
    vendedores = User.objects.filter(userprofile__empresa=empresa).order_by('first_name', 'username')
    produtos = Produto.objects.filter(empresa=empresa, ativo=True).order_by('nome')

    # Preservar querystring para paginação
    get_params = request.GET.copy()
    if 'page' in get_params:
        del get_params['page']
    querystring_limpa = get_params.urlencode()

    context = {
        'empresa': empresa,
        'vendas': vendas_exibicao,
        'page_obj': page_obj,
        'total_registros': total_registros,
        'faturamento_bruto': faturamento_bruto,
        'total_descontos': total_descontos,
        'total_adicionais': total_adicionais,
        'faturamento_liquido': faturamento_liquido,
        'ticket_medio': ticket_medio,
        'qtd_vendas_concluidas': qtd_vendas_concluidas,
        'qtd_vendas_canceladas': qtd_vendas_canceladas,
        'itens_vendidos_total': itens_vendidos_total,
        'total_liquidado': total_liquidado,
        'total_aberto_pendente': total_aberto_pendente,
        'distribuicao_pagamentos': distribuicao_pagamentos,
        'top_produtos': top_produtos,
        'clientes': clientes,
        'vendedores': vendedores,
        'produtos': produtos,
        'formas_pagamento_choices': Venda.FORMAS_PAGAMENTO,
        'status_pagamento_choices': Venda.STATUS_PAGAMENTO,
        'data_inicio': filtros['data_inicio'].strftime('%Y-%m-%d') if filtros['data_inicio'] else '',
        'data_fim': filtros['data_fim'].strftime('%Y-%m-%d') if filtros['data_fim'] else '',
        'periodo_predefinido': filtros['periodo_predefinido'],
        'cliente_selecionado': filtros['cliente_id'],
        'vendedor_selecionado': filtros['vendedor_id'],
        'forma_selecionada': filtros['forma_pagamento'],
        'status_pag_selecionado': filtros['status_pagamento'],
        'status_venda_selecionado': filtros['status_venda'],
        'produto_selecionado': filtros['produto_id'],
        'q': filtros['q'],
        'ordenacao': filtros['ordenacao'],
        'limite': limite,
        'querystring_limpa': querystring_limpa,
        'data_emissao': timezone.now(),
    }
    return render(request, 'estoque/relatorio_vendas.html', context)


@login_required
@requer_modulo('modulo_vendas_pdv')
def exportar_relatorio_vendas_csv(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return HttpResponse(status=403)

    vendas_qs, _ = _obter_filtros_relatorio_vendas(request, empresa)

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    nome_slug = slugify(empresa.nome) or 'empresa'
    data_slug = timezone.now().strftime('%Y%m%d_%H%M')
    response['Content-Disposition'] = f'attachment; filename="relatorio_vendas_{nome_slug}_{data_slug}.csv"'

    writer = csv.writer(response, delimiter=';')
    writer.writerow([
        'Código da Venda', 'Data/Hora', 'Cliente', 'CPF/CNPJ Cliente',
        'Vendedor', 'Forma de Pagamento', 'Detalhes dos Pagamentos', 'Qtd Itens',
        'Subtotal (R$)', 'Desconto (R$)', 'Adicional/Frete (R$)', 'Valor Total (R$)',
        'Status da Venda', 'Status Pagamento', 'Observações'
    ])

    for v in vendas_qs:
        writer.writerow([
            v.codigo_venda,
            v.data_venda.strftime('%d/%m/%Y %H:%M'),
            v.cliente.nome if v.cliente else 'Consumidor Final',
            v.cliente.cpf_cnpj if v.cliente and v.cliente.cpf_cnpj else '-',
            v.usuario.get_full_name() or v.usuario.username if v.usuario else 'Sistema',
            v.get_forma_pagamento_display(),
            v.resumo_meios_pagamento,
            v.itens.count(),
            f"{v.valor_subtotal:.2f}".replace('.', ','),
            f"{v.desconto:.2f}".replace('.', ','),
            f"{v.valor_adicional:.2f}".replace('.', ','),
            f"{v.valor_total:.2f}".replace('.', ','),
            v.get_status_display(),
            v.get_status_pagamento_display(),
            (v.observacoes or '').replace('\n', ' ').replace('\r', '')
        ])

    return response


@login_required
@requer_modulo('modulo_clientes_crediario')
def relatorio_clientes_debitos(request):
    """
    Relatório analítico e consolidado de todos os clientes da empresa com débitos
    e saldos em aberto (crediário, cheques pendentes, compras com pagamento parcial).
    Exibe o detalhamento por cliente, listando produtos comprados, parcelas com
    vencimento e dias de atraso, total da compra, total amortizado e saldo devedor.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    q = request.GET.get('q', '').strip()
    apenas_vencidas = request.GET.get('apenas_vencidas', '').strip() in ['1', 'true', 'sim']
    ordem = request.GET.get('ordem', 'nome').strip()

    vendas_qs = Venda.objects.filter(
        empresa=empresa,
        cliente__isnull=False
    ).exclude(
        status='CANCELADA'
    ).select_related(
        'cliente', 'usuario'
    ).prefetch_related(
        'itens__produto', 'pagamentos', 'parcelas', 'cheques'
    ).order_by('cliente__nome', '-data_venda')

    if q:
        vendas_qs = vendas_qs.filter(
            Q(cliente__nome__icontains=q) |
            Q(cliente__cpf_cnpj__icontains=q) |
            Q(codigo_venda__icontains=q)
        )

    vendas_pendentes = [v for v in vendas_qs if v.saldo_restante > Decimal('0.00')]
    hoje = timezone.now().date()

    if apenas_vencidas:
        vendas_filtradas = []
        for v in vendas_pendentes:
            tem_atraso = any(p.esta_vencida or (p.status in ['PENDENTE', 'ATRASADO'] and p.data_vencimento < hoje) for p in v.parcelas.all())
            if tem_atraso or (v.cliente and v.cliente.tem_debitos_vencidos):
                vendas_filtradas.append(v)
        vendas_pendentes = vendas_filtradas

    # Agrupamento por cliente
    clientes_dict = {}
    for v in vendas_pendentes:
        c_id = v.cliente.id
        if c_id not in clientes_dict:
            clientes_dict[c_id] = {
                'cliente': v.cliente,
                'vendas': [],
                'total_vendas': Decimal('0.00'),
                'total_pago': Decimal('0.00'),
                'saldo_devedor': Decimal('0.00'),
                'tem_vencidas': False,
                'qtd_compras': 0,
            }
        clientes_dict[c_id]['vendas'].append(v)
        clientes_dict[c_id]['total_vendas'] += v.valor_total
        clientes_dict[c_id]['total_pago'] += v.total_pago
        clientes_dict[c_id]['saldo_devedor'] += v.saldo_restante
        clientes_dict[c_id]['qtd_compras'] += 1

        for p in v.parcelas.all():
            if p.esta_vencida or (p.status in ['PENDENTE', 'ATRASADO'] and p.data_vencimento < hoje):
                clientes_dict[c_id]['tem_vencidas'] = True
                break

    # Ordenação dos grupos de clientes
    if ordem == 'maior_divida':
        grupos_clientes = sorted(clientes_dict.values(), key=lambda g: g['saldo_devedor'], reverse=True)
    elif ordem == 'compras':
        grupos_clientes = sorted(clientes_dict.values(), key=lambda g: g['qtd_compras'], reverse=True)
    else:  # 'nome'
        grupos_clientes = sorted(clientes_dict.values(), key=lambda g: (g['cliente'].nome or '').lower())

    total_clientes = len(grupos_clientes)
    total_compras_pendentes = len(vendas_pendentes)
    total_geral_faturado = sum((g['total_vendas'] for g in grupos_clientes), Decimal('0.00'))
    total_geral_pago = sum((g['total_pago'] for g in grupos_clientes), Decimal('0.00'))
    total_geral_em_aberto = sum((g['saldo_devedor'] for g in grupos_clientes), Decimal('0.00'))

    context = {
        'empresa': empresa,
        'grupos_clientes': grupos_clientes,
        'total_clientes': total_clientes,
        'total_compras_pendentes': total_compras_pendentes,
        'total_geral_faturado': total_geral_faturado,
        'total_geral_pago': total_geral_pago,
        'total_geral_em_aberto': total_geral_em_aberto,
        'q': q,
        'apenas_vencidas': apenas_vencidas,
        'ordem': ordem,
        'data_emissao': timezone.now(),
        'usuario_emissor': request.user,
    }
    return render(request, 'estoque/relatorio_clientes_debitos_pdf.html', context)


@login_required
@requer_modulo('modulo_clientes_crediario')
def exportar_relatorio_clientes_debitos_csv(request):
    """
    Exporta os dados detalhados de todos os clientes com débitos em aberto em formato CSV.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    q = request.GET.get('q', '').strip()
    apenas_vencidas = request.GET.get('apenas_vencidas', '').strip() in ['1', 'true', 'sim']
    ordem = request.GET.get('ordem', 'nome').strip()

    vendas_qs = Venda.objects.filter(
        empresa=empresa,
        cliente__isnull=False
    ).exclude(
        status='CANCELADA'
    ).select_related(
        'cliente', 'usuario'
    ).prefetch_related(
        'itens__produto', 'pagamentos', 'parcelas', 'cheques'
    ).order_by('cliente__nome', '-data_venda')

    if q:
        vendas_qs = vendas_qs.filter(
            Q(cliente__nome__icontains=q) |
            Q(cliente__cpf_cnpj__icontains=q) |
            Q(codigo_venda__icontains=q)
        )

    vendas_pendentes = [v for v in vendas_qs if v.saldo_restante > Decimal('0.00')]
    hoje = timezone.now().date()

    if apenas_vencidas:
        vendas_filtradas = []
        for v in vendas_pendentes:
            tem_atraso = any(p.esta_vencida or (p.status in ['PENDENTE', 'ATRASADO'] and p.data_vencimento < hoje) for p in v.parcelas.all())
            if tem_atraso or (v.cliente and v.cliente.tem_debitos_vencidos):
                vendas_filtradas.append(v)
        vendas_pendentes = vendas_filtradas

    if ordem == 'maior_divida':
        vendas_pendentes.sort(key=lambda v: v.saldo_restante, reverse=True)
    else:
        vendas_pendentes.sort(key=lambda v: (v.cliente.nome or '').lower())

    nome_slug = slugify(empresa.nome) or 'empresa'
    data_slug = timezone.now().strftime('%Y%m%d_%H%M')
    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = f'attachment; filename="clientes_debitos_{nome_slug}_{data_slug}.csv"'

    writer = csv.writer(response, delimiter=';')
    writer.writerow([
        'Cliente',
        'CPF/CNPJ',
        'Telefone',
        'Cidade',
        'Código da Venda',
        'Data/Hora',
        'Itens / Produtos Comprados',
        'Forma de Pagamento / Parcelas',
        'Total da Venda (R$)',
        'Total Já Pago (R$)',
        'Saldo Devedor (R$)'
    ])

    for v in vendas_pendentes:
        itens_str = ", ".join([f"{i.quantidade}x {i.nome_exibicao}" for i in v.itens.all()])
        parcelas_str = " | ".join([
            f"Parc {p.numero_parcela}/{p.total_parcelas}: R$ {p.saldo_restante:.2f} (Venc: {p.data_vencimento.strftime('%d/%m/%Y')})"
            for p in v.parcelas.all() if p.status != 'PAGO'
        ])
        fp_str = v.resumo_meios_pagamento or v.get_forma_pagamento_display()
        if parcelas_str:
            fp_str = f"{fp_str} [{parcelas_str}]"

        writer.writerow([
            v.cliente.nome,
            v.cliente.cpf_cnpj or '-',
            v.cliente.telefone or '-',
            v.cliente.cidade or '-',
            v.codigo_venda,
            v.data_venda.strftime('%d/%m/%Y %H:%M'),
            itens_str,
            fp_str,
            f"{v.valor_total:.2f}".replace('.', ','),
            f"{v.total_pago:.2f}".replace('.', ','),
            f"{v.saldo_restante:.2f}".replace('.', ',')
        ])

    return response




@login_required
def relatorio_estoque_saldo(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    lotes = Lote.objects.filter(
        quantidade_atual__gt=0, 
        produto__empresa=empresa
    ).select_related('produto', 'produto__categoria')

    # Filtros
    q = request.GET.get('q', '').strip()
    if q:
        lotes = lotes.filter(
            Q(produto__nome__icontains=q) |
            Q(produto__sku__icontains=q) |
            Q(numero_lote__icontains=q)
        )

    categoria_id = request.GET.get('categoria', '').strip()
    if categoria_id:
        try:
            lotes = lotes.filter(produto__categoria_id=int(categoria_id))
        except ValueError:
            pass

    hoje = timezone.now().date()
    validade = request.GET.get('validade', '').strip()
    if validade == 'vencidos':
        lotes = lotes.filter(data_validade__isnull=False, data_validade__lt=hoje)
    elif validade == '30dias':
        lotes = lotes.filter(data_validade__isnull=False, data_validade__gte=hoje, data_validade__lte=hoje + timedelta(days=30))
    elif validade == '60dias':
        lotes = lotes.filter(data_validade__isnull=False, data_validade__gte=hoje, data_validade__lte=hoje + timedelta(days=60))
    elif validade == '180dias':
        lotes = lotes.filter(data_validade__isnull=False, data_validade__gte=hoje, data_validade__lte=hoje + timedelta(days=180))

    lotes = lotes.annotate(
        valor_lote=F('quantidade_atual') * F('preco_compra')
    )

    ordenacao = request.GET.get('ordenacao', 'produto__nome').strip()
    if ordenacao == 'produto':
        lotes = lotes.order_by('produto__nome')
    elif ordenacao == '-quantidade':
        lotes = lotes.order_by('-quantidade_atual')
    elif ordenacao == 'quantidade':
        lotes = lotes.order_by('quantidade_atual')
    elif ordenacao == 'validade':
        lotes = lotes.order_by(F('data_validade').asc(nulls_last=True))
    elif ordenacao == '-valor':
        lotes = lotes.order_by('-valor_lote')
    else:
        lotes = lotes.order_by('produto__nome')

    total_itens = lotes.aggregate(soma=Sum('quantidade_atual'))['soma'] or 0
    valor_total_estoque = lotes.aggregate(soma=Sum('valor_lote'))['soma'] or Decimal('0.00')

    total_lotes = lotes.count()
    lotes_vencidos_total = lotes.filter(data_validade__isnull=False, data_validade__lt=hoje).count()
    lotes_vencendo_30d = lotes.filter(data_validade__isnull=False, data_validade__gte=hoje, data_validade__lte=hoje + timedelta(days=30)).count()

    categorias = Categoria.objects.filter(empresa=empresa).order_by('nome')

    return render(request, 'estoque/relatorio_saldo.html', {
        'lotes': lotes,
        'total_itens': total_itens,
        'valor_total_estoque': valor_total_estoque,
        'total_lotes': total_lotes,
        'lotes_vencidos_total': lotes_vencidos_total,
        'lotes_vencendo_30d': lotes_vencendo_30d,
        'categorias': categorias,
        'q': q,
        'categoria_selecionada': categoria_id,
        'validade_selecionada': validade,
        'ordenacao': ordenacao,
        'data_atual': timezone.now(),
        'hoje': hoje,
        'empresa': empresa 
    })

@login_required
def excluir_entrada(request, pk):
    try:
        # 1. Trava de Segurança
        if not hasattr(request.user, 'userprofile') or not request.user.userprofile.e_dono:
            messages.error(request, "Acesso negado. Apenas o administrador pode excluir registros.")
            return redirect('dashboard')

        empresa = get_empresa_usuario(request.user)
        
        # 2. A CORREÇÃO ESTÁ AQUI: produto__empresa em vez de empresa
        lote = get_object_or_404(Lote, pk=pk, produto__empresa=empresa)
        
        if request.method == 'POST':
            nome_produto = lote.produto.nome
            lote.delete()
            
            messages.success(request, f"A entrada do produto '{nome_produto}' foi excluída permanentemente.")
            url_anterior = request.META.get('HTTP_REFERER', 'dashboard')
            return redirect(url_anterior)

    except ProtectedError:
        url_anterior = request.META.get('HTTP_REFERER', 'dashboard')
        messages.error(request, "Bloqueado: Você não pode excluir este lote porque existem saídas ou empréstimos vinculados a ele.")
        return redirect(url_anterior)
        
    except Exception as e:
        url_anterior = request.META.get('HTTP_REFERER', 'dashboard')
        messages.error(request, f"Erro técnico ao excluir: {str(e)}")
        return redirect(url_anterior)
        
    return redirect('dashboard')

@login_required
@transaction.atomic
def excluir_saida(request, pk):
    try:
        if not (request.user.is_superuser or (hasattr(request.user, 'userprofile') and request.user.userprofile.e_dono)):
            messages.error(request, "Acesso negado. Apenas o administrador ou o dono podem excluir registros.")
            return redirect('dashboard')

        empresa = get_empresa_usuario(request.user)
        saida = get_object_or_404(SaidaEstoque, pk=pk, produto__empresa=empresa)

        # --- BLOQUEIO DE SEGURANÇA: VENDAS COMERCIAIS ---
        item_venda = saida.itens_venda.first() if hasattr(saida, 'itens_venda') else None
        codigo_venda = None
        if item_venda and item_venda.venda:
            codigo_venda = item_venda.venda.codigo_venda
        elif saida.codigo_grupo and saida.codigo_grupo.startswith('VD-'):
            codigo_venda = saida.codigo_grupo

        if codigo_venda:
            messages.error(
                request,
                f"Bloqueio de Segurança: Esta baixa de estoque pertence à Venda comercial '{codigo_venda}'. "
                f"Para devolver os produtos ao estoque sem duplicar dados, cancele a venda diretamente pelo menu de Vendas."
            )
            url_anterior = request.META.get('HTTP_REFERER', 'lista_saidas')
            return redirect(url_anterior)
        
        if request.method == 'POST':
            nome_produto = saida.produto.nome
            qtd_devolver = saida.quantidade
            
            # --- DEVOLUÇÃO EXATA PARA O LOTE DE ORIGEM ---
            if saida.lote:
                saida.lote.quantidade_atual += qtd_devolver
                saida.lote.save()
                mensagem_lote = f"ao Lote {saida.lote.numero_lote}"
            else:
                # Fallback de segurança: Caso seja uma saída antiga (antes dessa atualização),
                # devolve para o lote mais recente para não perder o produto.
                lote_recente = Lote.objects.filter(produto=saida.produto).order_by('-data_entrada').first()
                if lote_recente:
                    lote_recente.quantidade_atual += qtd_devolver
                    lote_recente.save()
                    mensagem_lote = f"ao Lote {lote_recente.numero_lote} (Saída antiga sem vínculo)"
                else:
                    mensagem_lote = "(O produto ficou sem lote associado)"
            
            saida.delete()
            messages.success(request, f"A saída foi cancelada! {qtd_devolver}x '{nome_produto}' retornaram {mensagem_lote}.")
            
            url_anterior = request.META.get('HTTP_REFERER', 'dashboard')
            return redirect(url_anterior)

    except Exception as e:
        messages.error(request, f"Erro técnico ao excluir saída: {str(e)}")
        return redirect(request.META.get('HTTP_REFERER', 'dashboard'))

@login_required
def relatorio_movimentacoes(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')
    
    # 1. Captura os parâmetros do filtro
    data_inicio = request.GET.get('data_inicio', '').strip()
    data_fim = request.GET.get('data_fim', '').strip()
    tipo_filtro = request.GET.get('tipo', '').strip()
    q_produto = request.GET.get('q_produto', '').strip()
    
    movimentacoes = []

    # 2. Busca ENTRADAS
    if tipo_filtro in ['', 'ENTRADA']:
        lotes = Lote.objects.filter(produto__empresa=empresa).select_related('produto')
        if data_inicio: lotes = lotes.filter(data_entrada__date__gte=data_inicio)
        if data_fim: lotes = lotes.filter(data_entrada__date__lte=data_fim)
        if q_produto: lotes = lotes.filter(produto__nome__icontains=q_produto)
        
        for lote in lotes:
            movimentacoes.append({
                'data_evento': lote.data_entrada,
                'tipo_movimento': 'ENTRADA',
                'produto': lote.produto,
                'responsavel': lote.fornecedor or 'Sistema',
                'quantidade_inicial': lote.quantidade_inicial,
                'numero_lote': lote.numero_lote,
                'detalhe': f"Lote: {lote.numero_lote}" + (f" | Fornecedor: {lote.fornecedor}" if lote.fornecedor else "")
            })

    # 3. Busca SAÍDAS
    if tipo_filtro in ['', 'SAIDA']:
        saidas = SaidaEstoque.objects.filter(produto__empresa=empresa).select_related('produto', 'usuario')
        if data_inicio: saidas = saidas.filter(data__date__gte=data_inicio)
        if data_fim: saidas = saidas.filter(data__date__lte=data_fim)
        if q_produto: saidas = saidas.filter(produto__nome__icontains=q_produto)
        
        for saida in saidas:
            movimentacoes.append({
                'data_evento': saida.data,
                'tipo_movimento': 'SAIDA',
                'produto': saida.produto,
                'responsavel': saida.usuario.get_full_name() if saida.usuario and saida.usuario.get_full_name() else (saida.usuario.username if saida.usuario else 'Sistema'),
                'quantidade': saida.quantidade,
                'motivo': saida.motivo,
                'valor_venda': saida.valor_venda,
                'detalhe': f"Motivo: {saida.motivo or 'Saída de Estoque'}"
            })

    # 4. Busca EMPRÉSTIMOS
    if tipo_filtro in ['', 'EMPRESTIMO']:
        emprestimos = Emprestimo.objects.filter(produto__empresa=empresa).select_related('produto', 'responsavel_saida')
        if data_inicio: emprestimos = emprestimos.filter(data_saida__date__gte=data_inicio)
        if data_fim: emprestimos = emprestimos.filter(data_saida__date__lte=data_fim)
        if q_produto: emprestimos = emprestimos.filter(produto__nome__icontains=q_produto)
        
        for emp in emprestimos:
            movimentacoes.append({
                'data_evento': emp.data_saida,
                'tipo_movimento': 'EMPRESTIMO',
                'produto': emp.produto,
                'responsavel': emp.responsavel_saida.get_full_name() if emp.responsavel_saida and emp.responsavel_saida.get_full_name() else (emp.responsavel_saida.username if emp.responsavel_saida else 'Sistema'),
                'quantidade': emp.quantidade,
                'solicitante': emp.solicitante,
                'detalhe': f"Solicitante: {emp.solicitante}" + (" | Devolvido: Sim" if emp.devolvido else " | Em Aberto")
            })

    # 5. Ordena TUDO misturado pela data (Mais recente no topo)
    movimentacoes.sort(key=lambda x: x['data_evento'], reverse=True)

    # Totais agregados
    total_entradas_qtd = sum((m.get('quantidade_inicial', 0) for m in movimentacoes if m['tipo_movimento'] == 'ENTRADA'), 0)
    total_saidas_qtd = sum((m.get('quantidade', 0) for m in movimentacoes if m['tipo_movimento'] == 'SAIDA'), 0)
    total_emprestimos_qtd = sum((m.get('quantidade', 0) for m in movimentacoes if m['tipo_movimento'] == 'EMPRESTIMO'), 0)

    return render(request, 'estoque/relatorio_movimentacoes.html', {
        'movimentacoes': movimentacoes,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'tipo_filtro': tipo_filtro,
        'q_produto': q_produto,
        'total_registros': len(movimentacoes),
        'total_movimentacoes': len(movimentacoes),
        'total_entradas_qtd': total_entradas_qtd,
        'total_entradas': total_entradas_qtd,
        'total_saidas_qtd': total_saidas_qtd,
        'total_saidas': total_saidas_qtd,
        'total_emprestimos_qtd': total_emprestimos_qtd,
        'total_emprestimos': total_emprestimos_qtd,
        'empresa': empresa,
        'data_atual': timezone.now()
    })

# -> MÓDULO DE BACKUPS
import io
import os
import tempfile
from django.db import connection
from django.core.management import call_command
from django.http import HttpResponse, FileResponse, Http404

TABELAS_EXCLUIDAS_BACKUP = [
    'contenttypes', 
    'auth.Permission', 
    'sessions.Session', 
    'axes.AccessAttempt', 
    'axes.AccessLog'
]

def _is_serverless():
    """Detecta se o sistema está rodando em um ambiente serverless (ex: Vercel)."""
    return bool(os.environ.get('VERCEL'))

@login_required
def painel_backups(request):
    
    if not request.user.is_superuser:
        messages.error(request, "Acesso restrito ao administrador do sistema.")
        return redirect('dashboard')

    # No ambiente serverless o disco é somente-leitura — não há lista de arquivos.
    if _is_serverless():
        return render(request, 'estoque/painel_backups.html', {
            'arquivos': [],
            'modo_serverless': True,
        })

    pasta_backups = os.path.join(settings.BASE_DIR, 'backups')
    try:
        os.makedirs(pasta_backups, exist_ok=True)
    except OSError:
        pass

    # Lista todos os arquivos .json na pasta
    arquivos = []
    if os.path.exists(pasta_backups):
        for filename in os.listdir(pasta_backups):
            if filename.endswith('.json'):
                filepath = os.path.join(pasta_backups, filename)
                tamanho_mb = os.path.getsize(filepath) / (1024 * 1024)
                data_modificacao = datetime.fromtimestamp(os.path.getmtime(filepath))
                arquivos.append({
                    'nome': filename,
                    'tamanho': f"{tamanho_mb:.2f} MB",
                    'data': data_modificacao
                })
    
    # Ordena do mais recente para o mais antigo
    arquivos.sort(key=lambda x: x['data'], reverse=True)

    return render(request, 'estoque/painel_backups.html', {'arquivos': arquivos, 'modo_serverless': False})

@login_required
def criar_backup(request):
    if not request.user.is_superuser:
        messages.error(request, "Acesso restrito ao administrador do sistema.")
        return redirect('dashboard')

    # [SEGURANÇA] Apenas aceita POST para evitar disparo acidental via link GET
    if request.method != 'POST':
        return redirect('painel_backups')

    data_atual = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    nome_arquivo = f"backup_jgtech_{data_atual}.json"

    # ------------------------------------------------------------------
    # MODO SERVERLESS (ex: Vercel): gera o backup em memória e entrega
    # diretamente como download, sem tentar gravar nada no disco.
    # ------------------------------------------------------------------
    if _is_serverless():
        try:
            buffer = io.StringIO()
            call_command('dumpdata', exclude=TABELAS_EXCLUIDAS_BACKUP, format='json', indent=4, stdout=buffer)
            conteudo = buffer.getvalue()
            response = HttpResponse(conteudo, content_type='application/json')
            response['Content-Disposition'] = f'attachment; filename="{nome_arquivo}"'
            return response
        except Exception as e:
            messages.error(request, f"Erro ao gerar backup: {str(e)}")
            return redirect('painel_backups')

    # ------------------------------------------------------------------
    # MODO LOCAL (ex: servidor Portainer/Docker): salva no disco como antes.
    # ------------------------------------------------------------------
    pasta_backups = os.path.join(settings.BASE_DIR, 'backups')
    caminho_arquivo = os.path.join(pasta_backups, nome_arquivo)

    try:
        os.makedirs(pasta_backups, exist_ok=True)
        # Extrai os dados do banco excluindo tabelas transitórias que causam conflito
        with open(caminho_arquivo, 'w', encoding='utf-8') as f:
            call_command('dumpdata', exclude=TABELAS_EXCLUIDAS_BACKUP, format='json', indent=4, stdout=f)
        
        messages.success(request, f"Backup '{nome_arquivo}' criado com sucesso!")
    except OSError as e:
        messages.error(request, f"Erro ao gravar arquivo no disco: {str(e)}")
    except Exception as e:
        messages.error(request, f"Erro ao criar backup: {str(e)}")

    return redirect('painel_backups')

@login_required
def baixar_backup(request, filename):
    if not request.user.is_superuser:
        messages.error(request, "Acesso restrito ao administrador do sistema.")
        return redirect('dashboard')

    # [SEGURANÇA C1] Sanitização de Path Traversal: resolve o caminho real e
    # garante que o arquivo está estritamente dentro da pasta de backups.
    pasta_backups = os.path.realpath(os.path.join(settings.BASE_DIR, 'backups'))
    filepath = os.path.realpath(os.path.join(pasta_backups, filename))

    if not filepath.startswith(pasta_backups + os.sep):
        raise Http404("Arquivo inválido ou acesso negado.")

    if os.path.exists(filepath):
        response = FileResponse(open(filepath, 'rb'), as_attachment=True, filename=os.path.basename(filepath))
        return response
    else:
        raise Http404("Arquivo de backup não encontrado.")

@login_required
def excluir_backup(request, filename):
    if request.method == 'POST' and request.user.is_superuser:
        # [SEGURANÇA C1] Sanitização de Path Traversal
        pasta_backups = os.path.realpath(os.path.join(settings.BASE_DIR, 'backups'))
        filepath = os.path.realpath(os.path.join(pasta_backups, filename))

        if not filepath.startswith(pasta_backups + os.sep):
            raise Http404("Arquivo inválido ou acesso negado.")

        if os.path.exists(filepath):
            os.remove(filepath)
            messages.success(request, f"Backup '{os.path.basename(filepath)}' excluído permanentemente.")
    return redirect('painel_backups')

@login_required
def restaurar_backup(request, filename):
    if request.method == 'POST' and request.user.is_superuser:
        # [SEGURANÇA C1] Sanitização de Path Traversal
        pasta_backups = os.path.realpath(os.path.join(settings.BASE_DIR, 'backups'))
        filepath = os.path.realpath(os.path.join(pasta_backups, filename))

        if not filepath.startswith(pasta_backups + os.sep):
            raise Http404("Arquivo inválido ou acesso negado.")

        if os.path.exists(filepath):
            try:
                # Injeta os dados do arquivo de volta no banco
                call_command('loaddata', filepath)
                if connection.vendor == 'postgresql':
                    try:
                        from django.core.management.color import no_style
                        from django.apps import apps
                        app_config = apps.get_app_config('estoque')
                        sequence_sql = connection.ops.sequence_reset_sql(no_style(), app_config.get_models())
                        with connection.cursor() as cursor:
                            for sql in sequence_sql:
                                cursor.execute(sql)
                    except Exception as seq_err:
                        logger.warning(f"Aviso ao sincronizar sequências do PostgreSQL após restore: {seq_err}")
                messages.success(request, f"O sistema foi restaurado com sucesso usando o arquivo '{os.path.basename(filepath)}'.")
            except Exception as e:
                messages.error(request, f"Erro crítico ao restaurar banco de dados: {str(e)}")
        
    return redirect('painel_backups')

@login_required
def restaurar_backup_upload(request):
    """
    Restaura o banco de dados a partir de um arquivo .json enviado diretamente
    do computador do superadministrador. Funciona tanto em Docker/Local quanto
    no ambiente Serverless da Vercel (utilizando /tmp como armazenamento efêmero).
    """
    if not request.user.is_superuser:
        messages.error(request, "Acesso restrito ao administrador do sistema.")
        return redirect('dashboard')

    if request.method != 'POST':
        return redirect('painel_backups')

    arquivo = request.FILES.get('arquivo_backup')
    if not arquivo:
        messages.error(request, "Nenhum arquivo de backup foi selecionado.")
        return redirect('painel_backups')

    nome_original = arquivo.name or ''
    if not nome_original.lower().endswith('.json'):
        messages.error(request, "Formato inválido. Por favor, envie um arquivo de backup com extensão .json.")
        return redirect('painel_backups')

    limite_mb = 50
    if arquivo.size > limite_mb * 1024 * 1024:
        messages.error(request, f"Arquivo muito grande. O limite máximo permitido para restauração é de {limite_mb} MB.")
        return redirect('painel_backups')

    temp_dir = '/tmp' if _is_serverless() else None
    temp_path = None

    try:
        conteudo_bytes = arquivo.read()
        try:
            dados = json.loads(conteudo_bytes.decode('utf-8'))
            if not isinstance(dados, list):
                messages.error(request, "O arquivo enviado não possui o formato de dados válido do sistema (lista de registros).")
                return redirect('painel_backups')
        except (json.JSONDecodeError, UnicodeDecodeError) as json_err:
            messages.error(request, f"O arquivo de backup está corrompido ou em formato inválido: {str(json_err)}")
            return redirect('painel_backups')

        with tempfile.NamedTemporaryFile(suffix='.json', delete=False, dir=temp_dir, mode='wb') as tmp:
            tmp.write(conteudo_bytes)
            temp_path = tmp.name

        # Injeta os dados do arquivo temporário no banco de dados
        call_command('loaddata', temp_path)

        # Sincronização de sequências (PostgreSQL) para evitar colisão de IDs após o restore
        if connection.vendor == 'postgresql':
            try:
                from django.core.management.color import no_style
                from django.apps import apps
                app_config = apps.get_app_config('estoque')
                sequence_sql = connection.ops.sequence_reset_sql(no_style(), app_config.get_models())
                with connection.cursor() as cursor:
                    for sql in sequence_sql:
                        cursor.execute(sql)
            except Exception as seq_err:
                logger.warning(f"Aviso ao sincronizar sequências do PostgreSQL após restore: {seq_err}")

        total_objetos = len(dados) if isinstance(dados, list) else 0
        messages.success(
            request, 
            f"Backup '{nome_original}' restaurado com sucesso! ({total_objetos} registros carregados no banco de dados)."
        )
    except Exception as e:
        logger.error(f"Erro crítico ao restaurar backup via upload: {str(e)}", exc_info=True)
        messages.error(request, f"Erro crítico ao restaurar banco de dados: {str(e)}")
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass

    return redirect('painel_backups')


# =============================================================================
# TABELA DE PREÇOS DE VENDA & HISTÓRICO
# =============================================================================

@login_required
@requer_modulo('modulo_vendas_pdv')
def tabela_precos(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('dashboard')

    query = request.GET.get('q', '').strip()
    categoria_id = request.GET.get('categoria', '')

    # APENAS itens que estão com a opção de venda marcada
    produtos = Produto.objects.filter(
        empresa=empresa, 
        ativo=True, 
        disponivel_venda=True
    ).select_related('categoria', 'localizacao').prefetch_related('lotes')

    if query:
        produtos = produtos.filter(
            Q(nome__icontains=query) | Q(sku__icontains=query) | Q(ean__icontains=query)
        )
    if categoria_id:
        produtos = produtos.filter(categoria_id=categoria_id)

    categorias = Categoria.objects.filter(empresa=empresa).order_by('nome')

    total_para_venda = Produto.objects.filter(empresa=empresa, ativo=True, disponivel_venda=True).count()
    total_geral = Produto.objects.filter(empresa=empresa, ativo=True).count()
    total_sem_venda = total_geral - total_para_venda

    # Produtos que ainda não estão marcados para venda (para o botão/modal "Adicionar à Tabela")
    produtos_insumo = Produto.objects.filter(empresa=empresa, ativo=True, disponivel_venda=False).order_by('nome')

    paginator = Paginator(produtos.order_by('nome'), 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(request, 'estoque/tabela_precos.html', {
        'page_obj': page_obj,
        'query': query,
        'categoria_selecionada': int(categoria_id) if categoria_id else None,
        'categorias': categorias,
        'total_para_venda': total_para_venda,
        'total_sem_venda': total_sem_venda,
        'total_geral': total_geral,
        'produtos_insumo': produtos_insumo,
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def atualizar_preco_produto_api(request, pk):
    """API para atualização rápida de preço e status de venda a partir da tabela de preços"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método não permitido.'}, status=405)

    empresa = get_empresa_usuario(request.user)
    produto = get_object_or_404(Produto, pk=pk, empresa=empresa)

    try:
        novo_preco_raw = request.POST.get('preco_venda', '').replace(',', '.').strip()
        novo_preco = Decimal(novo_preco_raw) if novo_preco_raw else Decimal('0.00')
        if novo_preco < 0:
            return JsonResponse({'status': 'error', 'message': 'O preço de venda não pode ser negativo.'}, status=400)

        disponivel_venda = request.POST.get('disponivel_venda') in ['true', '1', 'on', True]
        motivo = request.POST.get('motivo', '').strip() or 'Ajuste rápido na tabela de preços'

        preco_anterior = produto.preco_venda
        disponivel_anterior = produto.disponivel_venda

        produto.preco_venda = novo_preco
        produto.disponivel_venda = disponivel_venda
        produto.save(update_fields=['preco_venda', 'disponivel_venda'])

        if novo_preco != preco_anterior or disponivel_anterior != disponivel_venda:
            HistoricoPreco.objects.create(
                empresa=empresa,
                produto=produto,
                preco_anterior=preco_anterior or Decimal('0.00'),
                preco_novo=novo_preco,
                usuario=request.user,
                motivo=motivo
            )

        return JsonResponse({
            'status': 'success',
            'message': f'Preço do produto "{produto.nome}" atualizado com sucesso!',
            'preco_venda': f"{produto.preco_venda:.2f}",
            'disponivel_venda': produto.disponivel_venda,
            'margem_lucro': f"{produto.margem_lucro:.1f}",
            'markup': f"{produto.markup:.1f}",
            'lucro_unitario': f"{produto.lucro_unitario:.2f}"
        })
    except (ValueError, TypeError) as e:
        return JsonResponse({'status': 'error', 'message': 'Valor de preço inválido.'}, status=400)


@login_required
@requer_modulo('modulo_vendas_pdv')
def api_historico_precos(request, pk):
    """Retorna os registros de alterações de preços de um determinado produto"""
    empresa = get_empresa_usuario(request.user)
    produto = get_object_or_404(Produto, pk=pk, empresa=empresa)
    historico = produto.historico_precos.select_related('usuario').order_by('-data_alteracao')[:50]

    dados = [
        {
            'id': h.id,
            'preco_anterior': f"{h.preco_anterior:.2f}",
            'preco_novo': f"{h.preco_novo:.2f}",
            'usuario': h.usuario.get_full_name() or h.usuario.username if h.usuario else "Sistema",
            'data': h.data_alteracao.strftime("%d/%m/%Y %H:%M"),
            'motivo': h.motivo or "Ajuste de preço"
        }
        for h in historico
    ]

    return JsonResponse({
        'status': 'success',
        'produto': {
            'id': produto.id,
            'nome': produto.nome,
            'preco_atual': f"{produto.preco_venda:.2f}",
            'custo_medio': f"{produto.preco_medio:.2f}",
            'disponivel_venda': produto.disponivel_venda
        },
        'historico': dados
    })


@login_required
@requer_modulo('modulo_simulador_precos')
def simulador_preco(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('dashboard')
    
    produtos = Produto.objects.filter(empresa=empresa).order_by('nome')
    aliquotas = AliquotaImposto.objects.filter(empresa=empresa).order_by('nome')
    form_aliquota = AliquotaImpostoForm()
    
    return render(request, 'estoque/simulador_preco.html', {
        'produtos': produtos,
        'aliquotas': aliquotas,
        'form_aliquota': form_aliquota
    })


@login_required
@requer_modulo('modulo_simulador_precos')
def criar_aliquota_api(request):
    if request.method == 'POST':
        empresa = get_empresa_usuario(request.user)
        if not empresa:
            return JsonResponse({'status': 'error', 'message': 'Empresa não encontrada.'}, status=400)
            
        form = AliquotaImpostoForm(request.POST)
        if form.is_valid():
            aliquota = form.save(commit=False)
            aliquota.empresa = empresa
            aliquota.save()
            return JsonResponse({
                'id': aliquota.id,
                'nome': aliquota.nome,
                'percentual': float(aliquota.percentual),
                'status': 'success'
            })
        else:
            errors = form.errors.as_json()
            return JsonResponse({'status': 'error', 'message': 'Dados inválidos.', 'errors': errors}, status=400)
            
    return JsonResponse({'status': 'error', 'message': 'Método inválido.'}, status=400)


@login_required
@requer_modulo('modulo_simulador_precos')
def api_produto_preco(request, pk):
    try:
        empresa = get_empresa_usuario(request.user)
        produto = Produto.objects.get(pk=pk, empresa=empresa)
        
        # Get last purchase price as helper parameter
        ultimo_lote = Lote.objects.filter(produto=produto, status='ATIVO').order_by('-data_entrada').first()
        preco_custo_lote = float(ultimo_lote.preco_compra) if ultimo_lote else 0.0
        qtd_ultimo_lote = ultimo_lote.quantidade_inicial if ultimo_lote else 0
        
        return JsonResponse({
            'id': produto.id,
            'nome': produto.nome,
            'preco_medio': float(produto.preco_medio),
            'preco_custo_lote': preco_custo_lote,
            'saldo_total': float(produto.saldo_total),
            'unidade': produto.get_unidade_display(),
            'qtd_ultimo_lote': qtd_ultimo_lote
        })
    except Produto.DoesNotExist:
        return JsonResponse({'error': 'Produto não encontrado'}, status=404)


@login_required
@requer_modulo('modulo_simulador_precos')
def lista_simulacoes(request):
    empresa = get_empresa_usuario(request.user)
    query = request.GET.get('q', '')
    
    simulacoes = SimulacaoPreco.objects.filter(empresa=empresa)
    if query:
        simulacoes = simulacoes.filter(produto__nome__icontains=query)
        
    simulacoes = simulacoes.select_related('produto').order_by('-data_criacao')
    
    # Paginação (15 itens por página)
    paginator = Paginator(simulacoes, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'estoque/lista_simulacoes.html', {
        'page_obj': page_obj,
        'query': query
    })


@login_required
@requer_modulo('modulo_simulador_precos')
def salvar_simulacao_api(request):
    if request.method == 'POST':
        empresa = get_empresa_usuario(request.user)
        if not empresa:
            return JsonResponse({'status': 'error', 'message': 'Empresa não encontrada.'}, status=400)

        try:
            data = json.loads(request.body)
            produto_id = data.get('produto_id')
            if not produto_id:
                return JsonResponse({'status': 'error', 'message': 'Selecione um produto.'}, status=400)

            produto = get_object_or_404(Produto, id=produto_id, empresa=empresa)

            # [SEGURANÇA B4] Conversão segura de valores numéricos.
            # Evita que strings malformadas causem exceções com detalhes técnicos expostos.
            def _parse_decimal(val, default=0):
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return default

            def _parse_optional_decimal(val):
                if val is None or val == '':
                    return None
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return None

            simulacao = SimulacaoPreco.objects.create(
                empresa=empresa,
                produto=produto,
                preco_custo=_parse_decimal(data.get('preco_custo')),
                quantidade_estoque=_parse_decimal(data.get('quantidade_estoque')),
                preco_custo_futuro=_parse_optional_decimal(data.get('preco_custo_futuro')),
                quantidade_futura=_parse_optional_decimal(data.get('quantidade_futura')),
                frete_valor=_parse_decimal(data.get('frete_valor')),
                tipo_frete=data.get('tipo_frete', 'valor'),
                outros_valor=_parse_decimal(data.get('outros_valor')),
                tipo_outros=data.get('tipo_outros', 'valor'),
                aliquota_nome=data.get('aliquota_nome', 'Sem Imposto'),
                aliquota_percentual=_parse_decimal(data.get('aliquota_percentual')),
                margem_desejada=_parse_decimal(data.get('margem_desejada')),
                metodo=data.get('metodo', 'inside'),
                preco_sugerido=_parse_decimal(data.get('preco_sugerido')),
                preco_praticado=_parse_decimal(data.get('preco_praticado')),
                lucro_liquido=_parse_decimal(data.get('lucro_liquido')),
                margem_realizada=_parse_decimal(data.get('margem_realizada')),
            )

            return JsonResponse({'status': 'success', 'message': 'Simulação salva com sucesso!', 'id': simulacao.id})
        except json.JSONDecodeError:
            return JsonResponse({'status': 'error', 'message': 'Payload JSON inválido.'}, status=400)
        except Exception:
            return JsonResponse({'status': 'error', 'message': 'Erro interno ao salvar a simulação.'}, status=500)

    return JsonResponse({'status': 'error', 'message': 'Método inválido.'}, status=400)


@login_required
@requer_modulo('modulo_simulador_precos')
def excluir_simulacao(request, pk):
    empresa = get_empresa_usuario(request.user)
    simulacao = get_object_or_404(SimulacaoPreco, pk=pk, empresa=empresa)
    if request.method == 'POST':
        nome_produto = simulacao.produto.nome
        simulacao.delete()
        messages.success(request, f"Simulação do produto '{nome_produto}' excluída.")
    return redirect('lista_simulacoes')


@login_required
@requer_modulo('modulo_simulador_precos')
def excluir_aliquota_api(request, pk):
    if request.method == 'POST':
        empresa = get_empresa_usuario(request.user)
        if not empresa:
            return JsonResponse({'status': 'error', 'message': 'Empresa não encontrada.'}, status=400)
        
        aliquota = get_object_or_404(AliquotaImposto, pk=pk, empresa=empresa)
        nome_aliquota = aliquota.nome
        aliquota.delete()
        return JsonResponse({'status': 'success', 'message': f"Alíquota '{nome_aliquota}' excluída com sucesso!"})
        
    return JsonResponse({'status': 'error', 'message': 'Método inválido.'}, status=400)


@login_required
@requer_modulo('modulo_simulador_precos')
def simulador_pdf(request):
    empresa = get_empresa_usuario(request.user)
    
    # 1. Recuperar parâmetros
    produto_id = request.GET.get('produto_id')
    preco_custo = float(request.GET.get('preco_custo', 0) or 0)
    quantidade_estoque = float(request.GET.get('quantidade_estoque', 0) or 0)
    
    preco_custo_futuro = request.GET.get('preco_custo_futuro')
    preco_custo_futuro = float(preco_custo_futuro) if (preco_custo_futuro and preco_custo_futuro != '') else None
    
    quantidade_futura = request.GET.get('quantidade_futura')
    quantidade_futura = float(quantidade_futura) if (quantidade_futura and quantidade_futura != '') else None
    
    frete_valor = float(request.GET.get('frete_valor', 0) or 0)
    tipo_frete = request.GET.get('tipo_frete', 'valor')
    outros_valor = float(request.GET.get('outros_valor', 0) or 0)
    tipo_outros = request.GET.get('tipo_outros', 'valor')
    
    aliquotas_ids = request.GET.get('aliquotas_ids', '')
    aliquota_id = request.GET.get('aliquota_id', '')
    margem_desejada = float(request.GET.get('margem_desejada', 0) or 0)
    metodo = request.GET.get('metodo', 'inside')
    preco_praticado = float(request.GET.get('preco_praticado', 0) or 0)

    # 2. Buscar Produto
    produto = get_object_or_404(Produto, id=produto_id, empresa=empresa) if produto_id else None

    # 3. Cálculos da Simulação (Python)
    # Custo ponderado
    custo_base = preco_custo
    qtd_total_lote = quantidade_estoque
    is_compra_futura = False
    if preco_custo_futuro and quantidade_futura and quantidade_futura > 0:
        qtd_total_lote = quantidade_estoque + quantidade_futura
        if qtd_total_lote > 0:
            custo_base = ((preco_custo * quantidade_estoque) + (preco_custo_futuro * quantidade_futura)) / qtd_total_lote
            is_compra_futura = True
            
    # Rateio Frete
    frete_unit = 0.0
    if tipo_frete == 'valor':
        frete_unit = frete_valor
    elif tipo_frete == 'percentual':
        frete_unit = custo_base * (frete_valor / 100.0)
    elif tipo_frete == 'total':
        frete_unit = frete_valor / (qtd_total_lote if qtd_total_lote > 0 else 1.0)

    # Rateio Outros
    outros_unit = 0.0
    if tipo_outros == 'valor':
        outros_unit = outros_valor
    elif tipo_outros == 'percentual':
        outros_unit = custo_base * (outros_valor / 100.0)
    elif tipo_outros == 'total':
        outros_unit = outros_valor / (qtd_total_lote if qtd_total_lote > 0 else 1.0)

    custo_efetivo = custo_base + frete_unit + outros_unit

    # Alíquotas de imposto (suporte a múltiplos impostos)
    imposto_pct = 0.0
    aliquota_nome = "Sem Impostos"
    aliquotas_detalhe = []

    if aliquotas_ids:
        ids_list = [int(i.strip()) for i in aliquotas_ids.split(',') if i.strip().isdigit()]
        if ids_list:
            aliqs = AliquotaImposto.objects.filter(id__in=ids_list, empresa=empresa)
            nomes_list = []
            for a in aliqs:
                p = float(a.percentual)
                imposto_pct += p
                nomes_list.append(f"{a.nome} ({p:.2f}%)")
                aliquotas_detalhe.append({
                    'nome': a.nome,
                    'percentual': p,
                    'valor': round(preco_praticado * (p / 100.0), 2) if preco_praticado > 0 else 0.0
                })
            if nomes_list:
                aliquota_nome = " + ".join(nomes_list)
    elif aliquota_id and aliquota_id != '0':
        aliq = AliquotaImposto.objects.filter(id=aliquota_id, empresa=empresa).first()
        if aliq:
            p = float(aliq.percentual)
            imposto_pct = p
            aliquota_nome = f"{aliq.nome} ({p:.2f}%)"
            aliquotas_detalhe.append({
                'nome': aliq.nome,
                'percentual': p,
                'valor': round(preco_praticado * (p / 100.0), 2) if preco_praticado > 0 else 0.0
            })
    else:
        try:
            param_pct = float(request.GET.get('aliquota_percentual', 0) or 0)
            if param_pct > 0:
                imposto_pct = param_pct
                aliquota_nome = request.GET.get('aliquota_nome', f'Impostos ({param_pct:.2f}%)')
        except ValueError:
            pass

    # Preço Sugerido
    preco_sugerido = 0.0
    if metodo == 'inside':
        divisor = (100.0 - (imposto_pct + margem_desejada)) / 100.0
        if divisor > 0:
            preco_sugerido = custo_efetivo / divisor
    else:
        divisor_venda = (100.0 - imposto_pct) / 100.0
        if divisor_venda > 0:
            preco_sugerido = (custo_efetivo * (1.0 + margem_desejada / 100.0)) / divisor_venda
    preco_sugerido = round(preco_sugerido, 2)

    # Preço praticado cálculos
    divisor_imposto = (100.0 - imposto_pct) / 100.0
    valor_produto_sem_imposto = 0.0
    valor_imposto = 0.0
    if divisor_imposto == 0:
        valor_imposto = preco_praticado
    else:
        valor_produto_sem_imposto = round(preco_praticado * divisor_imposto, 2)
        valor_imposto = round(preco_praticado - valor_produto_sem_imposto, 2)

    lucro_liquido = round(valor_produto_sem_imposto - custo_efetivo, 2)
    margem_realizada = (lucro_liquido / preco_praticado * 100.0) if preco_praticado > 0 else 0.0
    markup_realizado = (lucro_liquido / custo_efetivo * 100.0) if custo_efetivo > 0 else 0.0
    
    # Prospecção de lucro total do lote
    lucro_total_lote = lucro_liquido * qtd_total_lote
    
    # Ponto de Equilíbrio
    preco_minimo = (custo_efetivo / divisor_imposto) if divisor_imposto > 0 else 0.0
    preco_minimo = round(preco_minimo, 2)

    return render(request, 'estoque/simulador_pdf.html', {
        'empresa': empresa,
        'produto': produto,
        'preco_custo': preco_custo,
        'quantidade_estoque': quantidade_estoque,
        'preco_custo_futuro': preco_custo_futuro,
        'quantidade_futura': quantidade_futura,
        'frete_valor': frete_valor,
        'tipo_frete': tipo_frete,
        'outros_valor': outros_valor,
        'tipo_outros': tipo_outros,
        'aliquota_nome': aliquota_nome,
        'aliquota_percentual': imposto_pct,
        'aliquotas_detalhe': aliquotas_detalhe,
        'margem_desejada': margem_desejada,
        'metodo': metodo,
        'custo_base': custo_base,
        'frete_unit': frete_unit,
        'outros_unit': outros_unit,
        'custo_efetivo': custo_efetivo,
        'preco_sugerido': preco_sugerido,
        'preco_praticado': preco_praticado,
        'valor_imposto': valor_imposto,
        'lucro_liquido': lucro_liquido,
        'margem_realizada': margem_realizada,
        'markup_realizado': markup_realizado,
        'lucro_total_lote': lucro_total_lote,
        'qtd_total_lote': qtd_total_lote,
        'preco_minimo': preco_minimo,
        'data_emissao': timezone.now()
    })


@login_required
@requer_modulo('modulo_simulador_precos')
def lista_simulacoes_pdf(request):
    empresa = get_empresa_usuario(request.user)
    query = request.GET.get('q', '')
    
    simulacoes = SimulacaoPreco.objects.filter(empresa=empresa)
    if query:
        simulacoes = simulacoes.filter(produto__nome__icontains=query)
        
    simulacoes = simulacoes.select_related('produto').order_by('-data_criacao')
    
    # Calcular estatísticas básicas para o resumo do relatório
    total_simulacoes = simulacoes.count()
    total_itens = sum(s.quantidade_total for s in simulacoes)
    
    margens = [float(s.margem_realizada) for s in simulacoes]
    media_margem = sum(margens) / len(margens) if margens else 0.0
    
    lucros = [float(s.lucro_liquido) for s in simulacoes]
    total_lucro_potencial = sum(lucros)
    
    lucros_lote = [s.lucro_total_lote for s in simulacoes]
    total_lucro_lote = sum(lucros_lote)
    
    return render(request, 'estoque/lista_simulacoes_pdf.html', {
        'empresa': empresa,
        'simulacoes': simulacoes,
        'query': query,
        'total_simulacoes': total_simulacoes,
        'total_itens': total_itens,
        'media_margem': media_margem,
        'total_lucro_potencial': total_lucro_potencial,
        'total_lucro_lote': total_lucro_lote,
        'data_emissao': timezone.now()
    })


# =============================================================================
# 14. MÓDULO COMERCIAL: CLIENTES, VENDAS E CREDIÁRIO
# =============================================================================

# -----------------------------------------------------------------------------
# 14.1 GESTÃO DE CLIENTES
# -----------------------------------------------------------------------------

@login_required
@requer_modulo('modulo_clientes_crediario')
def lista_clientes(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    clientes = Cliente.objects.filter(empresa=empresa)
    
    # Filtro de texto
    q = request.GET.get('q', '').strip()
    if q:
        clientes = clientes.filter(
            Q(nome__icontains=q) |
            Q(cpf_cnpj__icontains=q) |
            Q(telefone__icontains=q) |
            Q(cidade__icontains=q)
        )

    # Filtro de status
    filtro = request.GET.get('filtro', 'todos')
    hoje = timezone.now().date()
    if filtro == 'ativos':
        clientes = clientes.filter(ativo=True)
    elif filtro == 'inativos':
        clientes = clientes.filter(ativo=False)
    elif filtro == 'com_debito':
        clientes = clientes.filter(
            contas__status__in=['PENDENTE', 'ATRASADO']
        ).distinct()

    # Estatísticas
    total_cadastrados = Cliente.objects.filter(empresa=empresa).count()
    clientes_inadimplentes = Cliente.objects.filter(
        empresa=empresa,
        contas__status='PENDENTE',
        contas__data_vencimento__lt=hoje
    ).distinct().count()

    paginator = Paginator(clientes, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(request, 'estoque/lista_clientes.html', {
        'page_obj': page_obj,
        'q': q,
        'filtro': filtro,
        'total_cadastrados': total_cadastrados,
        'clientes_inadimplentes': clientes_inadimplentes,
    })


@login_required
@requer_modulo('modulo_clientes_crediario')
def criar_cliente(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    if request.method == 'POST':
        form = ClienteForm(request.POST)
        if form.is_valid():
            cliente = form.save(commit=False)
            cliente.empresa = empresa
            cliente.save()
            messages.success(request, f"Cliente '{cliente.nome}' cadastrado com sucesso!")
            return redirect('detalhe_cliente', pk=cliente.pk)
    else:
        form = ClienteForm()

    return render(request, 'estoque/form_cliente.html', {
        'form': form,
        'titulo': "Novo Cliente"
    })


@login_required
@requer_modulo('modulo_clientes_crediario')
def editar_cliente(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    cliente = get_object_or_404(Cliente, pk=pk, empresa=empresa)

    if request.method == 'POST':
        form = ClienteForm(request.POST, instance=cliente)
        if form.is_valid():
            form.save()
            messages.success(request, f"Cadastro de '{cliente.nome}' atualizado com sucesso!")
            return redirect('detalhe_cliente', pk=cliente.pk)
    else:
        form = ClienteForm(instance=cliente)

    return render(request, 'estoque/form_cliente.html', {
        'form': form,
        'cliente': cliente,
        'titulo': f"Editar Cliente: {cliente.nome}"
    })


@login_required
@requer_modulo('modulo_clientes_crediario')
def detalhe_cliente(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    cliente = get_object_or_404(Cliente, pk=pk, empresa=empresa)
    vendas = cliente.vendas.filter(empresa=empresa).order_by('-data_venda')[:15]
    contas = cliente.contas.filter(empresa=empresa).select_related('venda').order_by('data_vencimento')
    form_receber = ReceberPagamentoForm()

    return render(request, 'estoque/detalhe_cliente.html', {
        'cliente': cliente,
        'vendas': vendas,
        'contas': contas,
        'form_receber': form_receber,
    })


@login_required
@requer_modulo('modulo_clientes_crediario')
def relatorio_vendas_cliente_pdf(request, pk):
    """
    Gera o relatório analítico e consolidado de todo o histórico de vendas de um cliente
    específico, formatado para impressão ou exportação em PDF.
    Suporta o parâmetro 'apenas_pendentes=1' para filtrar exclusivamente vendas com
    dívidas em aberto (seja por crediário, adiantamentos incompletos ou cheques pendentes).
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    cliente = get_object_or_404(Cliente, pk=pk, empresa=empresa)
    apenas_pendentes = request.GET.get('apenas_pendentes', '').strip() in ['1', 'true', 'sim']

    # Busca todas as vendas do cliente pré-carregando relacionamentos para cálculo de saldo sem N+1 queries
    vendas_qs = cliente.vendas.filter(empresa=empresa).select_related('usuario').prefetch_related(
        'itens__produto', 'pagamentos', 'parcelas', 'cheques'
    ).order_by('-data_venda')
    vendas_todas = list(vendas_qs)

    total_historico_vendas = len(vendas_todas)
    total_divida_acumulada = sum((v.saldo_restante for v in vendas_todas if v.status != 'CANCELADA'), Decimal('0.00'))

    if apenas_pendentes:
        vendas = [v for v in vendas_todas if v.status != 'CANCELADA' and v.saldo_restante > Decimal('0.00')]
    else:
        vendas = vendas_todas

    total_vendas = len(vendas)
    vendas_concluidas = [v for v in vendas if v.status == 'CONCLUIDA']
    qtd_concluidas = len(vendas_concluidas)
    qtd_canceladas = len([v for v in vendas if v.status == 'CANCELADA'])

    faturamento_bruto = sum((v.valor_subtotal for v in vendas_concluidas), Decimal('0.00'))
    total_descontos = sum((v.desconto for v in vendas_concluidas), Decimal('0.00'))
    total_adicionais = sum((v.valor_adicional for v in vendas_concluidas), Decimal('0.00'))
    faturamento_liquido = sum((v.valor_total for v in vendas_concluidas), Decimal('0.00'))
    ticket_medio = (faturamento_liquido / qtd_concluidas) if qtd_concluidas > 0 else Decimal('0.00')

    total_itens = sum((sum(i.quantidade for i in v.itens.all()) for v in vendas_concluidas), 0)
    total_liquidado = sum((v.total_pago for v in vendas_concluidas), Decimal('0.00'))
    total_em_aberto = sum((v.saldo_restante for v in vendas_concluidas), Decimal('0.00'))

    # Meios de pagamento utilizados pelo cliente
    distribuicao_pagamentos = {}
    for fp_key, fp_label in Venda.FORMAS_PAGAMENTO:
        vendas_fp = [v for v in vendas_concluidas if v.forma_pagamento == fp_key]
        total_fp = sum((v.valor_total for v in vendas_fp), Decimal('0.00'))
        qtd_fp = len(vendas_fp)
        if qtd_fp > 0:
            perc = (float(total_fp) / float(faturamento_liquido) * 100) if faturamento_liquido > 0 else 0
            distribuicao_pagamentos[fp_key] = {
                'label': fp_label,
                'total': total_fp,
                'qtd': qtd_fp,
                'percentual': round(perc, 1)
            }

    # Top produtos mais comprados
    produtos_dict = {}
    for v in vendas_concluidas:
        for item in v.itens.all():
            nome = item.produto.nome if item.produto else (item.nome_produto or "Produto Excluído")
            if nome not in produtos_dict:
                produtos_dict[nome] = {'qtd_total': 0, 'valor_total': Decimal('0.00')}
            produtos_dict[nome]['qtd_total'] += item.quantidade
            produtos_dict[nome]['valor_total'] += item.subtotal

    top_produtos = sorted(
        [{'nome': k, 'produto__nome': k, 'nome_produto': k, 'qtd_total': v['qtd_total'], 'valor_total': v['valor_total']} for k, v in produtos_dict.items()],
        key=lambda x: x['qtd_total'],
        reverse=True
    )[:10]

    context = {
        'empresa': empresa,
        'cliente': cliente,
        'vendas': vendas,
        'apenas_pendentes': apenas_pendentes,
        'total_vendas': total_vendas,
        'total_historico_vendas': total_historico_vendas,
        'total_divida_acumulada': total_divida_acumulada,
        'qtd_concluidas': qtd_concluidas,
        'qtd_canceladas': qtd_canceladas,
        'faturamento_bruto': faturamento_bruto,
        'total_descontos': total_descontos,
        'total_adicionais': total_adicionais,
        'faturamento_liquido': faturamento_liquido,
        'ticket_medio': ticket_medio,
        'total_itens': total_itens,
        'total_liquidado': total_liquidado,
        'total_em_aberto': total_em_aberto,
        'distribuicao_pagamentos': distribuicao_pagamentos,
        'top_produtos': top_produtos,
        'data_emissao': timezone.now(),
        'usuario_emissor': request.user,
    }
    return render(request, 'estoque/relatorio_vendas_cliente_pdf.html', context)


@login_required
@requer_modulo('modulo_clientes_crediario')
def api_buscar_clientes(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return JsonResponse([], safe=False)

    q = request.GET.get('q', '').strip()
    clientes = Cliente.objects.filter(empresa=empresa, ativo=True)
    if q:
        clientes = clientes.filter(
            Q(nome__icontains=q) |
            Q(cpf_cnpj__icontains=q) |
            Q(telefone__icontains=q) |
            Q(email__icontains=q) |
            Q(cidade__icontains=q) |
            Q(endereco__icontains=q)
        )

    data = []
    for c in clientes[:50]:
        data.append({
            'id': c.id,
            'nome': c.nome,
            'cpf_cnpj': c.cpf_cnpj or '',
            'telefone': c.telefone or '',
            'email': c.email or '',
            'cidade': c.cidade or '',
            'endereco': c.endereco or '',
            'limite_credito': float(c.limite_credito or 0),
            'saldo_devedor': float(c.saldo_devedor),
            'limite_disponivel': float(c.limite_disponivel),
            'tem_debitos_vencidos': c.tem_debitos_vencidos,
        })

    return JsonResponse(data, safe=False)


@login_required
def api_buscar_produtos(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return JsonResponse([], safe=False)

    q = request.GET.get('q', '').strip()
    produtos = Produto.objects.filter(empresa=empresa, ativo=True).select_related('categoria', 'localizacao').annotate(
        qtd_real=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    ).order_by('nome')

    if q:
        produtos = produtos.filter(
            Q(nome__icontains=q) |
            Q(sku__icontains=q) |
            Q(ean__icontains=q) |
            Q(categoria__nome__icontains=q) |
            Q(localizacao__nome__icontains=q)
        ).distinct()

    data = []
    for p in produtos[:50]:
        data.append({
            'id': p.id,
            'nome': p.nome,
            'sku': p.sku or '',
            'ean': p.ean or '',
            'categoria': p.categoria.nome if p.categoria else '',
            'localizacao': p.localizacao.nome if p.localizacao else '',
            'unidade': p.unidade,
            'unidade_display': p.get_unidade_display(),
            'saldo': p.qtd_real,
            'preco_medio': float(p.preco_medio or 0),
        })

    return JsonResponse(data, safe=False)


# -----------------------------------------------------------------------------
# 14.2 TERMINAL DE VENDAS (PDV & CHECKOUT)
# -----------------------------------------------------------------------------

@login_required
@requer_modulo('modulo_vendas_pdv')
def registrar_venda(request):
    import uuid
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    error_message = None

    if request.method == 'POST':
        itens_json = request.POST.get('itens_json')
        forma_pagamento = request.POST.get('forma_pagamento', 'DINHEIRO')
        cliente_id = request.POST.get('cliente_id')
        desconto_str = request.POST.get('desconto', '0').replace(',', '.')
        valor_adicional_str = request.POST.get('valor_adicional', '0').replace(',', '.')
        descricao_adicional = request.POST.get('descricao_adicional', '').strip()
        observacoes = request.POST.get('observacoes', '').strip()
        # Conversão de Orçamento em Venda: id do orçamento de origem (opcional)
        orcamento_origem_raw = (request.POST.get('orcamento_id') or '').strip()

        # Parâmetros de Crediário
        num_parcelas = int(request.POST.get('num_parcelas', 1) or 1)
        primeiro_vencimento_str = request.POST.get('primeiro_vencimento')
        intervalo_dias = int(request.POST.get('intervalo_dias', 30) or 30)

        # Valores monetários em Decimal (mesma regra do orçamento: ROUND_HALF_UP, 2 casas)
        def _dec_pdv_extra(txt):
            try:
                v = Decimal(txt) if txt else Decimal('0')
            except (InvalidOperation, ValueError):
                return Decimal('0.00')
            if not v.is_finite() or v < 0:
                return Decimal('0.00')
            try:
                return v.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            except InvalidOperation:
                return Decimal('0.00')

        desconto = _dec_pdv_extra(desconto_str)
        valor_adicional = _dec_pdv_extra(valor_adicional_str)

        if valor_adicional > 0 and not descricao_adicional:
            descricao_adicional = "Frete / Acréscimo"

        if not itens_json:
            error_message = "Adicione ao menos um produto à venda antes de finalizar."
        else:
            try:
                itens = json.loads(itens_json)
                if not itens or not isinstance(itens, list):
                    raise ValueError("Lista de itens vazia ou inválida.")

                cliente = None
                if cliente_id:
                    cliente = Cliente.objects.filter(id=cliente_id, empresa=empresa).first()

                if forma_pagamento == 'CREDIARIO' and not cliente:
                    raise ValueError("Para realizar vendas no Crediário / A Prazo, é obrigatório selecionar um cliente cadastrado.")

                if forma_pagamento == 'CREDIARIO' and cliente and not cliente.ativo:
                    raise ValueError(f"O cliente '{cliente.nome}' está inativo no sistema.")

                # Processamento com transação atômica
                with transaction.atomic():
                    codigo_venda = f"VD-{timezone.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
                    
                    subtotal_geral = Decimal('0.00')
                    itens_para_criar = []

                    for idx, item in enumerate(itens, 1):
                        prod_id = item.get('produto_id')
                        qtd = int(item.get('quantidade', 0))
                        try:
                            preco_unit = Decimal(str(item.get('preco_unitario', 0)).strip().replace(',', '.'))
                            if not preco_unit.is_finite():
                                raise InvalidOperation
                        except (InvalidOperation, ValueError):
                            raise ValueError(f"Preço unitário inválido para o produto #{idx}.")
                        lote_id = item.get('lote_id')

                        if qtd <= 0:
                            raise ValueError(f"Quantidade inválida para o produto #{idx}.")
                        if preco_unit < 0:
                            raise ValueError(f"Preço unitário inválido para o produto #{idx}.")

                        if preco_unit > Decimal('9999999999'):
                            raise ValueError(f"Preço unitário inválido para o produto #{idx}.")
                        preco_unit = preco_unit.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)

                        # "Total do item" informado pelo vendedor (preço quebrado, ex.: dúzia 496 -> 240 un = 9.920,00):
                        # o total é a verdade; o unitário (4 casas) é só informativo.
                        total_bruto = item.get('total_item')
                        if total_bruto is None or str(total_bruto).strip() == '':
                            subtotal_item = (preco_unit * qtd).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                            preco_exato = preco_unit
                        else:
                            try:
                                total_informado = Decimal(str(total_bruto).strip().replace(',', '.'))
                                if not total_informado.is_finite() or total_informado < 0 or total_informado > Decimal('9999999999'):
                                    raise InvalidOperation
                            except (InvalidOperation, ValueError):
                                raise ValueError(f"Total inválido para o produto #{idx}.")
                            subtotal_item = total_informado.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                            preco_exato = subtotal_item / qtd
                            preco_unit = preco_exato.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
                        subtotal_geral += subtotal_item

                        produto = Produto.objects.select_for_update().get(id=prod_id, empresa=empresa)

                        # Dedução no estoque: Lote específico ou FIFO
                        if lote_id:
                            lote = Lote.objects.select_for_update().get(id=lote_id, produto=produto)
                            if lote.quantidade_atual < qtd:
                                raise ValueError(f"Saldo insuficiente no Lote '{lote.numero_lote}' do produto '{produto.nome}'. Saldo atual: {lote.quantidade_atual}, solicitado: {qtd}.")
                            lote.quantidade_atual -= qtd
                            lote.save()

                            saida = SaidaEstoque.objects.create(
                                produto=produto,
                                lote=lote,
                                quantidade=qtd,
                                motivo=f"Venda {codigo_venda} - {cliente.nome if cliente else 'Consumidor Final'}",
                                usuario=request.user,
                                valor_venda=preco_unit,
                                codigo_grupo=codigo_venda
                            )
                            itens_para_criar.append({
                                'produto': produto,
                                'lote': lote,
                                'quantidade': qtd,
                                'preco_unitario': preco_unit,
                                'subtotal': subtotal_item,
                                'saida_estoque': saida
                            })
                        else:
                            if produto.saldo_total < qtd:
                                raise ValueError(f"Saldo insuficiente para o produto '{produto.nome}'. Estoque disponível: {produto.saldo_total}, solicitado: {qtd}.")

                            lotes_ativos = Lote.objects.select_for_update().filter(
                                produto=produto,
                                status='ATIVO',
                                quantidade_atual__gt=0
                            ).order_by(
                                Case(
                                    When(data_validade__isnull=False, then='data_validade'),
                                    default='data_fabricacao'
                                ),
                                'id'
                            )

                            restante = qtd
                            subtotal_distribuido = Decimal('0.00')
                            for l in lotes_ativos:
                                if restante <= 0:
                                    break
                                qtd_abater = min(l.quantidade_atual, restante)
                                l.quantidade_atual -= qtd_abater
                                l.save()
                                restante -= qtd_abater

                                saida = SaidaEstoque.objects.create(
                                    produto=produto,
                                    lote=l,
                                    quantidade=qtd_abater,
                                    motivo=f"Venda {codigo_venda} - {cliente.nome if cliente else 'Consumidor Final'}",
                                    usuario=request.user,
                                    valor_venda=preco_unit,
                                    codigo_grupo=codigo_venda
                                )
                                itens_para_criar.append({
                                    'produto': produto,
                                    'lote': l,
                                    'quantidade': qtd_abater,
                                    'preco_unitario': preco_unit,
                                    'subtotal': (
                                        # a última parte recebe o resto: soma exata do subtotal do item
                                        subtotal_item - subtotal_distribuido if restante <= 0
                                        else (preco_exato * qtd_abater).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                                    ),
                                    'saida_estoque': saida
                                })
                                subtotal_distribuido += itens_para_criar[-1]['subtotal']

                            if restante > 0:
                                raise ValueError(f"Inconsistência de saldo para o produto '{produto.nome}'. Restaram {restante} unidades sem lote.")

                    valor_total = max(Decimal('0.00'), (subtotal_geral - desconto + valor_adicional).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

                    # Processamento de Pagamento Múltiplo / Combinado
                    pagamentos_multiplos_para_criar = []
                    tem_crediario_multiplo = False
                    valor_crediario_multiplo = Decimal('0.00')
                    num_parcelas_multiplo = num_parcelas
                    primeiro_venc_multiplo = primeiro_vencimento_str
                    intervalo_dias_multiplo = intervalo_dias
                    valor_cheque_multiplo = Decimal('0.00')
                    tem_cheque_multiplo = False

                    if forma_pagamento == 'MULTIPLO':
                        pagamentos_multiplos_json = request.POST.get('pagamentos_multiplos_json')
                        lista_multiplos = []
                        if pagamentos_multiplos_json:
                            try:
                                lista_multiplos = json.loads(pagamentos_multiplos_json)
                            except Exception:
                                lista_multiplos = []
                        if not lista_multiplos or not isinstance(lista_multiplos, list):
                            raise ValueError("Para vendas com pagamento combinado, informe ao menos uma forma de pagamento.")

                        soma_multiplos = Decimal('0.00')
                        for idx_m, m in enumerate(lista_multiplos, 1):
                            f_m = str(m.get('forma', '')).upper().strip()
                            if f_m not in ['DINHEIRO', 'PIX', 'DEBITO', 'CREDITO', 'CHEQUE', 'CREDIARIO', 'OUTRO']:
                                raise ValueError(f"Forma de pagamento #{idx_m} inválida: '{f_m}'.")

                            try:
                                v_m = Decimal(str(m.get('valor', 0)).replace(',', '.'))
                            except Exception:
                                v_m = Decimal('0.00')

                            if v_m <= Decimal('0.00'):
                                raise ValueError(f"O valor do pagamento #{idx_m} ({f_m}) deve ser maior que zero.")

                            soma_multiplos += v_m

                            if f_m == 'CREDIARIO':
                                tem_crediario_multiplo = True
                                valor_crediario_multiplo += v_m
                                if 'num_parcelas' in m and m['num_parcelas']:
                                    try:
                                        num_parcelas_multiplo = int(m['num_parcelas'])
                                    except ValueError:
                                        pass
                                if 'primeiro_vencimento' in m and m['primeiro_vencimento']:
                                    primeiro_venc_multiplo = str(m['primeiro_vencimento'])
                                if 'intervalo_dias' in m and m['intervalo_dias']:
                                    try:
                                        intervalo_dias_multiplo = int(m['intervalo_dias'])
                                    except ValueError:
                                        pass

                            if f_m == 'CHEQUE':
                                tem_cheque_multiplo = True
                                valor_cheque_multiplo += v_m

                            pagamentos_multiplos_para_criar.append({
                                'forma': f_m,
                                'valor': v_m,
                                'observacoes': str(m.get('observacoes', '')).strip()
                            })

                        if abs(soma_multiplos - Decimal(str(valor_total))) > Decimal('0.05'):
                            raise ValueError(f"A soma dos meios de pagamento combinados (R$ {soma_multiplos:.2f}) não confere com o total da venda (R$ {valor_total:.2f}).")

                        if tem_crediario_multiplo:
                            if not cliente:
                                raise ValueError("Para incluir Crediário / A Prazo no pagamento combinado, é obrigatório selecionar um cliente cadastrado.")
                            if not cliente.ativo:
                                raise ValueError(f"O cliente '{cliente.nome}' está inativo no sistema.")
                            if cliente.limite_credito > 0 and (float(cliente.saldo_devedor) + float(valor_crediario_multiplo)) > float(cliente.limite_credito):
                                disponivel = max(0.0, float(cliente.limite_credito) - float(cliente.saldo_devedor))
                                raise ValueError(f"A parcela no crediário (R$ {valor_crediario_multiplo:.2f}) ultrapassa o limite disponível do cliente '{cliente.nome}' (R$ {disponivel:.2f}).")

                    elif forma_pagamento == 'CREDIARIO':
                        # Validação de Limite de Crediário Padrão
                        if not cliente:
                            raise ValueError("Para realizar vendas no Crediário / A Prazo, é obrigatório selecionar um cliente cadastrado.")
                        if cliente and not cliente.ativo:
                            raise ValueError(f"O cliente '{cliente.nome}' está inativo no sistema.")
                        if cliente.limite_credito > 0 and (float(cliente.saldo_devedor) + float(valor_total)) > float(cliente.limite_credito):
                            disponivel = max(0.0, float(cliente.limite_credito) - float(cliente.saldo_devedor))
                            raise ValueError(f"O valor total (R$ {valor_total:.2f}) ultrapassa o limite disponível do cliente '{cliente.nome}' (R$ {disponivel:.2f}).")

                    # Processamento e Validação de Cheques
                    cheques_para_criar = []
                    precisa_cheque = forma_pagamento == 'CHEQUE' or (forma_pagamento == 'MULTIPLO' and tem_cheque_multiplo)
                    valor_esperado_cheque = valor_cheque_multiplo if forma_pagamento == 'MULTIPLO' else Decimal(str(valor_total))

                    if precisa_cheque:
                        cheques_json = request.POST.get('cheques_json')
                        cheques_lista = []
                        if cheques_json:
                            try:
                                cheques_lista = json.loads(cheques_json)
                            except Exception:
                                cheques_lista = []

                        if not cheques_lista:
                            chq_num = request.POST.get('cheque_numero', '').strip()
                            chq_banco = request.POST.get('cheque_banco', '').strip()
                            chq_titular = request.POST.get('cheque_titular', '').strip()
                            if not chq_titular and cliente:
                                chq_titular = cliente.nome

                            if chq_num or chq_banco or chq_titular:
                                cheques_lista.append({
                                    'numero': chq_num,
                                    'banco': chq_banco,
                                    'agencia': request.POST.get('cheque_agencia', '').strip(),
                                    'conta': request.POST.get('cheque_conta', '').strip(),
                                    'titular': chq_titular,
                                    'cpf_cnpj_titular': request.POST.get('cheque_cpf_cnpj', '').strip() or (cliente.cpf_cnpj if cliente else ''),
                                    'telefone_titular': request.POST.get('cheque_telefone', '').strip() or (cliente.telefone if cliente else ''),
                                    'valor': valor_esperado_cheque,
                                    'tipo': request.POST.get('cheque_tipo', 'PRE_DATADO'),
                                    'data_compensacao': request.POST.get('cheque_data_compensacao'),
                                    'status': request.POST.get('cheque_status', 'PENDENTE'),
                                    'observacoes': request.POST.get('cheque_observacoes', '').strip()
                                })

                        if not cheques_lista:
                            raise ValueError("Para vendas com pagamento em Cheque, é necessário preencher os dados do(s) cheque(s).")

                        soma_cheques = Decimal('0.00')
                        hoje_date = timezone.now().date()
                        for idx_c, c in enumerate(cheques_lista, 1):
                            c_num = str(c.get('numero', '')).strip()
                            c_banco = str(c.get('banco', '')).strip()
                            c_titular = str(c.get('titular', '')).strip()
                            if not c_titular and cliente:
                                c_titular = cliente.nome

                            if not c_num:
                                raise ValueError(f"Informe o número do cheque #{idx_c}.")
                            if not c_banco:
                                raise ValueError(f"Informe o banco do cheque #{idx_c}.")
                            if not c_titular:
                                raise ValueError(f"Informe o titular/emitente do cheque #{idx_c}.")

                            try:
                                c_val = Decimal(str(c.get('valor', 0)).replace(',', '.'))
                            except Exception:
                                c_val = Decimal('0.00')

                            if c_val <= Decimal('0.00'):
                                raise ValueError(f"O valor do cheque #{idx_c} deve ser maior que zero.")

                            soma_cheques += c_val

                            c_tipo = c.get('tipo', 'PRE_DATADO')
                            if c_tipo not in ['A_VISTA', 'PRE_DATADO']:
                                c_tipo = 'PRE_DATADO'

                            c_status = c.get('status', 'PENDENTE')
                            if c_status not in ['PENDENTE', 'COMPENSADO', 'DEVOLVIDO', 'CANCELADO']:
                                c_status = 'PENDENTE'

                            dt_comp = hoje_date
                            dt_comp_str = c.get('data_compensacao')
                            if dt_comp_str:
                                try:
                                    dt_comp = datetime.strptime(str(dt_comp_str), '%Y-%m-%d').date()
                                except ValueError:
                                    dt_comp = hoje_date

                            cheques_para_criar.append({
                                'numero': c_num,
                                'banco': c_banco,
                                'agencia': str(c.get('agencia', '')).strip(),
                                'conta': str(c.get('conta', '')).strip(),
                                'titular': c_titular,
                                'cpf_cnpj_titular': str(c.get('cpf_cnpj_titular', '')).strip() or (cliente.cpf_cnpj if cliente else ''),
                                'telefone_titular': str(c.get('telefone_titular', '')).strip() or (cliente.telefone if cliente else ''),
                                'valor': c_val,
                                'tipo': c_tipo,
                                'data_compensacao': dt_comp,
                                'status': c_status,
                                'observacoes': str(c.get('observacoes', '')).strip(),
                            })

                        if abs(soma_cheques - valor_esperado_cheque) > Decimal('0.05'):
                            raise ValueError(f"A soma dos cheques (R$ {soma_cheques:.2f}) não confere com o valor em cheque (R$ {valor_esperado_cheque:.2f}).")

                    # Definição do Status de Pagamento
                    if forma_pagamento == 'CREDIARIO':
                        status_pagamento = 'PENDENTE'
                    elif forma_pagamento == 'CHEQUE':
                        status_pagamento = 'PAGO' if all(ch['status'] == 'COMPENSADO' for ch in cheques_para_criar) else 'PENDENTE'
                    elif forma_pagamento == 'MULTIPLO':
                        tem_a_prazo = tem_crediario_multiplo or any(ch['status'] != 'COMPENSADO' for ch in cheques_para_criar)
                        tem_imediato = any(
                            p['forma'] in ['DINHEIRO', 'PIX', 'DEBITO', 'CREDITO', 'OUTRO'] or
                            (p['forma'] == 'CHEQUE' and all(ch['status'] == 'COMPENSADO' for ch in cheques_para_criar))
                            for p in pagamentos_multiplos_para_criar
                        )
                        if tem_a_prazo and tem_imediato:
                            status_pagamento = 'PARCIAL'
                        elif tem_a_prazo and not tem_imediato:
                            status_pagamento = 'PENDENTE'
                        else:
                            status_pagamento = 'PAGO'
                    else:
                        status_pagamento = 'PAGO'

                    venda = Venda.objects.create(
                        empresa=empresa,
                        codigo_venda=codigo_venda,
                        cliente=cliente,
                        usuario=request.user,
                        valor_subtotal=subtotal_geral,
                        desconto=desconto,
                        valor_adicional=valor_adicional,
                        descricao_adicional=descricao_adicional,
                        valor_total=valor_total,
                        forma_pagamento=forma_pagamento,
                        status='CONCLUIDA',
                        status_pagamento=status_pagamento,
                        observacoes=observacoes
                    )

                    # Persistência dos Itens
                    for item_data in itens_para_criar:
                        ItemVenda.objects.create(
                            venda=venda,
                            produto=item_data['produto'],
                            nome_produto=item_data['produto'].nome if item_data['produto'] else "Item de Venda",
                            lote=item_data['lote'],
                            quantidade=item_data['quantidade'],
                            preco_unitario=item_data['preco_unitario'],
                            subtotal=item_data['subtotal'],
                            saida_estoque=item_data['saida_estoque']
                        )

                    # Persistência dos Pagamentos Registrados
                    if forma_pagamento == 'MULTIPLO':
                        for pg_data in pagamentos_multiplos_para_criar:
                            PagamentoVenda.objects.create(
                                empresa=empresa,
                                venda=venda,
                                tipo='ENTRADA',
                                forma_pagamento=pg_data['forma'],
                                valor=pg_data['valor'],
                                data_pagamento=venda.data_venda,
                                usuario=request.user,
                                observacoes=pg_data['observacoes']
                            )
                    else:
                        PagamentoVenda.objects.create(
                            empresa=empresa,
                            venda=venda,
                            tipo='ENTRADA',
                            forma_pagamento=forma_pagamento,
                            valor=valor_total,
                            data_pagamento=venda.data_venda,
                            usuario=request.user
                        )

                    # Geração de Parcelas do Crediário
                    if forma_pagamento == 'CREDIARIO' or (forma_pagamento == 'MULTIPLO' and tem_crediario_multiplo):
                        valor_para_parcelar = valor_crediario_multiplo if forma_pagamento == 'MULTIPLO' else Decimal(str(valor_total))
                        n_parc = max(1, min(num_parcelas_multiplo if forma_pagamento == 'MULTIPLO' else num_parcelas, 36))
                        dt_str = primeiro_venc_multiplo if forma_pagamento == 'MULTIPLO' else primeiro_vencimento_str
                        intervalo = intervalo_dias_multiplo if forma_pagamento == 'MULTIPLO' else intervalo_dias

                        valor_parcela_base = round(float(valor_para_parcelar) / n_parc, 2)
                        diferenca = round(float(valor_para_parcelar) - (valor_parcela_base * n_parc), 2)

                        if dt_str:
                            try:
                                dt_base = datetime.strptime(dt_str, '%Y-%m-%d').date()
                            except ValueError:
                                dt_base = timezone.now().date() + timedelta(days=intervalo)
                        else:
                            dt_base = timezone.now().date() + timedelta(days=intervalo)

                        for i in range(n_parc):
                            venc = dt_base + timedelta(days=i * intervalo)
                            valor_p = valor_parcela_base
                            if i == 0:
                                valor_p = round(valor_p + diferenca, 2)

                            ContaReceber.objects.create(
                                empresa=empresa,
                                cliente=cliente,
                                venda=venda,
                                numero_parcela=i + 1,
                                total_parcelas=n_parc,
                                valor_parcela=valor_p,
                                valor_pago=0.00,
                                data_vencimento=venc,
                                status='PENDENTE'
                            )

                    # Persistência dos Cheques
                    if precisa_cheque:
                        for ch_data in cheques_para_criar:
                            Cheque.objects.create(
                                empresa=empresa,
                                venda=venda,
                                cliente=cliente,
                                numero=ch_data['numero'],
                                banco=ch_data['banco'],
                                agencia=ch_data['agencia'],
                                conta=ch_data['conta'],
                                titular=ch_data['titular'],
                                cpf_cnpj_titular=ch_data['cpf_cnpj_titular'],
                                telefone_titular=ch_data['telefone_titular'],
                                valor=ch_data['valor'],
                                tipo=ch_data['tipo'],
                                data_emissao=timezone.now().date(),
                                data_compensacao=ch_data['data_compensacao'],
                                status=ch_data['status'],
                                data_baixa=timezone.now().date() if ch_data['status'] == 'COMPENSADO' else None,
                                observacoes=ch_data['observacoes']
                            )

                    # --- Conversão de Orçamento em Venda ---
                    # Mesma transação da venda: se qualquer coisa falhar (inclusive orçamento que
                    # deixou de estar ABERTO), tudo é revertido e o estoque não é baixado.
                    if orcamento_origem_raw:
                        try:
                            orcamento_origem_pk = int(orcamento_origem_raw)
                        except (TypeError, ValueError):
                            raise ValueError("Orçamento de origem inválido. Reabra o orçamento e tente novamente.")
                        orcamento_origem = Orcamento.objects.select_for_update().filter(
                            pk=orcamento_origem_pk, empresa=empresa
                        ).first()
                        if not orcamento_origem:
                            raise ValueError("O orçamento de origem não foi encontrado. Nenhuma venda foi registrada.")
                        if not _pode_gerir_orcamento(request.user, orcamento_origem):
                            raise ValueError(
                                f"Você não tem permissão para converter o orçamento {orcamento_origem.codigo}: "
                                f"somente o administrador ou quem o criou. Nenhuma venda foi registrada."
                            )
                        if orcamento_origem.status != 'ABERTO':
                            raise ValueError(
                                f"O orçamento {orcamento_origem.codigo} não está mais em aberto "
                                f"({orcamento_origem.get_status_display()}) e não pode ser convertido. "
                                f"Nenhuma venda foi registrada."
                            )
                        orcamento_origem.status = 'CONVERTIDO'
                        orcamento_origem.venda = venda
                        orcamento_origem.save(update_fields=['status', 'venda', 'data_atualizacao'])

                    messages.success(request, f"Venda {codigo_venda} registrada com sucesso! Total: R$ {valor_total:.2f}")
                    return redirect('detalhe_venda', pk=venda.pk)

            except Exception as e:
                error_message = str(e)

    # Contexto para renderização do formulário
    produtos = Produto.objects.filter(empresa=empresa).annotate(
        qtd_real=Coalesce(Sum('lotes__quantidade_atual', filter=Q(lotes__status='ATIVO')), 0)
    ).order_by('nome')
    clientes = Cliente.objects.filter(empresa=empresa, ativo=True).order_by('nome')
    hoje = timezone.now().date()
    primeiro_venc_padrao = (hoje + timedelta(days=30)).strftime('%Y-%m-%d')
    data_cheque_padrao = (hoje + timedelta(days=30)).strftime('%Y-%m-%d')

    # Pré-carga a partir de um orçamento (GET ?orcamento=<id> ou re-render de um POST com erro)
    preload_orcamento = None
    orcamento_origem_ctx = request.POST.get('orcamento_id') if request.method == 'POST' else request.GET.get('orcamento')
    if orcamento_origem_ctx:
        preload_orcamento = _preparar_preload_orcamento(
            request, empresa, orcamento_origem_ctx, estrito=(request.method != 'POST')
        )

    return render(request, 'estoque/form_venda.html', {
        'produtos': produtos,
        'clientes': clientes,
        'error_message': error_message,
        'preload_orcamento': preload_orcamento,
        'primeiro_venc_padrao': primeiro_venc_padrao,
        'data_cheque_padrao': data_cheque_padrao,
        'hoje': hoje.strftime('%Y-%m-%d'),
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def lista_vendas(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    vendas = Venda.objects.filter(empresa=empresa).select_related('cliente', 'usuario')

    q = request.GET.get('q', '').strip()
    if q:
        vendas = vendas.filter(
            Q(codigo_venda__icontains=q) |
            Q(cliente__nome__icontains=q)
        )

    forma_pagamento = request.GET.get('forma_pagamento')
    if forma_pagamento:
        vendas = vendas.filter(forma_pagamento=forma_pagamento)

    status_pagamento = request.GET.get('status_pagamento')
    if status_pagamento:
        vendas = vendas.filter(status_pagamento=status_pagamento)

    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')
    if data_inicio:
        vendas = vendas.filter(data_venda__date__gte=data_inicio)
    if data_fim:
        vendas = vendas.filter(data_venda__date__lte=data_fim)

    total_faturado = vendas.filter(status='CONCLUIDA').aggregate(total=Sum('valor_total'))['total'] or 0.00

    paginator = Paginator(vendas, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(request, 'estoque/lista_vendas.html', {
        'page_obj': page_obj,
        'q': q,
        'forma_pagamento': forma_pagamento,
        'status_pagamento': status_pagamento,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'total_faturado': total_faturado,
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def detalhe_venda(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    venda = get_object_or_404(
        Venda.objects.select_related('cliente', 'usuario', 'empresa').prefetch_related(
            'itens__produto', 'itens__lote', 'parcelas', 'cheques', 'pagamentos__usuario'
        ),
        pk=pk,
        empresa=empresa
    )

    hoje = timezone.now().date()

    return render(request, 'estoque/detalhe_venda.html', {
        'venda': venda,
        'hoje': hoje.strftime('%Y-%m-%d'),
        'comprovante_pg': request.GET.get('comprovante_pg'),
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def imprimir_cupom_venda(request, pk):
    """
    Renderiza o cupom não fiscal otimizado especificamente para impressoras térmicas
    (bobinas de 80mm e 58mm), com tipografia condensada e comando de impressão automático.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    venda = get_object_or_404(
        Venda.objects.select_related('cliente', 'usuario', 'empresa').prefetch_related('itens__produto', 'parcelas', 'cheques', 'pagamentos'),
        pk=pk,
        empresa=empresa
    )

    return render(request, 'estoque/cupom_venda.html', {
        'venda': venda,
        'empresa': empresa,
    })


# Desconto de negociação no crediário (abatimento acordado ao quitar; NÃO é dinheiro recebido).
LIMITE_MOTIVO_DESCONTO = 200


def _pode_dar_desconto_crediario(user):
    """Só o dono da empresa ou o superusuário concede desconto de negociação."""
    if user.is_superuser:
        return True
    perfil = getattr(user, 'userprofile', None)
    return bool(perfil and perfil.e_dono)


def _ler_desconto_negociacao(user, bruto, motivo_bruto, saldo_maximo):
    """
    Valida o desconto de negociação. Devolve (desconto, motivo) com desconto em 2 casas.
    Sem desconto informado devolve (0.00, ''). Levanta ValueError com mensagem para o usuário.
    """
    texto = str(bruto or '').strip().replace(',', '.')
    if not texto:
        return Decimal('0.00'), ''
    if len(texto) > 20:
        raise ValueError("Valor de desconto inválido.")
    try:
        desconto = Decimal(texto)
    except InvalidOperation:
        raise ValueError("Valor de desconto inválido.")
    if not desconto.is_finite() or desconto < Decimal('0.00'):
        raise ValueError("O desconto deve ser um valor positivo.")
    if desconto > Decimal('99999999.99'):
        raise ValueError("Valor de desconto inválido.")
    desconto = desconto.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if desconto == Decimal('0.00'):
        return Decimal('0.00'), ''
    if not _pode_dar_desconto_crediario(user):
        raise ValueError("Apenas o proprietário ou administrador pode conceder desconto na negociação.")
    if desconto > Decimal(str(saldo_maximo)) + Decimal('0.05'):
        raise ValueError(f"O desconto (R$ {desconto:.2f}) excede o saldo devedor (R$ {Decimal(str(saldo_maximo)):.2f}).")
    motivo = str(motivo_bruto or '').strip()[:LIMITE_MOTIVO_DESCONTO]
    if not motivo:
        raise ValueError("Informe o motivo do desconto concedido.")
    return desconto, motivo


@login_required
@requer_modulo('modulo_vendas_pdv')
def registrar_adiantamento_venda(request, pk):
    """
    Registra um adiantamento de pagamento ou amortização financeira dentro de uma venda feita.
    Abate o saldo restante da venda, atualiza cronograma de parcelas e sincroniza o crediário.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    venda = get_object_or_404(Venda, pk=pk, empresa=empresa)

    if venda.status == 'CANCELADA':
        messages.error(request, "Não é possível registrar adiantamentos para uma venda cancelada.")
        return redirect('detalhe_venda', pk=pk)

    saldo_devedor = venda.saldo_restante
    if saldo_devedor <= Decimal('0.00'):
        messages.warning(request, "Esta venda já está totalmente quitada.")
        return redirect('detalhe_venda', pk=pk)

    if request.method == 'POST':
        modo_pagamento = (request.POST.get('modo_pagamento') or request.POST.get('modo_adiantamento') or 'SIMPLES').upper().strip()
        observacoes = request.POST.get('observacoes', '').strip()
        data_pagamento_str = request.POST.get('data_pagamento')
        dt_pagamento = timezone.now()
        if data_pagamento_str:
            try:
                dt_obj = datetime.strptime(data_pagamento_str, '%Y-%m-%d').date()
                dt_pagamento = timezone.make_aware(datetime.combine(dt_obj, timezone.now().time()))
            except Exception:
                dt_pagamento = timezone.now()

        pagamentos_para_registrar = []

        try:
            desconto_neg, motivo_desconto = _ler_desconto_negociacao(
                request.user, request.POST.get('desconto_negociacao'),
                request.POST.get('motivo_desconto'), saldo_devedor
            )
        except ValueError as e:
            messages.error(request, str(e))
            return redirect('detalhe_venda', pk=pk)

        if modo_pagamento == 'MULTIPLO':
            pagamentos_json = request.POST.get('pagamentos_adiantamento_json') or request.POST.get('pagamentos_multiplos_json') or ''
            try:
                lista_pg = json.loads(pagamentos_json) if pagamentos_json else []
                if not lista_pg or not isinstance(lista_pg, list):
                    raise ValueError("Nenhum meio de pagamento informado para o adiantamento combinado.")

                soma_multiplo = Decimal('0.00')
                for item in lista_pg:
                    f = str(item.get('forma', 'DINHEIRO')).upper().strip()
                    if f not in ['DINHEIRO', 'PIX', 'DEBITO', 'CREDITO', 'CHEQUE', 'OUTRO']:
                        raise ValueError(f"Forma de pagamento '{f}' inválida para adiantamento.")

                    try:
                        v = Decimal(str(item.get('valor', 0)).replace(',', '.'))
                    except Exception:
                        v = Decimal('0.00')

                    obs_item = item.get('observacoes', '').strip() or observacoes
                    if v > Decimal('0.00'):
                        soma_multiplo += v
                        pagamentos_para_registrar.append({
                            'forma': f,
                            'valor': v,
                            'observacoes': obs_item
                        })

                if soma_multiplo <= Decimal('0.00') and desconto_neg <= Decimal('0.00'):
                    raise ValueError("O valor total do adiantamento deve ser maior que zero.")

                if soma_multiplo + desconto_neg > saldo_devedor + Decimal('0.05'):
                    raise ValueError(f"O valor total do adiantamento (R$ {soma_multiplo:.2f}) excede o saldo restante da venda (R$ {saldo_devedor:.2f}).")

            except Exception as e:
                messages.error(request, f"Erro ao processar adiantamento: {e}")
                return redirect('detalhe_venda', pk=pk)

        else:
            # Modo Simples (Forma Única)
            valor_str = (request.POST.get('valor') or '0').replace(',', '.')
            forma = request.POST.get('forma_pagamento', 'DINHEIRO').upper().strip()
            if forma not in ['DINHEIRO', 'PIX', 'DEBITO', 'CREDITO', 'CHEQUE', 'OUTRO']:
                forma = 'DINHEIRO'

            try:
                valor_adic = Decimal(valor_str)
                if valor_adic < Decimal('0.00') or (valor_adic == Decimal('0.00') and desconto_neg <= Decimal('0.00')):
                    raise ValueError("O valor do adiantamento deve ser maior que zero.")
                if valor_adic + desconto_neg > saldo_devedor + Decimal('0.05'):
                    raise ValueError(f"O valor informado (R$ {valor_adic + desconto_neg:.2f}, já com o desconto) excede o saldo restante da venda (R$ {saldo_devedor:.2f}).")

                if valor_adic > Decimal('0.00'):
                    pagamentos_para_registrar.append({
                        'forma': forma,
                        'valor': valor_adic,
                        'observacoes': observacoes
                    })
            except Exception as e:
                messages.error(request, f"Valor inválido para adiantamento: {e}")
                return redirect('detalhe_venda', pk=pk)

        # Transação Atômica para registro e amortização
        with transaction.atomic():
            total_adiantado = Decimal('0.00')
            ultimo_pg_id = None

            for pg in pagamentos_para_registrar:
                forma_pg = pg['forma']
                val_pg = pg['valor']
                obs_pg = pg['observacoes']
                total_adiantado += val_pg

                novo_pg = PagamentoVenda.objects.create(
                    empresa=empresa,
                    venda=venda,
                    tipo='ADIANTAMENTO',
                    forma_pagamento=forma_pg,
                    valor=val_pg,
                    data_pagamento=dt_pagamento,
                    usuario=request.user,
                    observacoes=obs_pg
                )
                ultimo_pg_id = novo_pg.pk

            # Desconto de negociação: abatimento da dívida sem entrada de dinheiro
            if desconto_neg > Decimal('0.00'):
                PagamentoVenda.objects.create(
                    empresa=empresa,
                    venda=venda,
                    tipo='DESCONTO',
                    forma_pagamento='DESCONTO',
                    valor=desconto_neg,
                    data_pagamento=dt_pagamento,
                    usuario=request.user,
                    observacoes=f"Desconto na negociação: {motivo_desconto}"
                )

            # Se a venda possui parcelas (Crediário), amortiza as pendentes em ordem
            parcelas_pendentes = venda.parcelas.filter(status__in=['PENDENTE', 'ATRASADO']).order_by('data_vencimento', 'numero_parcela')
            if parcelas_pendentes.exists():
                restante_amortizar = total_adiantado + desconto_neg
                desconto_restante = desconto_neg
                for p in parcelas_pendentes:
                    if restante_amortizar <= Decimal('0.00'):
                        break
                    saldo_parcela = Decimal(str(p.valor_parcela)) - Decimal(str(p.valor_pago))
                    if saldo_parcela <= Decimal('0.00'):
                        continue

                    abater_total = min(restante_amortizar, saldo_parcela)
                    # O desconto abate primeiro as parcelas mais antigas; o resto é dinheiro recebido.
                    abater_desc = min(desconto_restante, abater_total)
                    abater = abater_total - abater_desc
                    if abater_desc > Decimal('0.00'):
                        p.valor_parcela = Decimal(str(p.valor_parcela)) - abater_desc
                        p.desconto_concedido = Decimal(str(p.desconto_concedido)) + abater_desc
                        desconto_restante -= abater_desc
                    p.valor_pago = Decimal(str(p.valor_pago)) + abater
                    if p.valor_pago >= Decimal(str(p.valor_parcela)) - Decimal('0.01'):
                        p.status = 'PAGO'
                        p.data_pagamento = dt_pagamento
                    p.save()
                    restante_amortizar -= abater_total

                    if abater <= Decimal('0.00'):
                        continue

                    # Registra PagamentoCrediario para manter relatórios de crediário 100% conciliados
                    forma_rec = pagamentos_para_registrar[0]['forma'] if len(pagamentos_para_registrar) == 1 else 'OUTRO'
                    if forma_rec not in [f[0] for f in PagamentoCrediario.FORMAS_RECEBIMENTO]:
                        forma_rec = 'OUTRO'

                    PagamentoCrediario.objects.create(
                        empresa=empresa,
                        conta=p,
                        valor_recebido=abater,
                        forma_pagamento=forma_rec,
                        data_recebimento=dt_pagamento,
                        usuario=request.user,
                        observacoes=f"Adiantamento recebido na Venda {venda.codigo_venda}"
                    )

                # Atualiza status da venda
                todas_parcelas = venda.parcelas.all()
                if todas_parcelas.exists() and all(parc.status == 'PAGO' for parc in todas_parcelas):
                    venda.status_pagamento = 'PAGO'
                else:
                    venda.status_pagamento = 'PARCIAL'
            else:
                # Venda sem parcelas formais de crediário
                if venda.total_pago >= Decimal(str(venda.valor_total)) - Decimal('0.01'):
                    venda.status_pagamento = 'PAGO'
                else:
                    venda.status_pagamento = 'PARCIAL'

            venda.save()

            if desconto_neg > Decimal('0.00'):
                messages.success(request, f"Recebimento de R$ {total_adiantado:.2f} com desconto de R$ {desconto_neg:.2f} registrado com sucesso!")
            else:
                messages.success(request, f"Adiantamento de R$ {total_adiantado:.2f} registrado com sucesso!")
            if ultimo_pg_id:
                return redirect(f"{reverse('detalhe_venda', kwargs={'pk': pk})}?comprovante_pg={ultimo_pg_id}")
            return redirect('detalhe_venda', pk=pk)

    return redirect('detalhe_venda', pk=pk)


@login_required
@requer_modulo('modulo_vendas_pdv')
def imprimir_cupom_adiantamento(request, pk):
    """
    Renderiza o comprovante térmico não fiscal (80mm) de um adiantamento de pagamento avulso
    ou amortização de venda.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    pagamento = get_object_or_404(
        PagamentoVenda.objects.select_related('venda__cliente', 'venda__empresa', 'usuario'),
        pk=pk,
        empresa=empresa
    )
    venda = pagamento.venda

    return render(request, 'estoque/cupom_adiantamento.html', {
        'pagamento': pagamento,
        'venda': venda,
        'empresa': empresa,
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def cancelar_venda(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    # Apenas dono ou superuser pode cancelar vendas
    is_dono = getattr(request.user.userprofile, 'e_dono', False) or request.user.is_superuser
    if not is_dono:
        messages.error(request, "Apenas administradores podem cancelar vendas.")
        return redirect('detalhe_venda', pk=pk)

    venda = get_object_or_404(Venda, pk=pk, empresa=empresa)

    if request.method == 'POST':
        if venda.status == 'CANCELADA':
            messages.warning(request, "Esta venda já está cancelada.")
            return redirect('detalhe_venda', pk=pk)

        # Checa se alguma parcela já foi paga no crediário ou se há adiantamentos registrados
        if venda.parcelas.filter(valor_pago__gt=0).exists() or venda.pagamentos.filter(tipo__in=['ADIANTAMENTO', 'PARCELA', 'DESCONTO']).exists():
            messages.error(request, "Não é possível cancelar uma venda que já possui parcelas amortizadas, pagas ou adiantamentos registrados.")
            return redirect('detalhe_venda', pk=pk)

        # Checa se algum cheque já foi compensado
        if venda.cheques.filter(status='COMPENSADO').exists():
            messages.error(request, "Não é possível cancelar uma venda que já possui cheque(s) compensado(s) no banco.")
            return redirect('detalhe_venda', pk=pk)

        with transaction.atomic():
            # 1. Estorna estoque de cada item
            for item in venda.itens.all():
                if item.lote:
                    lote = Lote.objects.select_for_update().get(id=item.lote.id)
                    lote.quantidade_atual += item.quantidade
                    lote.save()
                else:
                    ultimo_lote = Lote.objects.filter(produto=item.produto).order_by('-data_fabricacao', '-id').first()
                    if ultimo_lote:
                        ultimo_lote.quantidade_atual += item.quantidade
                        ultimo_lote.save()

                if item.saida_estoque:
                    item.saida_estoque.delete()

            # 2. Cancela parcelas do crediário e cheques vinculados
            venda.parcelas.update(status='CANCELADO')
            venda.cheques.update(status='CANCELADO')

            # 3. Marca venda como cancelada
            venda.status = 'CANCELADA'
            venda.status_pagamento = 'CANCELADO'
            venda.save()

            # 4. Se a venda nasceu de um orçamento, reabre o orçamento para poder ser convertido de novo.
            # Mesma transação do estorno: se algo acima falhar, o orçamento continua CONVERTIDO.
            orcamento_reaberto = Orcamento.objects.select_for_update().filter(
                venda=venda, empresa=empresa, status='CONVERTIDO'
            ).first()
            if orcamento_reaberto:
                orcamento_reaberto.status = 'ABERTO'
                orcamento_reaberto.venda = None
                orcamento_reaberto.save(update_fields=['status', 'venda', 'data_atualizacao'])

            msg_cancelamento = f"Venda {venda.codigo_venda} cancelada e mercadorias estornadas ao estoque com sucesso."
            if orcamento_reaberto:
                msg_cancelamento += f" O orçamento {orcamento_reaberto.codigo} foi reaberto e pode ser convertido novamente."
            messages.success(request, msg_cancelamento)

    return redirect('detalhe_venda', pk=pk)


@login_required
@requer_modulo('modulo_vendas_pdv')
def alterar_status_cheque(request, pk):
    """
    Permite alterar o status de um cheque (COMPENSADO, DEVOLVIDO, PENDENTE, CANCELADO)
    e sincroniza automaticamente o status_pagamento da Venda correspondente.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    cheque = get_object_or_404(Cheque, pk=pk, empresa=empresa)

    if request.method == 'POST':
        novo_status = request.POST.get('novo_status')
        if novo_status in ['PENDENTE', 'COMPENSADO', 'DEVOLVIDO', 'CANCELADO']:
            cheque.status = novo_status
            if novo_status == 'COMPENSADO':
                data_baixa_str = request.POST.get('data_baixa')
                if data_baixa_str:
                    try:
                        cheque.data_baixa = datetime.strptime(data_baixa_str, '%Y-%m-%d').date()
                    except ValueError:
                        cheque.data_baixa = timezone.now().date()
                else:
                    cheque.data_baixa = timezone.now().date()
            else:
                cheque.data_baixa = None

            cheque.save()

            # Sincroniza status_pagamento da venda vinculada
            venda = cheque.venda
            if venda and venda.status != 'CANCELADA':
                todos_cheques = venda.cheques.exclude(status='CANCELADO')
                if todos_cheques.exists() and all(c.status == 'COMPENSADO' for c in todos_cheques):
                    venda.status_pagamento = 'PAGO'
                    venda.save(update_fields=['status_pagamento'])
                else:
                    venda.status_pagamento = 'PENDENTE'
                    venda.save(update_fields=['status_pagamento'])

            messages.success(request, f"Cheque Nº {cheque.numero} atualizado para '{cheque.get_status_display()}'.")

    origem = request.POST.get('next') or request.META.get('HTTP_REFERER')
    if origem:
        return redirect(origem)
    return redirect('detalhe_venda', pk=cheque.venda.pk)


@login_required
@requer_modulo('modulo_vendas_pdv')
def lista_cheques(request):
    """
    Painel de controle financeiro de cheques recebidos nas vendas.
    Permite filtrar por status, tipo, datas, buscar e alterar status com agilidade.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    cheques = Cheque.objects.filter(empresa=empresa).select_related('venda', 'cliente')

    q = request.GET.get('q', '').strip()
    if q:
        cheques = cheques.filter(
            Q(numero__icontains=q) |
            Q(titular__icontains=q) |
            Q(cpf_cnpj_titular__icontains=q) |
            Q(banco__icontains=q) |
            Q(venda__codigo_venda__icontains=q)
        )

    status_filtro = request.GET.get('status')
    if status_filtro:
        cheques = cheques.filter(status=status_filtro)

    tipo_filtro = request.GET.get('tipo')
    if tipo_filtro:
        cheques = cheques.filter(tipo=tipo_filtro)

    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')
    if data_inicio:
        cheques = cheques.filter(data_compensacao__gte=data_inicio)
    if data_fim:
        cheques = cheques.filter(data_compensacao__lte=data_fim)

    # Indicadores e métricas de cheques
    todos_cheques_empresa = Cheque.objects.filter(empresa=empresa)
    total_a_compensar = todos_cheques_empresa.filter(status='PENDENTE').aggregate(total=Sum('valor'))['total'] or Decimal('0.00')
    total_compensado = todos_cheques_empresa.filter(status='COMPENSADO').aggregate(total=Sum('valor'))['total'] or Decimal('0.00')
    total_devolvido = todos_cheques_empresa.filter(status='DEVOLVIDO').aggregate(total=Sum('valor'))['total'] or Decimal('0.00')
    qtd_a_compensar = todos_cheques_empresa.filter(status='PENDENTE').count()
    qtd_total = todos_cheques_empresa.count()

    paginator = Paginator(cheques, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(request, 'estoque/lista_cheques.html', {
        'page_obj': page_obj,
        'q': q,
        'status_filtro': status_filtro,
        'tipo_filtro': tipo_filtro,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'total_a_compensar': total_a_compensar,
        'total_compensado': total_compensado,
        'total_devolvido': total_devolvido,
        'qtd_a_compensar': qtd_a_compensar,
        'qtd_total': qtd_total,
        'hoje': timezone.now().date(),
    })


# -----------------------------------------------------------------------------
# 14.3 GESTÃO DE CREDIÁRIO / CONTAS A RECEBER
# -----------------------------------------------------------------------------

@login_required
@requer_modulo('modulo_clientes_crediario')
def painel_crediario(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    hoje = timezone.now().date()

    # Atualiza automaticamente parcelas vencidas para 'ATRASADO'
    ContaReceber.objects.filter(
        empresa=empresa,
        status='PENDENTE',
        data_vencimento__lt=hoje
    ).update(status='ATRASADO')

    contas = ContaReceber.objects.filter(empresa=empresa).select_related('cliente', 'venda')

    # Filtros
    status_filtro = request.GET.get('status', 'abertos')
    if status_filtro == 'abertos':
        contas = contas.filter(status__in=['PENDENTE', 'ATRASADO'])
    elif status_filtro == 'pendentes':
        contas = contas.filter(status='PENDENTE')
    elif status_filtro == 'atrasados':
        contas = contas.filter(status='ATRASADO')
    elif status_filtro == 'pagos':
        contas = contas.filter(status='PAGO')

    cliente_id = request.GET.get('cliente_id')
    if cliente_id:
        contas = contas.filter(cliente_id=cliente_id)

    q = request.GET.get('q', '').strip()
    if q:
        contas = contas.filter(
            Q(cliente__nome__icontains=q) |
            Q(venda__codigo_venda__icontains=q)
        )

    # Indicadores Globais
    contas_abertas = ContaReceber.objects.filter(empresa=empresa, status__in=['PENDENTE', 'ATRASADO'])
    total_a_receber = contas_abertas.aggregate(
        total=Sum(F('valor_parcela') - F('valor_pago'))
    )['total'] or 0.00

    total_vencido = ContaReceber.objects.filter(
        empresa=empresa,
        status='ATRASADO'
    ).aggregate(
        total=Sum(F('valor_parcela') - F('valor_pago'))
    )['total'] or 0.00

    # Total recebido neste mês corrente
    primeiro_dia_mes = hoje.replace(day=1)
    total_recebido_mes = PagamentoCrediario.objects.filter(
        empresa=empresa,
        data_recebimento__date__gte=primeiro_dia_mes
    ).aggregate(total=Sum('valor_recebido'))['total'] or 0.00

    clientes = Cliente.objects.filter(empresa=empresa).order_by('nome')

    paginator = Paginator(contas, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    form_receber = ReceberPagamentoForm()

    return render(request, 'estoque/painel_crediario.html', {
        'page_obj': page_obj,
        'status_filtro': status_filtro,
        'cliente_id': cliente_id,
        'q': q,
        'clientes': clientes,
        'total_a_receber': total_a_receber,
        'total_vencido': total_vencido,
        'total_recebido_mes': total_recebido_mes,
        'form_receber': form_receber,
        'hoje': hoje,
    })


@login_required
@requer_modulo('modulo_clientes_crediario')
def baixar_parcela(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    conta = get_object_or_404(
        ContaReceber.objects.select_related('cliente', 'venda'),
        pk=pk,
        empresa=empresa
    )

    if request.method == 'POST':
        form = ReceberPagamentoForm(request.POST)
        if form.is_valid():
            valor_recebido = form.cleaned_data.get('valor_recebido') or Decimal('0.00')
            forma_pagamento = form.cleaned_data['forma_pagamento']
            data_recebimento = form.cleaned_data['data_recebimento']
            observacoes = form.cleaned_data['observacoes']

            saldo_dec = Decimal(str(conta.valor_parcela)) - Decimal(str(conta.valor_pago))
            saldo_restante = round(float(saldo_dec), 2)

            try:
                desconto_neg, motivo_desconto = _ler_desconto_negociacao(
                    request.user, form.cleaned_data.get('desconto_negociacao'),
                    form.cleaned_data.get('motivo_desconto'), saldo_dec
                )
            except ValueError as e:
                messages.error(request, str(e))
                return redirect(request.POST.get('next') or 'painel_crediario')

            if float(valor_recebido) + float(desconto_neg) > saldo_restante + 0.01:
                messages.error(request, f"O valor informado (R$ {valor_recebido + desconto_neg:.2f}, já com o desconto) excede o saldo devedor da parcela (R$ {saldo_restante:.2f}).")
                next_url = request.POST.get('next')
                if next_url:
                    return redirect(next_url)
                return redirect('painel_crediario')

            with transaction.atomic():
                if valor_recebido > Decimal('0.00'):
                    PagamentoCrediario.objects.create(
                        empresa=empresa,
                        conta=conta,
                        valor_recebido=valor_recebido,
                        forma_pagamento=forma_pagamento,
                        data_recebimento=timezone.now(),
                        usuario=request.user,
                        observacoes=observacoes
                    )

                    PagamentoVenda.objects.create(
                        empresa=empresa,
                        venda=conta.venda,
                        tipo='PARCELA',
                        forma_pagamento=forma_pagamento if forma_pagamento in [f[0] for f in PagamentoVenda.FORMAS_PAGAMENTO] else 'OUTRO',
                        valor=valor_recebido,
                        data_pagamento=timezone.now(),
                        usuario=request.user,
                        observacoes=f"Baixa da parcela {conta.numero_parcela}/{conta.total_parcelas}" + (f": {observacoes}" if observacoes else "")
                    )

                if desconto_neg > Decimal('0.00'):
                    PagamentoVenda.objects.create(
                        empresa=empresa,
                        venda=conta.venda,
                        tipo='DESCONTO',
                        forma_pagamento='DESCONTO',
                        valor=desconto_neg,
                        data_pagamento=timezone.now(),
                        usuario=request.user,
                        observacoes=f"Desconto na negociação da parcela {conta.numero_parcela}/{conta.total_parcelas}: {motivo_desconto}"
                    )
                    # O saldo passa a ser valor_parcela - valor_pago; o desconto reduz o valor devido.
                    conta.valor_parcela = Decimal(str(conta.valor_parcela)) - desconto_neg
                    conta.desconto_concedido = Decimal(str(conta.desconto_concedido)) + desconto_neg

                conta.valor_pago = Decimal(str(conta.valor_pago)) + valor_recebido
                if conta.valor_pago >= Decimal(str(conta.valor_parcela)) - Decimal('0.01'):
                    conta.status = 'PAGO'
                    conta.data_pagamento = timezone.now()
                conta.save()

                # Atualiza status da Venda de origem
                venda = conta.venda
                parcelas_venda = venda.parcelas.all()
                if all(p.status == 'PAGO' for p in parcelas_venda):
                    venda.status_pagamento = 'PAGO'
                else:
                    venda.status_pagamento = 'PARCIAL'
                venda.save()

                if desconto_neg > Decimal('0.00'):
                    messages.success(request, f"Recebimento de R$ {valor_recebido:.2f} com desconto de R$ {desconto_neg:.2f} registrado para a parcela de {conta.cliente.nome}!")
                else:
                    messages.success(request, f"Recebimento de R$ {valor_recebido:.2f} registrado com sucesso para a parcela de {conta.cliente.nome}!")
        else:
            erros = []
            for campo, lista in form.errors.items():
                erros.extend(str(e) for e in lista)
            messages.error(request, "Não foi possível registrar o recebimento: " + " ".join(erros))

    next_url = request.POST.get('next')
    if next_url:
        return redirect(next_url)
    return redirect('painel_crediario')


# =============================================================================
# 15. GESTÃO DE ASSINATURAS SAAS & MERCADO PAGO
# =============================================================================

def _garantir_coluna_order_id():
    """
    Garante que a coluna mp_order_id exista no banco de dados (ex: PostgreSQL na Vercel).
    Executa DDL idempotente 'ADD COLUMN IF NOT EXISTS' para prevenir Server Error 500
    caso o comando 'python manage.py migrate' ainda não tenha sido rodado no banco remoto.
    """
    try:
        from django.db import connection
        with connection.cursor() as cursor:
            if connection.vendor == 'postgresql':
                cursor.execute("ALTER TABLE estoque_pagamentoassinatura ADD COLUMN IF NOT EXISTS mp_order_id varchar(150);")
                cursor.execute("CREATE INDEX IF NOT EXISTS estoque_pagamentoassinatura_mp_order_id_idx ON estoque_pagamentoassinatura(mp_order_id);")
            elif connection.vendor == 'sqlite':
                cursor.execute("PRAGMA table_info(estoque_pagamentoassinatura);")
                cols = [row[1] for row in cursor.fetchall()]
                if 'mp_order_id' not in cols:
                    cursor.execute("ALTER TABLE estoque_pagamentoassinatura ADD COLUMN mp_order_id varchar(150);")
    except Exception as e:
        logger.warning(f"[Garantia Coluna] Aviso ao verificar/criar coluna mp_order_id: {e}")


@login_required
def configurar_modulos(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        messages.error(request, "Empresa não vinculada ao seu usuário.")
        return redirect('dashboard')

    userprofile = getattr(request.user, 'userprofile', None)
    if not (userprofile and userprofile.e_dono) and not request.user.is_superuser:
        messages.error(request, "Acesso restrito. Apenas o proprietário ou administrador da empresa pode ativar ou desativar módulos.")
        return redirect('dashboard')

    config = empresa.configuracao

    if request.method == 'POST':
        form = ConfiguracaoModulosForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(
                request,
                "Configurações de módulos salvas com sucesso! A interface e as permissões foram atualizadas para todos os usuários da empresa."
            )
            return redirect('configurar_modulos')
    else:
        form = ConfiguracaoModulosForm(instance=config)

    return render(request, 'estoque/configurar_modulos.html', {
        'form': form,
        'config': config,
        'empresa': empresa,
    })


@login_required
def minha_assinatura(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    _garantir_coluna_order_id()

    # Sincroniza pagamentos pendentes recentes desta empresa com a API do Mercado Pago
    try:
        sincronizar_pagamentos_pendentes(empresa=empresa)
    except Exception as e:
        logger.warning(f"[Minha Assinatura] Erro ao sincronizar pagamentos: {e}")

    # Status e histórico de pagamentos
    try:
        pagamentos = empresa.pagamentos_assinatura.all().order_by('-data_criacao')[:10]
    except Exception:
        _garantir_coluna_order_id()
        pagamentos = empresa.pagamentos_assinatura.all().order_by('-data_criacao')[:10]
    
    # Feedback e ativação de retorno oficial do Mercado Pago (Back URLs)
    status_mp = (request.GET.get('status_mp') or request.GET.get('status') or request.GET.get('collection_status') or '').lower()
    payment_id = request.GET.get('payment_id') or request.GET.get('collection_id')
    merchant_order_id = request.GET.get('merchant_order_id')
    order_id = merchant_order_id or request.GET.get('order_id')
    preference_id = request.GET.get('preference_id')

    if status_mp in ('aprovado', 'approved'):
        pagamento_confirmado = False
        valor_aprovado = VALOR_ASSINATURA_PADRAO
        id_operacao_real = payment_id
        pref_id_real = preference_id
        order_id_real = order_id

        # [SEGURANÇA] Validação estrita: Nunca aprovar apenas por parâmetros GET na URL.
        # Devemos checar na API do Mercado Pago se a transação realmente existe,
        # se está com status 'approved'/'paid' e se pertence a esta empresa.
        if is_mercadopago_configured():
            if payment_id:
                dados_pay = consultar_pagamento_mp(payment_id)
                if dados_pay:
                    detalhes = extrair_detalhes_transacao_mp(dados_payment=dados_pay)
                    ref = detalhes['external_reference']
                    if detalhes['status'] in ('approved', 'accredited') and str(ref) == str(empresa.id):
                        pagamento_confirmado = True
                        id_operacao_real = detalhes['payment_id'] or payment_id
                        order_id_real = detalhes['order_id'] or order_id_real
                        valor_aprovado = Decimal(str(detalhes['valor'] or VALOR_ASSINATURA_PADRAO))

                        if order_id_real and not pref_id_real:
                            dados_ord = consultar_order_mp(order_id_real)
                            if dados_ord:
                                ord_det = extrair_detalhes_transacao_mp(dados_order=dados_ord)
                                pref_id_real = ord_det['preference_id'] or pref_id_real

            if not pagamento_confirmado and order_id_real:
                dados_ord = consultar_order_mp(order_id_real)
                if dados_ord:
                    detalhes_ord = extrair_detalhes_transacao_mp(dados_order=dados_ord)
                    ref = detalhes_ord['external_reference']
                    if detalhes_ord['status'] in ('closed', 'processed', 'paid', 'approved', 'accredited') and str(ref) == str(empresa.id):
                        pagamento_confirmado = True
                        id_operacao_real = detalhes_ord['payment_id'] or id_operacao_real or order_id_real
                        pref_id_real = detalhes_ord['preference_id'] or pref_id_real
                        valor_aprovado = Decimal(str(detalhes_ord['valor'] or VALOR_ASSINATURA_PADRAO))
        elif settings.DEBUG:
            ids_busca = [i for i in [order_id, preference_id, payment_id] if i]
            if ids_busca:
                pag_pend = PagamentoAssinatura.objects.filter(
                    empresa=empresa,
                    status='PENDENTE'
                ).filter(
                    Q(mp_preference_id__in=ids_busca) |
                    Q(mp_payment_id__in=ids_busca) |
                    Q(mp_order_id__in=ids_busca)
                ).first()
                if pag_pend:
                    pagamento_confirmado = True
                    valor_aprovado = pag_pend.valor

        if pagamento_confirmado:
            processar_aprovacao_assinatura(
                empresa=empresa,
                payment_id=id_operacao_real,
                preference_id=pref_id_real,
                order_id=order_id_real,
                metodo='MERCADO_PAGO',
                valor=valor_aprovado,
                dias=30,
                observacoes="Aprovado no retorno do checkout Mercado Pago (Verificado)"
            )
            messages.success(request, "Pagamento aprovado e verificado com sucesso! Sua assinatura de 30 dias está ativa.")
        else:
            logger.warning(
                f"[Segurança] Retorno com status '{status_mp}' não pôde ser verificado para empresa {empresa.id} (pay_id={payment_id}, ord_id={order_id})."
            )
            messages.info(request, "Seu pagamento foi recebido e está em processamento pelo Mercado Pago. A liberação será concluída automaticamente.")
    elif status_mp in ('pendente', 'pending', 'in_process'):
        messages.info(request, "Seu pagamento está em análise ou aguardando compensação do Pix.")
    elif status_mp in ('falha', 'rejected', 'cancelled'):
        messages.error(request, "O pagamento não foi concluído ou foi cancelado. Tente novamente ou use outra forma de pagamento.")

    mp_configurado = is_mercadopago_configured()

    contexto = {
        'empresa': empresa,
        'pagamentos': pagamentos,
        'valor_padrao': VALOR_ASSINATURA_PADRAO,
        'mp_configurado': mp_configurado,
        'bloqueado': request.GET.get('bloqueado') or request.GET.get('expirado'),
    }
    return render(request, 'estoque/minha_assinatura.html', contexto)


@login_required
def iniciar_checkout_mercadopago(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    # Cria preferência oficial no Mercado Pago (Checkout Pro)
    resultado = criar_preferencia_assinatura(empresa, request)
    if not resultado or not resultado.get('init_point'):
        messages.error(
            request,
            "Não foi possível iniciar o checkout do Mercado Pago no momento. Verifique suas credenciais ou tente novamente em instantes."
        )
        return redirect('minha_assinatura')

    pref_id = resultado.get('id')
    url_destino = resultado.get('init_point')

    # Registra a intenção de pagamento pendente
    PagamentoAssinatura.objects.create(
        empresa=empresa,
        valor=VALOR_ASSINATURA_PADRAO,
        metodo='MERCADO_PAGO',
        status='PENDENTE',
        mp_order_id=pref_id if (pref_id and str(pref_id).startswith('ORD')) else None,
        mp_preference_id=pref_id,
        mp_init_point=url_destino,
        observacoes="Iniciou checkout no Mercado Pago"
    )

    return redirect(url_destino)


@login_required
def simular_pagamento_mp(request):
    """
    Simulação rápida para ambiente de desenvolvimento/testes
    sem necessidade de credenciais de produção do Mercado Pago.
    [SEGURANÇA] Bloqueado estritamente para usuários comuns.
    """
    if not request.user.is_superuser:
        raise Http404("Modo de simulação indisponível.")

    empresa_id = request.GET.get('empresa_id')
    if empresa_id:
        if not request.user.is_superuser:
            raise Http404("Apenas o Superadministrador pode simular pagamentos para outras empresas.")
        empresa = get_object_or_404(Empresa, id=empresa_id)
    else:
        empresa = get_empresa_usuario(request.user)

    if not empresa:
        return redirect('cadastro_saas')

    processar_aprovacao_assinatura(
        empresa=empresa,
        metodo='SIMULACAO',
        valor=Decimal('0.00'),
        dias=30,
        observacoes='Pagamento de demonstração / simulação aprovado'
    )
    messages.success(request, f"Pagamento simulado com sucesso! A empresa '{empresa.nome}' agora possui 30 dias de assinatura ativa.")
    return redirect('minha_assinatura')


@csrf_exempt
def webhook_mercadopago(request):
    """
    Webhook do Mercado Pago (Orders API e Payments API).
    Recebe eventos de aprovação em tempo real e ativa a assinatura automaticamente.
    Valida a assinatura criptográfica x-signature se MERCADO_PAGO_WEBHOOK_SECRET estiver configurado.
    Retorna sempre HTTP 200 OK dentro da tolerância exigida pelo Mercado Pago (22s).
    """
    if request.method not in ('POST', 'GET'):
        return HttpResponse(status=405)

    # [SEGURANÇA] Proteção contra DoS: limita tamanho máximo do payload a 64KB
    if len(request.body) > 65536:
        return HttpResponse("Payload too large", status=400)

    # [SEGURANÇA] Rate limiting por IP no webhook: máximo de 120 requisições por minuto por IP
    ip_cliente = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR')
    chave_cache = f"rl_webhook_{ip_cliente}"
    tentativas = cache.get(chave_cache, 0)
    if tentativas >= 120:
        logger.warning(f"[MercadoPago Webhook] Limite de requisições excedido pelo IP {ip_cliente}")
        return HttpResponse("Too Many Requests", status=429)
    cache.set(chave_cache, tentativas + 1, timeout=60)

    secret = getattr(settings, 'MERCADO_PAGO_WEBHOOK_SECRET', '').strip()
    if secret:
        if not verificar_assinatura_webhook(request, secret):
            logger.warning("[MercadoPago Webhook] Assinatura HMAC inválida recebida.")
            return HttpResponse("Assinatura inválida", status=401)

    topic = request.GET.get('topic') or request.GET.get('type')
    resource_id = request.GET.get('id') or request.GET.get('data.id')

    if not resource_id and request.body:
        try:
            body_data = json.loads(request.body.decode('utf-8'))
            topic = topic or body_data.get('type') or body_data.get('action')
            resource_id = body_data.get('data', {}).get('id') or body_data.get('id')
        except Exception:
            pass

    if resource_id:
        resource_id_str = str(resource_id).strip()
        # [SEGURANÇA] Sanitização do resource_id para prevenir injeção
        if not re.match(r'^[a-zA-Z0-9_\-\.]{1,80}$', resource_id_str):
            return HttpResponse("ID inválido", status=400)

        # 1. Notificação de Order / Merchant Order
        if (topic and 'order' in str(topic).lower()) or resource_id_str.startswith('ORD'):
            dados_order = consultar_order_mp(resource_id_str)
            if dados_order:
                detalhes = extrair_detalhes_transacao_mp(dados_order=dados_order)
                order_status = detalhes['status']
                ref_externa = detalhes['external_reference']
                valor_final = Decimal(str(detalhes['valor'] or VALOR_ASSINATURA_PADRAO))
                if order_status in ('closed', 'processed', 'paid', 'approved', 'accredited') and ref_externa:
                    try:
                        empresa = Empresa.objects.get(id=int(ref_externa))
                        processar_aprovacao_assinatura(
                            empresa=empresa,
                            payment_id=detalhes['payment_id'],
                            preference_id=detalhes['preference_id'],
                            order_id=detalhes['order_id'] or resource_id_str,
                            metodo='MERCADO_PAGO',
                            valor=valor_final,
                            dias=30,
                            observacoes=f"Aprovado via Webhook Mercado Pago (Status: {order_status})"
                        )
                    except (Empresa.DoesNotExist, ValueError, TypeError):
                        pass
        else:
            # 2. Notificação de Payment (v1/payments)
            dados_pagamento = consultar_pagamento_mp(resource_id_str)
            if dados_pagamento:
                detalhes = extrair_detalhes_transacao_mp(dados_payment=dados_pagamento)

                # Se temos order_id e não temos preference_id, consulta a order para vincular a preference
                if detalhes['order_id'] and not detalhes['preference_id']:
                    dados_order = consultar_order_mp(detalhes['order_id'])
                    if dados_order:
                        ord_det = extrair_detalhes_transacao_mp(dados_order=dados_order)
                        detalhes['preference_id'] = ord_det['preference_id']

                status_pay = detalhes['status']
                ref_externa = detalhes['external_reference']
                valor_final = Decimal(str(detalhes['valor'] or VALOR_ASSINATURA_PADRAO))

                if status_pay in ('approved', 'accredited') and ref_externa:
                    try:
                        empresa = Empresa.objects.get(id=int(ref_externa))
                        processar_aprovacao_assinatura(
                            empresa=empresa,
                            payment_id=detalhes['payment_id'] or resource_id_str,
                            preference_id=detalhes['preference_id'],
                            order_id=detalhes['order_id'],
                            metodo='MERCADO_PAGO',
                            valor=valor_final,
                            dias=30,
                            observacoes=f"Aprovado via Webhook Mercado Pago (Status: {status_pay})"
                        )
                    except (Empresa.DoesNotExist, ValueError, TypeError):
                        pass

    return HttpResponse("OK", status=200)


# =============================================================================
# 16. PAINEL SUPERADMIN DE ASSINATURAS & GESTÃO DE USUÁRIOS
# =============================================================================

@login_required
def painel_superadmin_assinaturas(request):
    if not request.user.is_superuser:
        raise Http404("Acesso restrito ao Superadministrador.")

    _garantir_coluna_order_id()

    # Sincroniza pagamentos pendentes recentes de todas as empresas com o Mercado Pago
    try:
        sincronizar_pagamentos_pendentes()
    except Exception as e:
        logger.warning(f"[Superadmin Assinaturas] Erro ao sincronizar pagamentos pendentes: {e}")

    query = request.GET.get('q', '').strip()
    filtro_status = request.GET.get('status', 'todos')

    empresas = Empresa.objects.all().order_by('-data_criacao')

    # Métricas Gerais
    total_empresas = Empresa.objects.count()
    total_ativas = Empresa.objects.filter(status_assinatura='ATIVA').count()
    total_trial = Empresa.objects.filter(status_assinatura='TRIAL').count()
    total_vencidas = Empresa.objects.filter(status_assinatura__in=['VENCIDA', 'CANCELADA']).count()
    
    try:
        receita_total = PagamentoAssinatura.objects.filter(
            status='APROVADO'
        ).exclude(
            metodo__in=['MANUAL_ADMIN', 'SIMULACAO', 'CORTESIA']
        ).aggregate(total=Sum('valor'))['total'] or Decimal('0.00')
    except Exception:
        _garantir_coluna_order_id()
        receita_total = Decimal('0.00')

    # Filtros
    if query:
        empresas = empresas.filter(
            Q(nome__icontains=query) |
            Q(cnpj__icontains=query) |
            Q(userprofile__user__email__icontains=query) |
            Q(userprofile__user__first_name__icontains=query)
        ).distinct()

    if filtro_status == 'ativas':
        empresas = empresas.filter(status_assinatura='ATIVA')
    elif filtro_status == 'trial':
        empresas = empresas.filter(status_assinatura='TRIAL')
    elif filtro_status == 'vencidas':
        empresas = empresas.filter(status_assinatura__in=['VENCIDA', 'CANCELADA'])
    elif filtro_status == 'bloqueadas':
        empresas = empresas.filter(ativo=False)

    # Paginação
    paginator = Paginator(empresas, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    # Últimos pagamentos aprovados do sistema (exibe até 20 transações mais recentes)
    try:
        ultimos_pagamentos = PagamentoAssinatura.objects.select_related('empresa').order_by('-data_criacao')[:20]
    except Exception:
        _garantir_coluna_order_id()
        ultimos_pagamentos = []

    contexto = {
        'page_obj': page_obj,
        'query': query,
        'filtro_status': filtro_status,
        'total_empresas': total_empresas,
        'total_ativas': total_ativas,
        'total_trial': total_trial,
        'total_vencidas': total_vencidas,
        'receita_total': receita_total,
        'ultimos_pagamentos': ultimos_pagamentos,
        'mp_configurado': is_mercadopago_configured(),
    }
    return render(request, 'estoque/superadmin_assinaturas.html', contexto)


@login_required
def prorrogar_trial_superadmin(request, pk):
    if not request.user.is_superuser:
        raise Http404("Acesso restrito.")
    if request.method == 'POST':
        empresa = get_object_or_404(Empresa, pk=pk)
        try:
            dias = int(request.POST.get('dias', 3))
        except ValueError:
            dias = 3

        agora = timezone.now()
        if empresa.trial_fim and empresa.trial_fim > agora:
            empresa.trial_fim += timedelta(days=dias)
        else:
            empresa.trial_fim = agora + timedelta(days=dias)

        empresa.status_assinatura = 'TRIAL'
        empresa.ativo = True
        empresa.save(update_fields=['trial_fim', 'status_assinatura', 'ativo'])
        messages.success(request, f"Período de testes da empresa '{empresa.nome}' prorrogado em +{dias} dias!")

    return redirect('painel_superadmin_assinaturas')


@login_required
def ativar_assinatura_superadmin(request, pk):
    if not request.user.is_superuser:
        raise Http404("Acesso restrito.")
    if request.method == 'POST':
        empresa = get_object_or_404(Empresa, pk=pk)
        try:
            dias = int(request.POST.get('dias', 30))
        except ValueError:
            dias = 30

        processar_aprovacao_assinatura(
            empresa=empresa,
            metodo='MANUAL_ADMIN',
            valor=Decimal('0.00'),
            dias=dias,
            observacoes=f"Ativação manual concedida pelo Superadmin {request.user.username}"
        )
        messages.success(request, f"Assinatura da empresa '{empresa.nome}' ativada com sucesso por +{dias} dias!")

    return redirect('painel_superadmin_assinaturas')


@login_required
def toggle_bloqueio_empresa_superadmin(request, pk):
    if not request.user.is_superuser:
        raise Http404("Acesso restrito.")
    if request.method == 'POST':
        empresa = get_object_or_404(Empresa, pk=pk)
        empresa.ativo = not empresa.ativo
        empresa.save(update_fields=['ativo'])
        status_txt = "desbloqueada e liberada" if empresa.ativo else "bloqueada com sucesso"
        messages.success(request, f"Empresa '{empresa.nome}' {status_txt}.")

    return redirect('painel_superadmin_assinaturas')


@login_required
def salvar_order_id_pagamento_superadmin(request, pk):
    """
    Permite ao Superadmin salvar ou atualizar manualmente o Order ID completo do Mercado Pago
    (ex: ORDTST01M3A2C8WFYB52ARVXW4G3Y6D5) diretamente na tabela de transações de assinatura.
    """
    if not request.user.is_superuser:
        raise Http404("Acesso restrito.")
    if request.method == 'POST':
        pagamento = get_object_or_404(PagamentoAssinatura, pk=pk)
        order_id = request.POST.get('order_id', '').strip()
        if order_id:
            pagamento.mp_order_id = order_id
            pagamento.save(update_fields=['mp_order_id'])

            # Se a transação estiver pendente e o Mercado Pago estiver configurado,
            # verifica se já foi aprovada/paga na API de Orders do Mercado Pago
            if pagamento.status == 'PENDENTE' and is_mercadopago_configured():
                dados = consultar_order_mp(order_id)
                if dados and dados.get('status') in ('closed', 'processed', 'paid', 'approved'):
                    real_pay_id = order_id
                    if dados.get('transactions', {}).get('payments'):
                        first_pay = dados['transactions']['payments'][0]
                        real_pay_id = str(first_pay.get('reference_id') or first_pay.get('id') or order_id)
                    processar_aprovacao_assinatura(
                        empresa=pagamento.empresa,
                        payment_id=real_pay_id,
                        preference_id=order_id,
                        order_id=order_id,
                        metodo='MERCADO_PAGO',
                        valor=pagamento.valor,
                        dias=pagamento.dias_concedidos,
                        observacoes=f"Aprovado após vínculo manual do Order ID {order_id}"
                    )
                    messages.success(request, f"Order ID '{order_id}' salvo e pagamento APROVADO com sucesso via Mercado Pago!")
                    return redirect('painel_superadmin_assinaturas')

            messages.success(request, f"Order ID '{order_id}' salvo com sucesso para a transação #{pagamento.id} ({pagamento.empresa.nome})!")
        else:
            pagamento.mp_order_id = None
            pagamento.save(update_fields=['mp_order_id'])
            messages.info(request, f"Order ID removido da transação #{pagamento.id}.")

    return redirect('painel_superadmin_assinaturas')


@login_required
def executar_migracoes_superadmin(request):
    """
    Permite ao Superadministrador disparar o comando 'python manage.py migrate'
    diretamente pelo painel web com relatório visual detalhado em formato de console/terminal.
    Crucial em plataformas serverless (como Vercel) onde não existe terminal SSH
    e migrações de banco não são executadas automaticamente no deploy.
    """
    if not request.user.is_superuser:
        raise Http404("Acesso restrito ao Superadministrador.")

    import io
    from django.core.management import call_command

    out = io.StringIO()
    err = io.StringIO()
    sucesso = True

    try:
        call_command('migrate', interactive=False, stdout=out, stderr=err)
        output_texto = out.getvalue()
        if not output_texto.strip():
            output_texto = "Nenhuma migração pendente. O banco de dados já está 100% atualizado."
        messages.success(request, "Migrações do banco de dados verificadas e aplicadas com sucesso!")
    except Exception as e:
        sucesso = False
        output_texto = f"Erro durante a execução de 'manage.py migrate':\n{e}\n{err.getvalue()}"
        messages.error(request, f"Falha ao aplicar migrações: {e}")

    contexto = {
        'sucesso': sucesso,
        'output': output_texto,
    }
    return render(request, 'estoque/superadmin_migracoes.html', contexto)


@login_required
def iniciar_checkout_teste_superadmin(request):
    """
    Inicia um checkout oficial do Mercado Pago no valor de R$ 1,00
    para testes de homologação com cartão real ou Pix em produção.
    Acesso restrito ao Superadministrador.
    """
    if not request.user.is_superuser:
        raise Http404("Acesso restrito ao Superadministrador.")

    empresa = get_empresa_usuario(request.user)
    if not empresa:
        empresa = Empresa.objects.first()

    if not empresa:
        messages.error(request, "Nenhuma empresa cadastrada no sistema para vincular ao teste.")
        return redirect('painel_superadmin_assinaturas')

    resultado = criar_preferencia_assinatura(
        empresa=empresa,
        request=request,
        valor=Decimal('1.00'),
        dias=1,
        custom_title="Teste Real Produção JGTECH - R$ 1,00"
    )

    if not resultado or not resultado.get('init_point'):
        messages.error(request, "Não foi possível gerar a ordem de pagamento de R$ 1,00 no Mercado Pago. Verifique as credenciais.")
        return redirect('painel_superadmin_assinaturas')

    order_id = resultado.get('order_id') or resultado.get('id')
    PagamentoAssinatura.objects.create(
        empresa=empresa,
        valor=Decimal('1.00'),
        metodo='MERCADO_PAGO',
        status='PENDENTE',
        mp_preference_id=resultado.get('id'),
        mp_order_id=order_id,
        mp_init_point=resultado.get('init_point'),
        dias_concedidos=1,
        observacoes="Teste de Pagamento Real R$ 1,00 (Superadmin Produção)"
    )

    return redirect(resultado['init_point'])




# =============================================================================
# 15. ORÇAMENTOS / PRÉ-VENDA
# Orçamento NÃO baixa estoque nem gera financeiro; só vira venda pelo PDV.
# =============================================================================
from django.views.decorators.http import require_POST
from .models import Orcamento, ItemOrcamento
from decimal import ROUND_HALF_UP

_LIMITE_VALOR_ORCAMENTO = Decimal('99999999.99')   # max_digits=10, decimal_places=2
_LIMITE_QTD_ORCAMENTO = 1000000
_CASAS_PRECO_ORCAMENTO = 4   # preço unitário aceita até 4 casas (ex.: 41,3333); demais valores, 2


def _decimal_orcamento(valor, nome_campo, casas=2):
    """
    Converte texto/número para Decimal finito. Nunca usa float. Aceita vírgula.
    `casas` define o arredondamento (ROUND_HALF_UP): 2 para valores totais, 4 para o preço unitário.
    """
    passo = Decimal(1).scaleb(-casas)
    texto = str(valor if valor is not None else '').strip().replace(',', '.')
    if not texto:
        return Decimal(0).quantize(passo)
    # [SEGURANÇA] Texto longo demais nunca é um valor monetário legítimo.
    if len(texto) > 40:
        raise ValueError(f"Valor inválido em '{nome_campo}'.")
    try:
        numero = Decimal(texto)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Valor inválido em '{nome_campo}'.")
    if not numero.is_finite():
        raise ValueError(f"Valor inválido em '{nome_campo}'.")
    # [SEGURANÇA] Limite ANTES do quantize: números como 1e30 estouram a precisão
    # do Decimal (InvalidOperation) e os campos do banco têm max_digits=10.
    # copy_abs() não arredonda pelo contexto; abs() levanta decimal.Overflow com 1e999999999.
    if numero.copy_abs() > _LIMITE_VALOR_ORCAMENTO:
        raise ValueError(f"Valor muito alto em '{nome_campo}'.")
    try:
        return numero.quantize(passo, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError(f"Valor inválido em '{nome_campo}'.")


def _parse_produto_id_orcamento(valor):
    """
    [SEGURANÇA] Converte o produto_id do JSON em int positivo, sem 500.
    Aceita int (não bool), float inteiro finito e string só de dígitos ASCII.
    """
    if isinstance(valor, bool):
        raise ValueError("Produto inválido na lista de itens.")
    if isinstance(valor, int):
        numero = valor
    elif isinstance(valor, float):
        if not valor.is_integer():   # False para inf e nan
            raise ValueError("Produto inválido na lista de itens.")
        numero = int(valor)
    elif isinstance(valor, str):
        texto = valor.strip()
        if not texto or len(texto) > 18 or not (texto.isascii() and texto.isdigit()):
            raise ValueError("Produto inválido na lista de itens.")
        numero = int(texto)
    else:
        raise ValueError("Produto inválido na lista de itens.")
    if numero <= 0 or numero > 9223372036854775807:
        raise ValueError("Produto inválido na lista de itens.")
    return numero


def _pode_gerir_orcamento(user, orcamento):
    """[SEGURANÇA] Gerir (editar, converter, renovar, cancelar): dono da empresa, quem criou o orçamento ou superusuário."""
    if user.is_superuser:
        return True
    perfil = getattr(user, 'userprofile', None)
    if perfil and perfil.e_dono:
        return True
    return orcamento.usuario_id is not None and orcamento.usuario_id == user.id


def _validar_dados_orcamento(request, empresa, validade_atual=None, edicao=False):
    """
    Lê e valida o POST do formulário de orçamento.
    Retorna (dados, itens_validados). Levanta ValueError com mensagem amigável.
    """
    from datetime import datetime as _dt
    import json as _json

    try:
        itens_brutos = _json.loads(request.POST.get('itens_json') or '[]')
    except (ValueError, TypeError):
        raise ValueError("Lista de itens inválida.")
    if not isinstance(itens_brutos, list) or not itens_brutos:
        raise ValueError("Adicione ao menos um produto ao orçamento.")
    if len(itens_brutos) > 200:
        raise ValueError("Limite de 200 itens por orçamento.")

    # [SEGURANÇA] Produtos sempre buscados dentro da empresa do usuário.
    ids = []
    for item in itens_brutos:
        if not isinstance(item, dict):
            raise ValueError("Item inválido na lista.")
        try:
            ids.append(_parse_produto_id_orcamento(item.get('produto_id')))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Produto inválido na lista de itens.")
    produtos = {p.id: p for p in Produto.objects.filter(id__in=set(ids), empresa=empresa, ativo=True)}

    itens = []
    subtotal = Decimal('0.00')
    for idx, item in enumerate(itens_brutos, 1):
        produto = produtos.get(ids[idx - 1])
        if not produto:
            raise ValueError(f"Produto do item #{idx} não encontrado ou inativo.")
        texto_qtd = str(item.get('quantidade')).strip().replace(',', '.')
        # [SEGURANÇA] Texto longo demais não é quantidade legítima.
        if len(texto_qtd) > 40:
            raise ValueError(f"Quantidade inválida no item #{idx}.")
        try:
            qtd_dec = Decimal(texto_qtd)
        except (InvalidOperation, AttributeError, ValueError):
            raise ValueError(f"Quantidade inválida no item #{idx}.")
        if not qtd_dec.is_finite() or qtd_dec <= 0:
            raise ValueError(f"A quantidade do item #{idx} deve ser um número inteiro maior que zero.")
        # [SEGURANÇA] Limite ANTES de int()/to_integral_value(): converter 1e1000000
        # em int trava o worker por segundos (DoS).
        if qtd_dec > _LIMITE_QTD_ORCAMENTO:
            raise ValueError(f"Quantidade muito alta no item #{idx}.")
        if qtd_dec != qtd_dec.to_integral_value():
            raise ValueError(f"A quantidade do item #{idx} deve ser um número inteiro maior que zero.")
        qtd = int(qtd_dec)
        preco = _decimal_orcamento(item.get('preco_unitario'), f"preço do item #{idx}", casas=_CASAS_PRECO_ORCAMENTO)
        if preco < 0:
            raise ValueError(f"O preço do item #{idx} não pode ser negativo.")
        total_bruto = item.get('total_item')
        if total_bruto is None or str(total_bruto).strip() == '':
            sub = (preco * qtd).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            # "Total do item" informado: é a verdade do item; o unitário (4 casas) é derivado.
            sub = _decimal_orcamento(total_bruto, f"total do item #{idx}")
            if sub < 0:
                raise ValueError(f"O total do item #{idx} não pode ser negativo.")
            if sub > _LIMITE_VALOR_ORCAMENTO:
                raise ValueError(f"Valor muito alto no item #{idx}.")
            preco = (sub / qtd).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        if preco > _LIMITE_VALOR_ORCAMENTO or sub > _LIMITE_VALOR_ORCAMENTO:
            raise ValueError(f"Valor muito alto no item #{idx}.")
        subtotal += sub
        if subtotal > _LIMITE_VALOR_ORCAMENTO:
            raise ValueError("O subtotal do orçamento excede o limite permitido.")
        itens.append({'produto': produto, 'quantidade': qtd, 'preco_unitario': preco, 'subtotal': sub})

    desconto = _decimal_orcamento(request.POST.get('desconto'), 'desconto')
    adicional = _decimal_orcamento(request.POST.get('valor_adicional'), 'acréscimo')
    if desconto < 0 or adicional < 0:
        raise ValueError("Desconto e acréscimo não podem ser negativos.")
    if desconto > _LIMITE_VALOR_ORCAMENTO or adicional > _LIMITE_VALOR_ORCAMENTO:
        raise ValueError("Desconto ou acréscimo excede o limite permitido.")
    if desconto > subtotal:
        raise ValueError("O desconto não pode ser maior que o subtotal do orçamento.")
    if subtotal - desconto + adicional > _LIMITE_VALOR_ORCAMENTO:
        raise ValueError("O valor total do orçamento excede o limite permitido.")

    descricao_adicional = (request.POST.get('descricao_adicional') or '').strip()[:100]
    if adicional > 0 and not descricao_adicional:
        descricao_adicional = "Frete / Acréscimo"

    cliente = None
    cliente_id = (request.POST.get('cliente_id') or '').strip()
    if cliente_id:
        try:
            cliente = Cliente.objects.filter(id=int(cliente_id), empresa=empresa).first()
        except ValueError:
            cliente = None
        if not cliente:
            raise ValueError("Cliente não encontrado.")

    nome_avulso = (request.POST.get('cliente_nome_avulso') or '').strip()[:150]
    if cliente:
        nome_avulso = ''

    validade = None
    validade_txt = (request.POST.get('validade_ate') or '').strip()
    if validade_txt:
        try:
            validade = _dt.strptime(validade_txt, '%Y-%m-%d').date()
        except ValueError:
            raise ValueError("Data de validade inválida.")
        if validade < timezone.localdate() and validade != validade_atual:
            raise ValueError("A validade não pode ser anterior a hoje.")
    elif edicao:
        validade = None   # em edição, campo vazio = orçamento sem prazo de validade

    observacoes = (request.POST.get('observacoes') or '').strip()[:2000]

    dados = {
        'cliente': cliente,
        'cliente_nome_avulso': nome_avulso,
        'validade_ate': validade,
        'desconto': desconto,
        'valor_adicional': adicional,
        'descricao_adicional': descricao_adicional,
        'observacoes': observacoes,
    }
    return dados, itens


def _contexto_form_orcamento(request, empresa, orcamento, estado):
    """Monta o contexto do formulário (produtos ativos, clientes e estado inicial)."""
    # Mesmo critério do PDV: TODO produto ativo da empresa pode ser orçado. Os marcados
    # "para venda" aparecem primeiro; os demais (preço de tabela 0) têm o preço digitado.
    produtos = Produto.objects.filter(empresa=empresa, ativo=True).order_by('-disponivel_venda', 'nome')
    produtos_json = [{
        'id': p.id,
        'nome': p.nome,
        'sku': p.sku or '',
        'unidade': p.unidade,
        'preco_venda': str(p.preco_venda or Decimal('0.00')),
        'para_venda': bool(p.disponivel_venda),
    } for p in produtos]

    filtro_clientes = Q(ativo=True)
    if orcamento and orcamento.cliente_id:
        filtro_clientes |= Q(pk=orcamento.cliente_id)
    clientes = Cliente.objects.filter(empresa=empresa).filter(filtro_clientes).order_by('nome')

    return {
        'orcamento': orcamento,
        'produtos_json': produtos_json,
        'clientes': clientes,
        'estado_json': estado,
        'hoje': timezone.localdate(),
    }


def _estado_inicial_orcamento(orcamento):
    if not orcamento:
        return {
            'cliente_id': '', 'cliente_nome_avulso': '', 'validade_ate': '',
            'desconto': '0.00', 'valor_adicional': '0.00', 'descricao_adicional': '',
            'observacoes': '', 'itens': [],
        }
    return {
        'cliente_id': str(orcamento.cliente_id or ''),
        'cliente_nome_avulso': orcamento.cliente_nome_avulso,
        'validade_ate': orcamento.validade_ate.isoformat() if orcamento.validade_ate else '',
        'desconto': str(orcamento.desconto),
        'valor_adicional': str(orcamento.valor_adicional),
        'descricao_adicional': orcamento.descricao_adicional,
        'observacoes': orcamento.observacoes,
        'itens': [{
            'produto_id': i.produto_id,
            'nome': i.nome_exibicao,
            'quantidade': i.quantidade,
            'preco_unitario': str(i.preco_unitario),
            'subtotal': str(i.subtotal),
        } for i in orcamento.itens.select_related('produto').all()],
    }


def _estado_a_partir_do_post(request):
    """Preserva o que o usuário digitou quando a validação falha."""
    import json as _json
    try:
        itens = _json.loads(request.POST.get('itens_json') or '[]')
        if not isinstance(itens, list):
            itens = []
    except (ValueError, TypeError):
        itens = []
    itens_ok = []
    for i in itens:
        if isinstance(i, dict):
            itens_ok.append({
                'produto_id': i.get('produto_id'),
                'nome': str(i.get('nome', ''))[:150],
                'quantidade': i.get('quantidade'),
                'preco_unitario': i.get('preco_unitario'),
                'total_item': i.get('total_item'),
            })
    return {
        'cliente_id': request.POST.get('cliente_id', ''),
        'cliente_nome_avulso': request.POST.get('cliente_nome_avulso', ''),
        'validade_ate': request.POST.get('validade_ate', ''),
        'desconto': request.POST.get('desconto', '0.00'),
        'valor_adicional': request.POST.get('valor_adicional', '0.00'),
        'descricao_adicional': request.POST.get('descricao_adicional', ''),
        'observacoes': request.POST.get('observacoes', ''),
        'itens': itens_ok,
    }


@login_required
@requer_modulo('modulo_vendas_pdv')
def lista_orcamentos(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    query = request.GET.get('q', '').strip()
    status_filtro = request.GET.get('status', '').strip().upper()
    hoje = timezone.localdate()

    orcamentos = Orcamento.objects.filter(empresa=empresa).select_related('cliente', 'usuario')

    if query:
        orcamentos = orcamentos.filter(
            Q(codigo__icontains=query) |
            Q(cliente__nome__icontains=query) |
            Q(cliente_nome_avulso__icontains=query) |
            Q(observacoes__icontains=query)
        )

    # Expiração é calculada pela data (não há tarefa agendada que atualize o status).
    if status_filtro == 'ABERTO':
        orcamentos = orcamentos.filter(status='ABERTO').filter(
            Q(validade_ate__isnull=True) | Q(validade_ate__gte=hoje)
        )
    elif status_filtro == 'EXPIRADO':
        orcamentos = orcamentos.filter(
            Q(status='EXPIRADO') | Q(status='ABERTO', validade_ate__lt=hoje)
        )
    elif status_filtro in ('CONVERTIDO', 'CANCELADO'):
        orcamentos = orcamentos.filter(status=status_filtro)
    else:
        status_filtro = ''

    orcamentos = orcamentos.order_by('-data_criacao', '-pk')
    paginator = Paginator(orcamentos, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'estoque/lista_orcamentos.html', {
        'page_obj': page_obj,
        'query': query,
        'status_filtro': status_filtro,
        'total_resultados': paginator.count,
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def criar_orcamento(request):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    estado = _estado_inicial_orcamento(None)
    erro = None

    if request.method == 'POST':
        try:
            dados, itens = _validar_dados_orcamento(request, empresa)
            with transaction.atomic():
                orcamento = Orcamento(empresa=empresa, usuario=request.user, **dados)
                orcamento.save()
                ItemOrcamento.objects.bulk_create([
                    ItemOrcamento(
                        orcamento=orcamento, produto=i['produto'], nome_produto=i['produto'].nome[:150],
                        quantidade=i['quantidade'], preco_unitario=i['preco_unitario'], subtotal=i['subtotal'],
                    ) for i in itens
                ])
                orcamento.recalcular_totais()
            messages.success(request, f"Orçamento {orcamento.codigo} salvo com sucesso.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
        except ValueError as exc:
            erro = str(exc)
            estado = _estado_a_partir_do_post(request)

    contexto = _contexto_form_orcamento(request, empresa, None, estado)
    contexto.update({'modo': 'novo', 'erro': erro})
    return render(request, 'estoque/form_orcamento.html', contexto)


@login_required
@requer_modulo('modulo_vendas_pdv')
def editar_orcamento(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')

    # [SEGURANÇA] Isolamento por empresa.
    orcamento = get_object_or_404(Orcamento, pk=pk, empresa=empresa)
    if not _pode_gerir_orcamento(request.user, orcamento):
        messages.error(request, "Somente o administrador ou quem criou o orçamento pode editá-lo.")
        return redirect('detalhe_orcamento', pk=orcamento.pk)
    if not orcamento.pode_editar:
        messages.warning(request, "Este orçamento não pode mais ser editado (convertido, cancelado ou expirado).")
        return redirect('detalhe_orcamento', pk=orcamento.pk)

    estado = _estado_inicial_orcamento(orcamento)
    erro = None

    if request.method == 'POST':
        try:
            dados, itens = _validar_dados_orcamento(
                request, empresa, validade_atual=orcamento.validade_ate, edicao=True
            )
            with transaction.atomic():
                # Trava a linha e revalida o status (evita editar um orçamento convertido/cancelado em paralelo).
                orcamento = Orcamento.objects.select_for_update().get(pk=pk, empresa=empresa)
                if not orcamento.pode_editar:
                    raise ValueError("Este orçamento não pode mais ser editado.")
                for campo, valor in dados.items():
                    setattr(orcamento, campo, valor)
                orcamento.save()
                orcamento.itens.all().delete()
                ItemOrcamento.objects.bulk_create([
                    ItemOrcamento(
                        orcamento=orcamento, produto=i['produto'], nome_produto=i['produto'].nome[:150],
                        quantidade=i['quantidade'], preco_unitario=i['preco_unitario'], subtotal=i['subtotal'],
                    ) for i in itens
                ])
                orcamento.recalcular_totais()
            messages.success(request, f"Orçamento {orcamento.codigo} atualizado.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
        except ValueError as exc:
            erro = str(exc)
            estado = _estado_a_partir_do_post(request)
            orcamento = get_object_or_404(Orcamento, pk=pk, empresa=empresa)

    contexto = _contexto_form_orcamento(request, empresa, orcamento, estado)
    contexto.update({'modo': 'editar', 'erro': erro})
    return render(request, 'estoque/form_orcamento.html', contexto)


@login_required
@requer_modulo('modulo_vendas_pdv')
def detalhe_orcamento(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')
    orcamento = get_object_or_404(
        Orcamento.objects.select_related('cliente', 'usuario', 'venda'), pk=pk, empresa=empresa
    )
    return render(request, 'estoque/detalhe_orcamento.html', {
        'orcamento': orcamento,
        'itens': orcamento.itens.select_related('produto').all(),
        'pode_gerir': _pode_gerir_orcamento(request.user, orcamento),
        'pode_cancelar': orcamento.status == 'ABERTO' and _pode_gerir_orcamento(request.user, orcamento),
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
def imprimir_orcamento(request, pk):
    """Página A4 para impressão / 'Salvar como PDF' pelo navegador (sem auto-print)."""
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')
    orcamento = get_object_or_404(
        Orcamento.objects.select_related('cliente', 'usuario'), pk=pk, empresa=empresa
    )
    return render(request, 'estoque/orcamento_pdf.html', {
        'orcamento': orcamento,
        'empresa': empresa,
        'itens': orcamento.itens.select_related('produto').all(),
        'modo_pdf': request.GET.get('modo') == 'pdf',
    })


@login_required
@requer_modulo('modulo_vendas_pdv')
@require_POST
def cancelar_orcamento(request, pk):
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')
    orcamento = get_object_or_404(Orcamento, pk=pk, empresa=empresa)

    if not _pode_gerir_orcamento(request.user, orcamento):
        messages.error(request, "Somente o administrador ou quem criou o orçamento pode cancelá-lo.")
        return redirect('detalhe_orcamento', pk=orcamento.pk)

    with transaction.atomic():
        orcamento = Orcamento.objects.select_for_update().get(pk=pk, empresa=empresa)
        if orcamento.status != 'ABERTO':
            messages.warning(request, "Somente orçamentos em aberto podem ser cancelados.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
        orcamento.status = 'CANCELADO'
        orcamento.save(update_fields=['status', 'data_atualizacao'])

    messages.success(request, f"Orçamento {orcamento.codigo} cancelado.")
    return redirect('detalhe_orcamento', pk=orcamento.pk)


@login_required
@requer_modulo('modulo_vendas_pdv')
@require_POST
def renovar_orcamento(request, pk):
    """
    Renova a validade de um orçamento ABERTO (inclusive vencido), voltando a permitir a edição.
    Data vazia = hoje + 7 dias. Rejeita data passada ou a mais de 365 dias à frente.
    """
    empresa = get_empresa_usuario(request.user)
    if not empresa:
        return redirect('cadastro_saas')
    # [SEGURANÇA] Isolamento por empresa.
    orcamento = get_object_or_404(Orcamento, pk=pk, empresa=empresa)

    if not _pode_gerir_orcamento(request.user, orcamento):
        messages.error(request, "Somente o administrador ou quem criou o orçamento pode renovar a validade.")
        return redirect('detalhe_orcamento', pk=orcamento.pk)

    from datetime import datetime as _dt
    hoje = timezone.localdate()
    validade_txt = (request.POST.get('validade_ate') or '').strip()
    if validade_txt:
        try:
            if len(validade_txt) > 10:
                raise ValueError
            nova_validade = _dt.strptime(validade_txt, '%Y-%m-%d').date()
        except ValueError:
            messages.error(request, "Data de validade inválida.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
        if nova_validade < hoje:
            messages.error(request, "A nova validade não pode ser anterior a hoje.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
        if nova_validade > hoje + timedelta(days=365):
            messages.error(request, "A nova validade não pode passar de 365 dias a partir de hoje.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
    else:
        nova_validade = hoje + timedelta(days=7)

    with transaction.atomic():
        orcamento = Orcamento.objects.select_for_update().get(pk=pk, empresa=empresa)
        if orcamento.status != 'ABERTO':
            messages.warning(request, "Somente orçamentos em aberto podem ter a validade renovada.")
            return redirect('detalhe_orcamento', pk=orcamento.pk)
        orcamento.validade_ate = nova_validade
        orcamento.save(update_fields=['validade_ate', 'data_atualizacao'])

    messages.success(request, f"Validade do orçamento {orcamento.codigo} renovada até {nova_validade.strftime('%d/%m/%Y')}.")
    return redirect('detalhe_orcamento', pk=orcamento.pk)


# -----------------------------------------------------------------------------
# 14.2.1 PRÉ-CARGA DO PDV A PARTIR DE UM ORÇAMENTO
# -----------------------------------------------------------------------------

def _preparar_preload_orcamento(request, empresa, orcamento_raw, estrito=True):
    """
    Monta os dados que o PDV usa para pré-carregar o carrinho a partir de um orçamento ABERTO.

    - estrito=True (GET): id inválido ou de outra empresa gera 404.
    - estrito=False (re-render após POST com erro): devolve None em vez de 404.
    - Retorna None (PDV vazio) se o orçamento não estiver ABERTO ou se nenhum item puder ser carregado.
    - Itens entram SEM lote: o PDV baixa por FEFO/FIFO automático, a mesma regra de uma venda normal.
    - Preço do orçamento é mantido; divergências de preço/saldo geram apenas avisos.
    """
    def moeda(valor):
        # 2 a 4 casas, sem zeros desnecessários (ex.: R$ 41,3333 e R$ 2,50).
        q = Decimal(str(valor)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        inteiro, frac = f"{q:f}".split('.')
        return f"R$ {inteiro},{frac.rstrip('0').ljust(2, '0')}"

    try:
        orcamento_pk = int(str(orcamento_raw).strip())
    except (TypeError, ValueError):
        if estrito:
            raise Http404("Orçamento inválido.")
        return None

    # [SEGURANÇA] Sempre escopado pela empresa do usuário.
    orcamento = Orcamento.objects.filter(pk=orcamento_pk, empresa=empresa).select_related('cliente').first()
    if orcamento is None:
        if estrito:
            raise Http404("Orçamento não encontrado.")
        return None

    if orcamento.status != 'ABERTO':
        messages.warning(
            request,
            f"O orçamento {orcamento.codigo} está {orcamento.get_status_display().lower()} e não pode ser convertido em venda."
        )
        return None

    if not _pode_gerir_orcamento(request.user, orcamento):
        # Aviso só no GET; no re-render após erro de POST a mensagem de erro da venda já explica.
        if estrito:
            messages.warning(
                request,
                f"Você não tem permissão para converter o orçamento {orcamento.codigo}: "
                f"somente o administrador ou quem o criou."
            )
        return None

    if orcamento.esta_expirado:
        messages.warning(
            request,
            f"O orçamento {orcamento.codigo} venceu em {orcamento.validade_ate.strftime('%d/%m/%Y')}. "
            f"Confira preços e disponibilidade antes de finalizar."
        )

    itens_payload = []
    ignorados = []
    divergencias_preco = []
    sem_saldo = []

    for item in orcamento.itens.select_related('produto').all():
        produto = item.produto
        nome = item.nome_exibicao
        if produto is None:
            ignorados.append(f"{nome} (produto excluído)")
            continue
        if produto.empresa_id != empresa.id:
            ignorados.append(f"{nome} (produto indisponível)")
            continue
        if not produto.ativo:
            ignorados.append(f"{nome} (produto inativo)")
            continue
        # O PDV vende qualquer produto ativo da empresa: "disponivel_venda" NÃO bloqueia a conversão.

        preco_orc = Decimal(str(item.preco_unitario))
        preco_atual = Decimal(str(produto.preco_venda or 0))
        # Compara a 2 casas (a tabela de preços tem 2): 41,3333 vs 41,33 não é divergência.
        if preco_atual > 0 and preco_atual != preco_orc.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):
            divergencias_preco.append(f"{produto.nome}: orçamento {moeda(preco_orc)}, tabela atual {moeda(preco_atual)}")

        if produto.saldo_total < item.quantidade:
            sem_saldo.append(f"{produto.nome}: saldo {produto.saldo_total}, orçado {item.quantidade}")

        dados_item = {
            'produto_id': produto.pk,
            'produto_nome': produto.nome,
            'quantidade': int(item.quantidade),
            'preco_unitario': float(preco_orc),
        }
        # Item orçado por "total do item" (preço quebrado): leva o total exato para o PDV.
        calculado = (preco_orc * int(item.quantidade)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if Decimal(str(item.subtotal)) != calculado:
            dados_item['total_item'] = float(item.subtotal)
        itens_payload.append(dados_item)

    if ignorados:
        messages.warning(
            request,
            "Itens do orçamento não carregados no PDV: " + "; ".join(ignorados) + ". O total pode diferir do orçamento."
        )
    if divergencias_preco:
        messages.warning(
            request,
            "Mantido o preço do orçamento, mas o preço de tabela mudou: " + "; ".join(divergencias_preco) + "."
        )
    if sem_saldo:
        messages.warning(request, "Saldo insuficiente no momento: " + "; ".join(sem_saldo) + ".")

    if not itens_payload:
        messages.warning(request, f"Nenhum item do orçamento {orcamento.codigo} pôde ser carregado no PDV.")
        return None

    cliente_id = None
    if orcamento.cliente_id:
        if Cliente.objects.filter(pk=orcamento.cliente_id, empresa=empresa, ativo=True).exists():
            cliente_id = orcamento.cliente_id
        else:
            messages.warning(
                request,
                f"O cliente '{orcamento.cliente.nome}' do orçamento está inativo ou indisponível. Selecione o cliente manualmente."
            )

    observacoes = f"Origem: orçamento {orcamento.codigo}"
    if not orcamento.cliente_id and orcamento.cliente_nome_avulso:
        observacoes += f" | Cliente: {orcamento.cliente_nome_avulso}"
    if orcamento.observacoes:
        observacoes += "\n" + orcamento.observacoes

    return {
        'orcamento_id': orcamento.pk,
        'codigo': orcamento.codigo,
        'itens': itens_payload,
        'cliente_id': cliente_id,
        'desconto': float(orcamento.desconto or 0),
        'valor_adicional': float(orcamento.valor_adicional or 0),
        'descricao_adicional': orcamento.descricao_adicional or '',
        'observacoes': observacoes,
    }
