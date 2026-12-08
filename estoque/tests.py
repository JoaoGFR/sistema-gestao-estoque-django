import json
from django.test import TestCase
from django.urls import reverse
from django.contrib.auth.models import User
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch, MagicMock
from .models import (
    Empresa, Produto, SimulacaoPreco, UserProfile, Lote, Cliente,
    Venda, ItemVenda, ContaReceber, PagamentoCrediario, SaidaEstoque,
    PagamentoAssinatura, HistoricoPreco, AliquotaImposto, Categoria,
    Emprestimo, HistoricoEmprestimo, ConfiguracaoEmpresa, Cheque,
    PagamentoVenda
)
from django.core.files.uploadedfile import SimpleUploadedFile

class SimulacaoPrecoTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='testuser', password='password123')
        self.empresa = Empresa.objects.create(nome='Empresa Teste', cnpj='12.345.678/0001-99')
        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Produto Teste'
        )
        self.simulacao = SimulacaoPreco.objects.create(
            empresa=self.empresa,
            produto=self.produto,
            preco_custo=50.00,
            quantidade_estoque=10,
            preco_custo_futuro=40.00,
            quantidade_futura=10,
            frete_valor=10.00,
            tipo_frete='valor',
            outros_valor=5.00,
            tipo_outros='valor',
            aliquota_nome='Sem Imposto',
            aliquota_percentual=0,
            margem_desejada=20,
            metodo='inside',
            preco_sugerido=81.25,
            preco_praticado=85.00,
            lucro_liquido=20.00,
            margem_realizada=23.5
        )

    def test_quantidade_total(self):
        self.assertEqual(self.simulacao.quantidade_total, 20)

    def test_lucro_total_lote(self):
        self.assertEqual(self.simulacao.lucro_total_lote, 400.0)

    def test_custo_efetivo(self):
        # Base ponderada: (50*10 + 40*10)/20 = 45.0 + 10(frete) + 5(outros) = 60.0
        self.assertEqual(self.simulacao.custo_efetivo, 60.0)


class SecurityAuditTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nome='Empresa Segura')
        self.user = User.objects.create_user(username='admin_empresa', email='admin@empresa.com', password='StrongPassword123!')
        self.produto_a = Produto.objects.create(empresa=self.empresa, nome='Produto A')
        self.produto_b = Produto.objects.create(empresa=self.empresa, nome='Produto B')

    def test_cadastro_saas_rejects_weak_password(self):
        from .forms import CadastroSaaSForm
        form = CadastroSaaSForm(data={
            'nome_completo': 'Novo Usuario',
            'email': 'novo@empresa.com',
            'senha': '123',
            'nome_empresa': 'Nova Empresa'
        })
        self.assertFalse(form.is_valid())
        self.assertIn('senha', form.errors)

    def test_cadastro_saas_accepts_strong_password(self):
        from .forms import CadastroSaaSForm
        form = CadastroSaaSForm(data={
            'nome_completo': 'Novo Usuario',
            'email': 'novo@empresa.com',
            'senha': 'StrongPassword123!',
            'nome_empresa': 'Nova Empresa'
        })
        self.assertTrue(form.is_valid())

    def test_cadastro_saas_post_success(self):
        response = self.client.post('/assinar/', data={
            'nome_completo': 'Usuário Teste Cadastro',
            'email': 'cadastro_teste@empresa.com',
            'senha': 'StrongPassword123!',
            'nome_empresa': 'Empresa Nova Teste'
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, '/dashboard/')
        self.assertTrue(User.objects.filter(email='cadastro_teste@empresa.com').exists())

    def test_saida_estoque_rejects_mismatched_batch(self):
        from .models import Lote, UserProfile
        from .forms import SaidaEstoqueForm
        UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        
        # Lote pertencente ao Produto B
        lote_b = Lote.objects.create(
            produto=self.produto_b,
            numero_lote='LOT-B',
            quantidade_inicial=10,
            quantidade_atual=10
        )

        # Tentativa de saída do Produto A usando o lote do Produto B
        form = SaidaEstoqueForm(user=self.user, data={
            'produto': self.produto_a.id,
            'lote_especifico': lote_b.id,
            'quantidade': 2,
            'motivo': 'Venda teste'
        })
        self.assertFalse(form.is_valid())
        self.assertIn('lote_especifico', form.errors)

    def test_default_admin_url_is_not_found(self):
        # A rota padrão /admin/ deve retornar 404
        response = self.client.get('/admin/')
        self.assertEqual(response.status_code, 404)

    def test_secure_admin_url_exists(self):
        # A rota segura /gerencia-segura/ deve responder (redirecionar para login ou 200)
        response = self.client.get('/gerencia-segura/login/')
        self.assertEqual(response.status_code, 200)


class FuncionarioEditTestCase(TestCase):
    def setUp(self):
        from .models import Empresa, UserProfile
        self.empresa = Empresa.objects.create(nome='Empresa Alpha')
        self.dono = User.objects.create_user(
            username='alpha.dono',
            email='dono@alpha.com',
            password='StrongPassword123!',
            first_name='Carlos',
            last_name='Silva'
        )
        self.dono_profile = UserProfile.objects.create(user=self.dono, empresa=self.empresa, e_dono=True)

        self.colaborador = User.objects.create_user(
            username='alpha.joao',
            email='joao@alpha.com',
            password='PasswordJoao123!',
            first_name='Joao',
            last_name='Souza'
        )
        self.colab_profile = UserProfile.objects.create(user=self.colaborador, empresa=self.empresa, e_dono=False)

        # Outra empresa para teste de isolamento multi-tenant (IDOR)
        self.empresa_beta = Empresa.objects.create(nome='Empresa Beta')
        self.user_beta = User.objects.create_user(
            username='beta.maria',
            email='maria@beta.com',
            password='PasswordBeta123!'
        )
        self.beta_profile = UserProfile.objects.create(user=self.user_beta, empresa=self.empresa_beta, e_dono=False)

    def test_editar_funcionario_e_preservar_historico(self):
        from .models import Produto, Lote, SaidaEstoque
        # 1. Cria produto, lote e saída atribuída ao colaborador
        produto = Produto.objects.create(empresa=self.empresa, nome='Chave de Fenda')
        lote = Lote.objects.create(produto=produto, quantidade_inicial=10, quantidade_atual=8)
        saida = SaidaEstoque.objects.create(
            produto=produto,
            lote=lote,
            quantidade=2,
            motivo='Saida de teste',
            usuario=self.colaborador
        )

        # Login como dono
        self.client.force_login(self.dono)

        # 2. Executa POST de edição do colaborador
        colab_id = self.colaborador.id
        response = self.client.post(f'/equipe/editar/{colab_id}/', data={
            'first_name': 'Joao Victor',
            'last_name': 'Souza Editado',
            'email': 'joao.novo@alpha.com',
            'e_dono': 'False',
            'is_active': 'True',
            'nova_senha': ''
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, '/equipe/')

        # 3. Verifica se os dados foram atualizados sem mudar a PK
        self.colaborador.refresh_from_db()
        self.assertEqual(self.colaborador.first_name, 'Joao Victor')
        self.assertEqual(self.colaborador.last_name, 'Souza Editado')
        self.assertEqual(self.colaborador.email, 'joao.novo@alpha.com')
        self.assertEqual(self.colaborador.id, colab_id)

        # 4. CRUCIAL: Verifica se a saída histórica continua vinculada exatamente a ele
        saida.refresh_from_db()
        self.assertEqual(saida.usuario.id, colab_id)
        self.assertEqual(saida.usuario.get_full_name(), 'Joao Victor Souza Editado')

    def test_desativar_funcionario_mantem_historico(self):
        # Desativa o colaborador
        self.client.force_login(self.dono)
        response = self.client.post(f'/equipe/editar/{self.colaborador.id}/', data={
            'first_name': self.colaborador.first_name,
            'last_name': self.colaborador.last_name,
            'email': self.colaborador.email,
            'e_dono': 'False',
            'is_active': 'False',  # Inativo
            'nova_senha': ''
        })
        self.assertEqual(response.status_code, 302)
        self.colaborador.refresh_from_db()
        self.assertFalse(self.colaborador.is_active)

    def test_bloqueio_cross_tenant_idor(self):
        # Dono da empresa Alpha tenta editar funcionário da empresa Beta
        self.client.force_login(self.dono)
        response = self.client.get(f'/equipe/editar/{self.user_beta.id}/')
        self.assertEqual(response.status_code, 404)

    def test_colaborador_sem_permissao_redireciona(self):
        # Colaborador tenta acessar a tela de edição
        self.client.force_login(self.colaborador)
        response = self.client.get(f'/equipe/editar/{self.dono.id}/')
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, '/dashboard/')

    def test_colisao_email_rejeitada(self):
        self.client.force_login(self.dono)
        # Tenta trocar o e-mail do colaborador pelo do dono
        response = self.client.post(f'/equipe/editar/{self.colaborador.id}/', data={
            'first_name': 'Joao',
            'last_name': 'Souza',
            'email': 'dono@alpha.com',  # Já existente
            'e_dono': 'False',
            'is_active': 'True',
            'nova_senha': ''
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('Este e-mail já está sendo utilizado por outro usuário.', response.context['form'].errors['email'])


class BaixaMultiplaTestCase(TestCase):
    def setUp(self):
        import json
        from .models import Empresa, UserProfile, Produto, Lote, SaidaEstoque
        self.empresa = Empresa.objects.create(nome='Oficina Central')
        self.user = User.objects.create_user(
            username='oficina.admin',
            email='admin@oficina.com',
            password='StrongPassword123!',
            first_name='Mestre',
            last_name='Oficina'
        )
        self.profile = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)

        # Produto 1 (com 2 lotes para testar quebra FEFO)
        self.prod_1 = Produto.objects.create(empresa=self.empresa, nome='Parafuso Sextavado', estoque_minimo=5)
        self.lote_1a = Lote.objects.create(
            produto=self.prod_1, numero_lote='LOT-1A', preco_compra=0.50,
            quantidade_inicial=10, quantidade_atual=10, status='ATIVO'
        )
        self.lote_1b = Lote.objects.create(
            produto=self.prod_1, numero_lote='LOT-1B', preco_compra=0.60,
            quantidade_inicial=10, quantidade_atual=10, status='ATIVO'
        )

        # Produto 2 (com 1 lote)
        self.prod_2 = Produto.objects.create(empresa=self.empresa, nome='Porca Travante', estoque_minimo=5)
        self.lote_2 = Lote.objects.create(
            produto=self.prod_2, numero_lote='LOT-2', preco_compra=0.30,
            quantidade_inicial=15, quantidade_atual=15, status='ATIVO'
        )

    def test_baixa_multipla_sucesso(self):
        import json
        from .models import SaidaEstoque
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.prod_1.id,
                'lote_id': None,  # Automático (FEFO divide entre 1A e 1B)
                'quantidade': 12,
                'valor_venda': 1.00
            },
            {
                'produto_id': self.prod_2.id,
                'lote_id': self.lote_2.id,  # Lote manual
                'quantidade': 5,
                'valor_venda': 0.80
            }
        ]

        response = self.client.post('/saidas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'motivo': 'Ordem de Servico #501'
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, '/saidas/')

        # Verifica decremento de lotes
        self.lote_1a.refresh_from_db()
        self.lote_1b.refresh_from_db()
        self.lote_2.refresh_from_db()

        self.assertEqual(self.lote_1a.quantidade_atual, 0)
        self.assertEqual(self.lote_1a.status, 'ESGOTADO')
        self.assertEqual(self.lote_1b.quantidade_atual, 8)
        self.assertEqual(self.lote_2.quantidade_atual, 10)

        # Verifica registros de saída
        saidas = SaidaEstoque.objects.filter(motivo__startswith='Ordem de Servico #501')
        self.assertEqual(saidas.count(), 3)  # 2 saídas para prod 1 (lote 1a e 1b) + 1 saída para prod 2

        # Verifica se todos compartilham o mesmo codigo_grupo
        codigos = set(s.codigo_grupo for s in saidas)
        self.assertEqual(len(codigos), 1)
        self.assertTrue(list(codigos)[0].startswith('BX-'))

    def test_baixa_multipla_reverte_atomicamente_em_falha(self):
        import json
        from .models import SaidaEstoque
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.prod_1.id,
                'lote_id': None,
                'quantidade': 5,  # Válido
                'valor_venda': 1.00
            },
            {
                'produto_id': self.prod_2.id,
                'lote_id': None,
                'quantidade': 500,  # Saldo insuficiente! (Só tem 15)
                'valor_venda': 0.80
            }
        ]

        response = self.client.post('/saidas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'motivo': 'Tentativa com saldo insuficiente'
        })
        self.assertEqual(response.status_code, 200)

        # Verifica que o lote 1A NÃO sofreu baixa (rollback total)
        self.lote_1a.refresh_from_db()
        self.assertEqual(self.lote_1a.quantidade_atual, 10)
        self.assertEqual(SaidaEstoque.objects.filter(motivo__contains='Tentativa').count(), 0)

    def test_baixa_individual_legado_mantida(self):
        # Garante que requisições legadas via SaidaEstoqueForm continuam funcionando
        from .models import SaidaEstoque
        self.client.force_login(self.user)

        response = self.client.post('/saidas/nova/', data={
            'produto': self.prod_2.id,
            'lote_especifico': '',  # Automático
            'quantidade': 3,
            'motivo': 'Venda Legado Avulsa',
            'valor_venda': '0.75'
        })
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, '/saidas/')

        self.lote_2.refresh_from_db()
        self.assertEqual(self.lote_2.quantidade_atual, 12)
        self.assertTrue(SaidaEstoque.objects.filter(motivo__contains='Venda Legado Avulsa').exists())


class VendasCrediarioTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nome="Tech Distribuidora", cnpj="12345678000199")
        self.user = User.objects.create_user(username="tech.joao", password="password123")
        self.profile = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)

        self.prod = Produto.objects.create(
            empresa=self.empresa,
            nome="Cabo de Rede Cat6 305m",
            sku="CABO-CAT6",
            unidade="CX"
        )
        self.lote = Lote.objects.create(
            produto=self.prod,
            numero_lote="L-900",
            preco_compra=250.00,
            quantidade_inicial=20,
            quantidade_atual=20,
            status='ATIVO'
        )

        self.cliente = Cliente.objects.create(
            empresa=self.empresa,
            nome="Instaladora Silva & Cia",
            cpf_cnpj="98.765.432/0001-10",
            telefone="(11) 98888-7777",
            limite_credito=1500.00,
            ativo=True
        )

    def test_cliente_saldo_e_limite_inicial(self):
        self.assertEqual(self.cliente.saldo_devedor, 0.00)
        self.assertEqual(self.cliente.limite_disponivel, 1500.00)
        self.assertFalse(self.cliente.tem_debitos_vencidos)

    def test_cliente_form_obrigatoriedade_e_email_opcional(self):
        from .forms import ClienteForm

        # 1. Sucesso com e-mail em branco (opcional), mas com nome, CPF e endereço preenchidos
        form_valido = ClienteForm(data={
            'nome': 'João da Silva',
            'tipo_pessoa': 'F',
            'cpf_cnpj': '123.456.789-01',
            'endereco': 'Rua Principal, 50',
            'telefone': '(11) 98765-4321',
            'email': '',  # Opcional!
            'cidade': 'São Paulo',
            'limite_credito': '500.00',
            'ativo': True
        })
        self.assertTrue(form_valido.is_valid(), form_valido.errors)

        # 2. Erro se faltar CPF/CNPJ
        form_sem_cpf = ClienteForm(data={
            'nome': 'João da Silva',
            'tipo_pessoa': 'F',
            'cpf_cnpj': '',
            'endereco': 'Rua Principal, 50'
        })
        self.assertFalse(form_sem_cpf.is_valid())
        self.assertIn('cpf_cnpj', form_sem_cpf.errors)

        # 3. Erro se faltar Endereço
        form_sem_endereco = ClienteForm(data={
            'nome': 'João da Silva',
            'tipo_pessoa': 'F',
            'cpf_cnpj': '123.456.789-01',
            'endereco': ''
        })
        self.assertFalse(form_sem_endereco.is_valid())
        self.assertIn('endereco', form_sem_endereco.errors)

    def test_venda_a_vista_debita_estoque(self):
        import json
        from .models import Venda, SaidaEstoque
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.prod.id,
                'lote_id': self.lote.id,
                'quantidade': 3,
                'preco_unitario': 350.00
            }
        ]

        response = self.client.post('/vendas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'PIX',
            'desconto': '50.00',
            'observacoes': 'Venda balcão à vista'
        })
        self.assertEqual(response.status_code, 302)

        venda = Venda.objects.first()
        self.assertIsNotNone(venda)
        self.assertEqual(venda.valor_subtotal, 1050.00)
        self.assertEqual(venda.desconto, 50.00)
        self.assertEqual(venda.valor_total, 1000.00)
        self.assertEqual(venda.forma_pagamento, 'PIX')
        self.assertEqual(venda.status_pagamento, 'PAGO')

        # Estoque debitado
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 17)

        # Saída gerada com mesmo código
        saida = SaidaEstoque.objects.filter(codigo_grupo=venda.codigo_venda).first()
        self.assertIsNotNone(saida)
        self.assertEqual(saida.quantidade, 3)

        # Sem parcelas no crediário
        self.assertEqual(venda.parcelas.count(), 0)

    def test_venda_crediario_gera_parcelas_e_debito(self):
        import json
        from .models import Venda, ContaReceber
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.prod.id,
                'lote_id': None,  # Automático
                'quantidade': 2,
                'preco_unitario': 400.00
            }
        ]

        response = self.client.post('/vendas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'cliente_id': self.cliente.id,
            'forma_pagamento': 'CREDIARIO',
            'desconto': '0.00',
            'num_parcelas': 2,
            'intervalo_dias': 30
        })
        self.assertEqual(response.status_code, 302)

        venda = Venda.objects.first()
        self.assertIsNotNone(venda)
        self.assertEqual(venda.valor_total, 800.00)
        self.assertEqual(venda.status_pagamento, 'PENDENTE')

        # 2 parcelas de R$ 400 geradas
        parcelas = venda.parcelas.all().order_by('numero_parcela')
        self.assertEqual(parcelas.count(), 2)
        self.assertEqual(parcelas[0].valor_parcela, 400.00)
        self.assertEqual(parcelas[1].valor_parcela, 400.00)
        self.assertEqual(parcelas[0].status, 'PENDENTE')

        # Saldo devedor do cliente atualizado
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.saldo_devedor, 800.00)
        self.assertEqual(self.cliente.limite_disponivel, 700.00)

    def test_venda_crediario_bloqueia_excesso_de_limite(self):
        import json
        from .models import Venda
        self.client.force_login(self.user)

        # Cliente tem limite 1500, tenta comprar 10 unidades x 400 = 4000
        itens_payload = [
            {
                'produto_id': self.prod.id,
                'lote_id': None,
                'quantidade': 10,
                'preco_unitario': 400.00
            }
        ]

        response = self.client.post('/vendas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'cliente_id': self.cliente.id,
            'forma_pagamento': 'CREDIARIO',
            'desconto': '0.00',
            'num_parcelas': 1
        })
        self.assertEqual(response.status_code, 200)

        # Nenhuma venda e nenhum lote alterado
        self.assertEqual(Venda.objects.count(), 0)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 20)

    def test_quitar_parcela_crediario(self):
        import json
        from .models import Venda, PagamentoCrediario
        self.client.force_login(self.user)

        # Cria venda no crediário
        itens_payload = [{'produto_id': self.prod.id, 'lote_id': self.lote.id, 'quantidade': 1, 'preco_unitario': 300.00}]
        self.client.post('/vendas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'cliente_id': self.cliente.id,
            'forma_pagamento': 'CREDIARIO',
            'num_parcelas': 1
        })

        venda = Venda.objects.first()
        conta = venda.parcelas.first()
        self.assertEqual(conta.saldo_restante, 300.00)

        # Baixa de parcela
        resp = self.client.post(f'/crediario/baixar/{conta.id}/', data={
            'valor_recebido': '300.00',
            'forma_pagamento': 'PIX',
            'data_recebimento': timezone.now().strftime('%Y-%m-%d'),
            'observacoes': 'Pago via chave PIX CNPJ'
        })
        self.assertEqual(resp.status_code, 302)

        conta.refresh_from_db()
        self.assertEqual(conta.status, 'PAGO')
        self.assertEqual(conta.valor_pago, 300.00)
        self.assertEqual(conta.saldo_restante, 0.00)

        venda.refresh_from_db()
        self.assertEqual(venda.status_pagamento, 'PAGO')

        # Pagamento registrado
        pag = PagamentoCrediario.objects.filter(conta=conta).first()
        self.assertIsNotNone(pag)
        self.assertEqual(pag.valor_recebido, 300.00)

        # Saldo do cliente zerado
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.saldo_devedor, 0.00)

    def test_cancelar_venda_estorna_estoque_e_cancela_contas(self):
        import json
        from .models import Venda
        self.client.force_login(self.user)

        itens_payload = [{'produto_id': self.prod.id, 'lote_id': self.lote.id, 'quantidade': 4, 'preco_unitario': 200.00}]
        self.client.post('/vendas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'cliente_id': self.cliente.id,
            'forma_pagamento': 'CREDIARIO',
            'num_parcelas': 1
        })
        venda = Venda.objects.first()

        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 16)

        # Cancelamento
        resp = self.client.post(f'/vendas/{venda.id}/cancelar/')
        self.assertEqual(resp.status_code, 302)

        venda.refresh_from_db()
        self.assertEqual(venda.status, 'CANCELADA')
        self.assertEqual(venda.status_pagamento, 'CANCELADO')

        # Estoque estornado
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 20)

        # Parcela cancelada
        conta = venda.parcelas.first()
        self.assertEqual(conta.status, 'CANCELADO')

    def test_bloqueio_exclusao_saida_vinculada_a_venda(self):
        import json
        from .models import Venda, SaidaEstoque
        self.client.force_login(self.user)

        # 1. Realiza uma venda
        itens_payload = [{'produto_id': self.prod.id, 'lote_id': self.lote.id, 'quantidade': 3, 'preco_unitario': 250.00}]
        self.client.post('/vendas/nova/', data={
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'PIX'
        })
        venda = Venda.objects.first()
        saida_venda = SaidaEstoque.objects.filter(codigo_grupo=venda.codigo_venda).first()
        self.assertIsNotNone(saida_venda)

        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 17)

        # 2. Tenta excluir a saída diretamente pela rota /saidas/excluir/<id>/
        resp = self.client.post(f'/saidas/excluir/{saida_venda.id}/')
        self.assertEqual(resp.status_code, 302)

        # 3. Verifica que o cancelamento foi BLOQUEADO e a saída continua existindo
        self.assertTrue(SaidaEstoque.objects.filter(id=saida_venda.id).exists())
        # Estoque NÃO foi duplicado
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 17)


class BuscaInteligenteModalTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nome='Empresa Busca Modal', cnpj='77.888.999/0001-11')
        self.user = User.objects.create_user(username='operador_busca', password='Password123!')
        UserProfile.objects.create(user=self.user, empresa=self.empresa)

        from .models import Categoria, Localizacao
        self.cat_eletrica = Categoria.objects.create(empresa=self.empresa, nome='Elétrica')
        self.loc_a1 = Localizacao.objects.create(empresa=self.empresa, nome='Prateleira A1')

        self.prod1 = Produto.objects.create(
            empresa=self.empresa,
            nome='Disjuntor Bipolar 20A',
            sku='DISJ-20A',
            ean='7891112223334',
            categoria=self.cat_eletrica,
            localizacao=self.loc_a1
        )
        Lote.objects.create(
            produto=self.prod1,
            numero_lote='LT-001',
            preco_compra=35.00,
            quantidade_inicial=50,
            quantidade_atual=50,
            status='ATIVO'
        )

        self.prod2 = Produto.objects.create(
            empresa=self.empresa,
            nome='Fita Isolante 3M',
            sku='FITA-ISO',
            ean='7895556667778'
        )

        self.cliente = Cliente.objects.create(
            empresa=self.empresa,
            nome='Carlos Alberto de Oliveira',
            cpf_cnpj='123.456.789-00',
            telefone='(11) 98765-4321',
            email='carlos.alberto@emailteste.com',
            cidade='Campinas',
            endereco='Av. Brasil 1500',
            limite_credito=1000.00
        )

    def test_api_buscar_produtos_por_qualquer_dado(self):
        self.client.force_login(self.user)

        # 1. Busca por nome
        resp = self.client.get('/api/produtos/?q=disjuntor')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['nome'], 'Disjuntor Bipolar 20A')

        # 2. Busca por SKU
        resp_sku = self.client.get('/api/produtos/?q=DISJ-20A')
        data_sku = resp_sku.json()
        self.assertEqual(len(data_sku), 1)
        self.assertEqual(data_sku[0]['id'], self.prod1.id)

        # 3. Busca por EAN (Código de barras)
        resp_ean = self.client.get('/api/produtos/?q=7891112223334')
        data_ean = resp_ean.json()
        self.assertEqual(len(data_ean), 1)
        self.assertEqual(data_ean[0]['id'], self.prod1.id)

        # 4. Busca por Categoria
        resp_cat = self.client.get('/api/produtos/?q=Elétrica')
        data_cat = resp_cat.json()
        self.assertEqual(len(data_cat), 1)
        self.assertEqual(data_cat[0]['id'], self.prod1.id)

        # 5. Busca por Localização
        resp_loc = self.client.get('/api/produtos/?q=Prateleira')
        data_loc = resp_loc.json()
        self.assertEqual(len(data_loc), 1)
        self.assertEqual(data_loc[0]['id'], self.prod1.id)

    def test_api_buscar_clientes_por_qualquer_dado(self):
        self.client.force_login(self.user)

        # 1. Busca por nome
        resp_nome = self.client.get('/api/clientes/?q=Carlos')
        data_nome = resp_nome.json()
        self.assertEqual(len(data_nome), 1)
        self.assertEqual(data_nome[0]['nome'], 'Carlos Alberto de Oliveira')

        # 2. Busca por CPF/CNPJ
        resp_cpf = self.client.get('/api/clientes/?q=123.456')
        data_cpf = resp_cpf.json()
        self.assertEqual(len(data_cpf), 1)
        self.assertEqual(data_cpf[0]['id'], self.cliente.id)

        # 3. Busca por Telefone
        resp_tel = self.client.get('/api/clientes/?q=98765')
        data_tel = resp_tel.json()
        self.assertEqual(len(data_tel), 1)
        self.assertEqual(data_tel[0]['id'], self.cliente.id)

        # 4. Busca por E-mail
        resp_email = self.client.get('/api/clientes/?q=carlos.alberto')
        data_email = resp_email.json()
        self.assertEqual(len(data_email), 1)
        self.assertEqual(data_email[0]['id'], self.cliente.id)

        # 5. Busca por Cidade
        resp_cidade = self.client.get('/api/clientes/?q=Campinas')
        data_cidade = resp_cidade.json()
        self.assertEqual(len(data_cidade), 1)
        self.assertEqual(data_cidade[0]['id'], self.cliente.id)

        # 6. Busca por Endereço
        resp_end = self.client.get('/api/clientes/?q=Brasil')
        data_end = resp_end.json()
        self.assertEqual(len(data_end), 1)
        self.assertEqual(data_end[0]['id'], self.cliente.id)

    def test_telas_renderizam_modais_de_busca(self):
        self.client.force_login(self.user)

        # Vendas / PDV
        resp_venda = self.client.get('/vendas/nova/')
        self.assertEqual(resp_venda.status_code, 200)
        self.assertContains(resp_venda, 'modalBuscarProduto')
        self.assertContains(resp_venda, 'modalBuscarCliente')

        # Saídas / Baixas
        resp_saida = self.client.get('/saidas/nova/')
        self.assertEqual(resp_saida.status_code, 200)
        self.assertContains(resp_saida, 'modalBuscaProdutoSaida')

        # Entradas
        resp_entrada = self.client.get('/estoque/nova-entrada/')
        self.assertEqual(resp_entrada.status_code, 200)
        self.assertContains(resp_entrada, 'modalBuscaProdutoEntrada')

        # Empréstimos
        resp_emp = self.client.get('/emprestimos/novo/')
        self.assertEqual(resp_emp.status_code, 200)
        self.assertContains(resp_emp, 'modalBuscaProdutoEmprestimo')

        # Simulador
        resp_sim = self.client.get('/simulador/')
        self.assertEqual(resp_sim.status_code, 200)
        self.assertContains(resp_sim, 'modalBuscaProdutoSimulador')

        # Painel Crediário
        resp_cred = self.client.get('/crediario/')
        self.assertEqual(resp_cred.status_code, 200)
        self.assertContains(resp_cred, 'modalBuscaClienteCrediario')

    def test_editar_lote_preserva_datas_fabricacao_validade(self):
        import datetime
        self.user.userprofile.e_dono = True
        self.user.userprofile.save()
        self.client.force_login(self.user)

        # Lote com datas de fabricação e validade
        lote = Lote.objects.create(
            produto=self.prod1,
            numero_lote='LT-FAB-VAL',
            preco_compra=45.00,
            quantidade_inicial=20,
            quantidade_atual=20,
            data_fabricacao=datetime.date(2026, 4, 15),
            data_validade=datetime.date(2027, 4, 15),
            status='ATIVO'
        )

        # 1. Abre a tela de edição e verifica se os inputs type="date" recebem o formato ISO YYYY-MM-DD
        resp = self.client.get(f'/estoque/editar/{lote.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'value="2026-04-15"')
        self.assertContains(resp, 'value="2027-04-15"')

        # 2. Edita apenas a quantidade ou preço (sem reenviar as datas, testando o fallback de preservação)
        resp_post = self.client.post(f'/estoque/editar/{lote.id}/', data={
            'numero_lote': 'LT-FAB-VAL',
            'quantidade_inicial': 25,
            'preco_compra': '48.00',
            'data_fabricacao': '',
            'data_validade': '',
        })
        self.assertEqual(resp_post.status_code, 302)

        lote.refresh_from_db()
        self.assertEqual(lote.quantidade_inicial, 25)
        self.assertEqual(lote.quantidade_atual, 25)
        # As datas originais foram preservadas!
        self.assertEqual(lote.data_fabricacao, datetime.date(2026, 4, 15))
        self.assertEqual(lote.data_validade, datetime.date(2027, 4, 15))


class LandingPageECadastroSaaSTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nome="Empresa Base Landing", ativo=True)
        self.user = User.objects.create_user(
            username="dono_landing@empresa.com",
            email="dono_landing@empresa.com",
            password="SenhaForte123!@#"
        )
        self.profile = UserProfile.objects.create(
            user=self.user,
            empresa=self.empresa,
            e_dono=True
        )

    def test_landing_page_renderiza_secoes_e_modulos(self):
        resp = self.client.get('/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "JGTECH")
        self.assertContains(resp, "Estoque & Lotes")
        self.assertContains(resp, "Frente de Caixa (PDV)")
        self.assertContains(resp, "Crediário & Clientes")
        self.assertContains(resp, "Assinatura JGTECH")
        self.assertContains(resp, "R$ 50,00")
        self.assertContains(resp, "Perguntas Frequentes")

    def test_landing_page_usuario_autenticado_mostra_atalho_painel(self):
        self.client.force_login(self.user)
        resp = self.client.get('/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Acessar Meu Painel")

    def test_cadastro_saas_get_renderiza_formulario(self):
        resp = self.client.get('/assinar/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Cadastre sua Empresa")
        self.assertContains(resp, "Nome da Sua Empresa")

    def test_cadastro_saas_usuario_logado_redireciona_dashboard(self):
        self.client.force_login(self.user)
        resp = self.client.get('/assinar/', HTTP_HOST='localhost')
        self.assertRedirects(resp, '/dashboard/')

    def test_cadastro_saas_cria_empresa_usuario_e_faz_login(self):
        dados = {
            'nome_completo': 'Marcos Vinicius',
            'email': 'marcos.novo@empresa.com',
            'senha': 'SenhaRobusta998!@#',
            'nome_empresa': 'Auto Pecas e Servicos Marcos'
        }
        resp = self.client.post('/assinar/', data=dados, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/dashboard/')

        # Verifica se o usuário e a empresa foram criados no banco
        user_criado = User.objects.filter(email='marcos.novo@empresa.com').first()
        self.assertIsNotNone(user_criado)
        self.assertEqual(user_criado.first_name, 'Marcos Vinicius')
        self.assertTrue(user_criado.userprofile.e_dono)
        self.assertEqual(user_criado.userprofile.empresa.nome, 'Auto Pecas e Servicos Marcos')

    def test_cadastro_saas_rejeita_email_duplicado(self):
        dados = {
            'nome_completo': 'Outro Usuario',
            'email': 'dono_landing@empresa.com', # Já existente
            'senha': 'SenhaRobusta998!@#',
            'nome_empresa': 'Empresa Clone'
        }
        resp = self.client.post('/assinar/', data=dados, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "já está cadastrado")


class ExclusaoProdutoTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nome='Auto Pecas Silva')
        self.user = User.objects.create_user(username='dono_silva', email='silva@empresa.com', password='StrongPassword123!')
        UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        self.client.force_login(self.user)

        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Produto Teste Venda',
            sku='TEST-001',
            estoque_minimo=3
        )
        self.lote = Lote.objects.create(
            produto=self.produto,
            numero_lote='LT-001',
            quantidade_inicial=10,
            quantidade_atual=10,
            preco_compra=20.00,
            status='ATIVO'
        )

    def test_excluir_produto_sem_vendas_sucesso(self):
        resp = self.client.post(f'/excluir/{self.produto.id}/', data={'acao': 'excluir'}, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/produtos/')
        self.assertFalse(Produto.objects.filter(id=self.produto.id).exists())

    def test_inativar_produto_com_vendas(self):
        # Cria uma venda vinculada
        venda = Venda.objects.create(
            empresa=self.empresa,
            usuario=self.user,
            codigo_venda='VD-9999',
            valor_subtotal=40.00,
            valor_total=40.00,
            forma_pagamento='PIX',
            status='CONCLUIDA'
        )
        item = ItemVenda.objects.create(
            venda=venda,
            produto=self.produto,
            nome_produto=self.produto.nome,
            quantidade=2,
            preco_unitario=20.00,
            subtotal=40.00
        )

        resp = self.client.post(f'/excluir/{self.produto.id}/', data={'acao': 'inativar'}, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/produtos/')

        self.produto.refresh_from_db()
        self.assertFalse(self.produto.ativo)
        self.assertTrue(ItemVenda.objects.filter(id=item.id).exists())

    def test_excluir_produto_com_vendas_preserva_historico_sem_protected_error(self):
        # Cria uma venda vinculada exatamente como o caso reportado pelo usuário
        venda = Venda.objects.create(
            empresa=self.empresa,
            usuario=self.user,
            codigo_venda='VD-9998',
            valor_subtotal=40.00,
            valor_total=40.00,
            forma_pagamento='DINHEIRO',
            status='CONCLUIDA'
        )
        item = ItemVenda.objects.create(
            venda=venda,
            produto=self.produto,
            nome_produto=self.produto.nome,
            quantidade=2,
            preco_unitario=20.00,
            subtotal=40.00
        )

        # Tenta excluir o produto: não deve gerar ProtectedError
        resp = self.client.post(f'/excluir/{self.produto.id}/', data={'acao': 'excluir'}, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/produtos/')

        # Produto físico foi excluído
        self.assertFalse(Produto.objects.filter(id=self.produto.id).exists())

        # O item da venda permanece no banco com o nome preservado e produto desvinculado (SET_NULL)
        item.refresh_from_db()
        self.assertIsNone(item.produto)
        self.assertEqual(item.nome_produto, 'Produto Teste Venda')
        self.assertEqual(item.nome_exibicao, 'Produto Teste Venda')

    def test_alternar_status_produto(self):
        self.assertTrue(self.produto.ativo)
        resp = self.client.post(f'/produto/{self.produto.id}/status/', HTTP_HOST='localhost')
        self.assertRedirects(resp, '/produtos/')
        self.produto.refresh_from_db()
        self.assertFalse(self.produto.ativo)

        # Reativa
        resp = self.client.post(f'/produto/{self.produto.id}/status/', HTTP_HOST='localhost')
        self.produto.refresh_from_db()
        self.assertTrue(self.produto.ativo)


class AssinaturasSaaSTestCase(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            username='admin_geral',
            email='admin@saas.com',
            password='AdminPassword123!'
        )
        self.empresa = Empresa.objects.create(
            nome='Oficina Auto Pecas Express',
            status_assinatura='TRIAL',
            trial_fim=timezone.now() + timedelta(days=3),
            ativo=True
        )
        self.user_dono = User.objects.create_user(
            username='dono_express',
            email='dono@express.com',
            password='Password123!'
        )
        self.perfil = UserProfile.objects.create(
            user=self.user_dono,
            empresa=self.empresa,
            e_dono=True
        )

    def test_nova_empresa_ganha_3_dias_trial_no_cadastro(self):
        dados = {
            'nome_completo': 'Carlos Lojista',
            'email': 'carlos@novaloja.com',
            'senha': 'SenhaRobusta998!@#',
            'nome_empresa': 'Nova Loja do Carlos'
        }
        resp = self.client.post('/assinar/', data=dados, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/dashboard/')

        empresa_criada = Empresa.objects.filter(nome='Nova Loja do Carlos').first()
        self.assertIsNotNone(empresa_criada)
        self.assertEqual(empresa_criada.status_assinatura, 'TRIAL')
        self.assertTrue(empresa_criada.em_trial)
        self.assertTrue(empresa_criada.assinatura_valida)
        # Deve expirar em aproximadamente 3 dias
        delta = empresa_criada.trial_fim - timezone.now()
        self.assertGreaterEqual(delta.days, 2)
        self.assertLessEqual(delta.days, 3)

    def test_nova_empresa_com_opcao_pagar_agora_redireciona_para_checkout(self):
        dados = {
            'nome_completo': 'Ana Maria Lojista',
            'email': 'ana@novaloja.com',
            'senha': 'SenhaRobusta998!@#',
            'nome_empresa': 'Loja da Ana',
            'opcao_pagamento': 'pagar_agora'
        }
        resp = self.client.post('/assinar/', data=dados, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/assinatura/pagar/', fetch_redirect_response=False)
        empresa_criada = Empresa.objects.filter(nome='Loja da Ana').first()
        self.assertIsNotNone(empresa_criada)
        self.assertEqual(int(self.client.session['_auth_user_id']), empresa_criada.dono.id)

    def test_preferencia_mercadopago_exclui_boleto(self):
        from .mercadopago_service import criar_preferencia_assinatura
        from unittest.mock import patch, MagicMock
        from django.test import RequestFactory

        rf = RequestFactory()
        req = rf.get('/assinatura/pagar/')
        req.user = self.user_dono

        with patch('estoque.mercadopago_service.requests.post') as mock_post, \
             patch('estoque.mercadopago_service.settings.MERCADO_PAGO_ACCESS_TOKEN', 'TEST-TOKEN-12345'):
            mock_resp = MagicMock()
            mock_resp.status_code = 201
            mock_resp.json.return_value = {
                'id': 'PREF-TEST-123',
                'checkout_url': 'https://mercadopago.com/checkout/123',
                'init_point': 'https://mercadopago.com/checkout/123'
            }
            mock_post.return_value = mock_resp

            resultado = criar_preferencia_assinatura(self.empresa, req)
            self.assertFalse(resultado['simulacao'])
            self.assertEqual(resultado['id'], 'PREF-TEST-123')

            # Verifica se o payload enviado à API do Mercado Pago excluiu ticket (boleto)
            args, kwargs = mock_post.call_args
            payload_enviado = kwargs.get('json', {})
            payment_methods = payload_enviado.get('payment_methods', {})
            excluded_types = [item['id'] for item in payment_methods.get('excluded_payment_types', [])]
            if not excluded_types and 'config' in payload_enviado:
                excluded_types = payload_enviado.get('config', {}).get('payment_method', {}).get('not_allowed_types', [])
            self.assertIn('ticket', excluded_types)

    def test_acesso_liberado_durante_trial(self):
        self.client.force_login(self.user_dono)
        resp = self.client.get('/dashboard/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)

    def test_bloqueio_apos_expiracao_trial(self):
        # Avança o fim do teste para o passado
        self.empresa.trial_fim = timezone.now() - timedelta(hours=1)
        self.empresa.save()

        self.client.force_login(self.user_dono)
        resp = self.client.get('/dashboard/', HTTP_HOST='localhost')
        # Middleware deve interceptar e redirecionar para minha-assinatura
        self.assertRedirects(resp, '/minha-assinatura/')

        self.empresa.refresh_from_db()
        self.assertEqual(self.empresa.status_assinatura, 'VENCIDA')

    def test_superadmin_acessa_painel_superadmin_mesmo_com_empresa_vencida(self):
        # Superadministrador sempre pode acessar o painel de gestão do SaaS (/superadmin/)
        UserProfile.objects.create(user=self.superadmin, empresa=self.empresa, e_dono=True)
        self.empresa.trial_fim = timezone.now() - timedelta(days=1)
        self.empresa.status_assinatura = 'VENCIDA'
        self.empresa.save()

        self.client.force_login(self.superadmin)
        resp = self.client.get('/superadmin/assinaturas/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)

    def test_bloqueio_empresa_com_trial_fim_nulo(self):
        # Empresas legadas ou com trial_fim nulo devem ser bloqueadas
        self.empresa.trial_fim = None
        self.empresa.status_assinatura = 'TRIAL'
        self.empresa.save()

        self.client.force_login(self.user_dono)
        resp = self.client.get('/dashboard/', HTTP_HOST='localhost')
        self.assertRedirects(resp, '/minha-assinatura/')
        self.empresa.refresh_from_db()
        self.assertEqual(self.empresa.status_assinatura, 'VENCIDA')

    def test_modo_demonstracao_oculto_para_usuario_comum(self):
        from unittest.mock import patch
        with patch('estoque.mercadopago_service.settings.MERCADO_PAGO_ACCESS_TOKEN', ''):
            # Usuário comum não deve ver o card de modo demonstração
            self.client.force_login(self.user_dono)
            resp = self.client.get('/minha-assinatura/', HTTP_HOST='localhost')
            self.assertEqual(resp.status_code, 200)
            self.assertNotContains(resp, 'Modo Demonstração')
            self.assertNotContains(resp, 'Simular Aprovação de Pagamento')

            # Superadministrador deve ver o card para fins de teste
            UserProfile.objects.get_or_create(user=self.superadmin, defaults={'empresa': self.empresa, 'e_dono': False})
            self.client.force_login(self.superadmin)
            resp_admin = self.client.get('/minha-assinatura/', HTTP_HOST='localhost')
            self.assertEqual(resp_admin.status_code, 200)
            self.assertContains(resp_admin, 'Modo Demonstração')
            self.assertContains(resp_admin, 'Simular Aprovação de Pagamento')

    def test_usuario_comum_nao_pode_acessar_simular_pagamento(self):
        # Acesso direto à URL de simulação por usuário comum retorna 404
        self.client.force_login(self.user_dono)
        resp = self.client.get('/assinatura/simular-pagamento/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 404)

    def test_processar_aprovacao_assinatura_ativa_30_dias(self):
        from .mercadopago_service import processar_aprovacao_assinatura
        self.empresa.status_assinatura = 'VENCIDA'
        self.empresa.save()

        pag = processar_aprovacao_assinatura(
            empresa=self.empresa,
            payment_id='MP-TEST-9988',
            metodo='MERCADO_PAGO',
            dias=30
        )
        self.empresa.refresh_from_db()
        self.assertEqual(self.empresa.status_assinatura, 'ATIVA')
        self.assertTrue(self.empresa.assinatura_valida)
        self.assertGreater(self.empresa.assinatura_fim, timezone.now())
        self.assertEqual(pag.status, 'APROVADO')

    def test_superadmin_painel_e_acoes(self):
        self.client.force_login(self.superadmin)
        resp = self.client.get('/superadmin/assinaturas/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Gestão de Assinaturas & Empresas SaaS")
        self.assertContains(resp, self.empresa.nome)

        # Prorroga teste por +7 dias
        resp_prorroga = self.client.post(
            f'/superadmin/empresa/{self.empresa.id}/prorrogar/',
            data={'dias': 7},
            HTTP_HOST='localhost'
        )
        self.assertRedirects(resp_prorroga, '/superadmin/assinaturas/')
        self.empresa.refresh_from_db()
        self.assertEqual(self.empresa.status_assinatura, 'TRIAL')

        # Ativa manualmente por +30 dias
        resp_ativa = self.client.post(
            f'/superadmin/empresa/{self.empresa.id}/ativar/',
            data={'dias': 30},
            HTTP_HOST='localhost'
        )
        self.assertRedirects(resp_ativa, '/superadmin/assinaturas/')
        self.empresa.refresh_from_db()
        self.assertEqual(self.empresa.status_assinatura, 'ATIVA')

        # Verifica se a ativação manual NÃO contabilizou faturamento (R$ 0,00)
        pag_manual = PagamentoAssinatura.objects.filter(empresa=self.empresa, metodo='MANUAL_ADMIN').first()
        self.assertIsNotNone(pag_manual)
        self.assertEqual(pag_manual.valor, Decimal('0.00'))

        resp_painel = self.client.get('/superadmin/assinaturas/', HTTP_HOST='localhost')
        self.assertEqual(resp_painel.context['receita_total'], Decimal('0.00'))

        # Bloqueia empresa
        resp_bloqueio = self.client.post(
            f'/superadmin/empresa/{self.empresa.id}/bloquear/',
            HTTP_HOST='localhost'
        )
        self.empresa.refresh_from_db()
        self.assertFalse(self.empresa.ativo)


class SegurancaAssinaturasETenantTests(TestCase):
    def setUp(self):
        self.empresa1 = Empresa.objects.create(
            nome="Empresa Segura 1",
            status_assinatura="VENCIDA",
            ativo=True
        )
        self.user1 = User.objects.create_user(
            username="user1@teste.com",
            email="user1@teste.com",
            password="SenhaForte123!@#"
        )
        self.profile1 = UserProfile.objects.create(
            user=self.user1,
            empresa=self.empresa1,
            e_dono=True
        )

        self.empresa2 = Empresa.objects.create(
            nome="Empresa Alvo 2",
            status_assinatura="VENCIDA",
            ativo=True
        )
        self.user2 = User.objects.create_user(
            username="user2@teste.com",
            email="user2@teste.com",
            password="SenhaForte123!@#"
        )
        self.profile2 = UserProfile.objects.create(
            user=self.user2,
            empresa=self.empresa2,
            e_dono=True
        )

    def test_minha_assinatura_bloqueia_ativacao_forjada_sem_confirmacao_mp(self):
        """Garante que parâmetros GET forjados (?status_mp=aprovado) NÃO ativam assinatura sem confirmação da API"""
        self.client.force_login(self.user1)
        with patch('estoque.views.is_mercadopago_configured', return_value=True), \
             patch('estoque.views.consultar_pagamento_mp', return_value=None), \
             patch('estoque.views.consultar_order_mp', return_value=None):
            
            resp = self.client.get('/minha-assinatura/?status_mp=aprovado&payment_id=FAKE123456', HTTP_HOST='localhost')
            self.assertEqual(resp.status_code, 200)

            self.empresa1.refresh_from_db()
            # Deve continuar VENCIDA e sem aprovação
            self.assertEqual(self.empresa1.status_assinatura, 'VENCIDA')
            self.assertFalse(PagamentoAssinatura.objects.filter(empresa=self.empresa1, status='APROVADO').exists())

    def test_minha_assinatura_rejeita_pagamento_de_outra_empresa(self):
        """Garante que um pagamento legítimo do Mercado Pago mas pertencente a outra empresa não pode ser usado por terceiros"""
        self.client.force_login(self.user1)
        # Simula resposta da API do Mercado Pago onde o external_reference aponta para empresa2 (não empresa1)
        fake_dados_mp = {
            'id': 888888,
            'status': 'approved',
            'external_reference': str(self.empresa2.id),
            'transaction_amount': 50.00
        }
        with patch('estoque.views.is_mercadopago_configured', return_value=True), \
             patch('estoque.views.consultar_pagamento_mp', return_value=fake_dados_mp):
            
            resp = self.client.get('/minha-assinatura/?status_mp=aprovado&payment_id=888888', HTTP_HOST='localhost')
            self.assertEqual(resp.status_code, 200)

            self.empresa1.refresh_from_db()
            # Empresa 1 NÃO pode ser ativada com comprovante da Empresa 2
            self.assertEqual(self.empresa1.status_assinatura, 'VENCIDA')

    def test_simular_pagamento_bloqueado_para_usuario_comum_quando_mp_configurado(self):
        """Garante que a rota de simulação retorna 404 quando o Mercado Pago está ativo"""
        self.client.force_login(self.user1)
        with patch('estoque.views.is_mercadopago_configured', return_value=True):
            resp = self.client.get('/assinatura/simular-pagamento/', HTTP_HOST='localhost')
            self.assertEqual(resp.status_code, 404)

    def test_sanitizacao_ids_prevenindo_path_traversal_ssrf(self):
        """Garante que IDs com caracteres maliciosos ou tentativas de traversal são barrados pelo sanitizador"""
        from .mercadopago_service import consultar_pagamento_mp, consultar_order_mp
        with patch('estoque.mercadopago_service.settings.MERCADO_PAGO_ACCESS_TOKEN', 'TOKEN-VALIDO'):
            self.assertIsNone(consultar_pagamento_mp('../../../etc/passwd'))
            self.assertIsNone(consultar_pagamento_mp('12345; DROP TABLE'))
            self.assertIsNone(consultar_order_mp('ORD<script>alert(1)</script>'))
            self.assertIsNone(consultar_order_mp('../../v1/oauth'))

    def test_webhook_rejeita_payload_excessivo_e_id_invalido(self):
        """Garante que o Webhook rejeita payloads maiores que 64KB e IDs malformados"""
        # Payload > 64KB
        payload_gigante = b'{"dados": "' + (b'A' * 70000) + b'"}'
        resp = self.client.post('/api/mercadopago/webhook/', data=payload_gigante, content_type='application/json', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 400)

        # ID malformado com path traversal
        resp_id_invalido = self.client.post('/api/mercadopago/webhook/?id=../../malicioso', HTTP_HOST='localhost')
        self.assertEqual(resp_id_invalido.status_code, 400)

    def test_idempotencia_processar_aprovacao_assinatura(self):
        """Garante que múltiplos processamentos com mesmo ID não duplicam a vigência de dias"""
        from .mercadopago_service import processar_aprovacao_assinatura
        p1 = processar_aprovacao_assinatura(
            empresa=self.empresa1,
            payment_id='PAY-IDEMP-001',
            preference_id='PREF-IDEMP-001',
            dias=30
        )
        self.empresa1.refresh_from_db()
        fim_inicial = self.empresa1.assinatura_fim

        # Segunda chamada idêntica
        p2 = processar_aprovacao_assinatura(
            empresa=self.empresa1,
            payment_id='PAY-IDEMP-001',
            preference_id='PREF-IDEMP-001',
            dias=30
        )
        self.empresa1.refresh_from_db()
        # Data de vigência deve permanecer inalterada (30 dias, e não 60 dias)
        self.assertEqual(self.empresa1.assinatura_fim, fim_inicial)
        self.assertEqual(PagamentoAssinatura.objects.filter(empresa=self.empresa1, status='APROVADO').count(), 1)

    def test_idempotencia_cruzada_webhook_e_retorno_mp(self):
        """
        Garante que notificações concorrentes com IDs correlacionados (Merchant Order,
        Payment e Preference ID) unificam o registro e NUNCA duplicam a vigência de dias.
        """
        from .mercadopago_service import processar_aprovacao_assinatura
        # 1. Cria pendência como no início do checkout
        PagamentoAssinatura.objects.create(
            empresa=self.empresa1,
            valor=Decimal('50.00'),
            metodo='MERCADO_PAGO',
            status='PENDENTE',
            mp_preference_id='PREF-TEST-XYZ-123'
        )

        # 2. Primeira notificação (Webhook de Merchant Order)
        p1 = processar_aprovacao_assinatura(
            empresa=self.empresa1,
            payment_id='180707030360',
            preference_id='PREF-TEST-XYZ-123',
            order_id='180707030360',
            dias=30
        )
        self.empresa1.refresh_from_db()
        fim_esperado = self.empresa1.assinatura_fim

        # 3. Segunda notificação (Webhook de Payment com payment_id real e order_id)
        p2 = processar_aprovacao_assinatura(
            empresa=self.empresa1,
            payment_id='44709047309',
            preference_id=None,
            order_id='180707030360',
            dias=30
        )

        # 4. Terceira chamada (Redirecionamento do comprador com payment_id e preference_id)
        p3 = processar_aprovacao_assinatura(
            empresa=self.empresa1,
            payment_id='44709047309',
            preference_id='PREF-TEST-XYZ-123',
            order_id=None,
            dias=30
        )

        self.empresa1.refresh_from_db()
        # Não pode ter concedido 60 ou 90 dias, exatamente 30 dias
        self.assertEqual(self.empresa1.assinatura_fim, fim_esperado)

        # Apenas 1 registro aprovado existente
        aprovados = PagamentoAssinatura.objects.filter(empresa=self.empresa1, status='APROVADO')
        self.assertEqual(aprovados.count(), 1)

        registro = aprovados.first()
        self.assertEqual(registro.mp_payment_id, '44709047309')
        self.assertEqual(registro.mp_order_id, '180707030360')
        self.assertEqual(registro.mp_preference_id, 'PREF-TEST-XYZ-123')

    def test_get_empresa_usuario_com_anonymous_user(self):
        """Garante que AnonymousUser não gera exceção nem vaza contexto"""
        from django.contrib.auth.models import AnonymousUser
        from .views import get_empresa_usuario
        anon = AnonymousUser()
        self.assertIsNone(get_empresa_usuario(anon))
        self.assertIsNone(get_empresa_usuario(None))

    def test_imprimir_cupom_venda_sucesso(self):
        """Garante que a visualização do cupom térmico renderiza perfeitamente os dados da venda"""
        self.empresa1.status_assinatura = 'ATIVA'
        self.empresa1.assinatura_fim = timezone.now() + timedelta(days=30)
        self.empresa1.save()

        venda = Venda.objects.create(
            empresa=self.empresa1,
            codigo_venda="VD-TEST-998877",
            usuario=self.user1,
            valor_subtotal=100.00,
            desconto=10.00,
            valor_total=90.00,
            forma_pagamento='PIX',
            status='CONCLUIDA',
            status_pagamento='PAGO'
        )

        self.client.force_login(self.user1)
        resp = self.client.get(f'/vendas/{venda.pk}/cupom/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/cupom_venda.html')
        self.assertContains(resp, "COMPROVANTE NÃO FISCAL")
        self.assertContains(resp, self.empresa1.nome.upper())
        self.assertContains(resp, "VD-TEST-998877")
        self.assertContains(resp, "R$ 90,00")
        self.assertNotContains(resp, "OPERADOR:")
        self.assertNotContains(resp, "STATUS:")

    def test_imprimir_cupom_venda_isolamento_multitenant(self):
        """Garante que um usuário não pode imprimir cupom térmico de outra empresa (retorna 404)"""
        self.empresa1.status_assinatura = 'ATIVA'
        self.empresa1.assinatura_fim = timezone.now() + timedelta(days=30)
        self.empresa1.save()

        venda_empresa2 = Venda.objects.create(
            empresa=self.empresa2,
            codigo_venda="VD-ALVO-123456",
            usuario=self.user2,
            valor_subtotal=50.00,
            valor_total=50.00,
            forma_pagamento='DINHEIRO',
            status='CONCLUIDA'
        )

        self.client.force_login(self.user1)
        resp = self.client.get(f'/vendas/{venda_empresa2.pk}/cupom/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 404)


class TabelaPrecosTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(
            nome='Empresa Precificacao',
            cnpj='99.888.777/0001-66',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=30)
        )
        self.user = User.objects.create_user(username='gestor_precos', password='password123')
        self.perfil = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)

    def test_produto_padrao_nao_disponivel_para_venda(self):
        """Por padrão todos os itens não são destinados à venda (disponivel_venda=False, preco_venda=0.00)"""
        produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Item Insumo Padrão'
        )
        self.assertFalse(produto.disponivel_venda)
        self.assertEqual(float(produto.preco_venda), 0.0)

    def test_produto_criacao_com_preco_registra_historico(self):
        """Ao cadastrar produto com preço de venda, um registro em HistoricoPreco é criado"""
        self.client.force_login(self.user)
        resp = self.client.post('/novo/', {
            'nome': 'Produto Novo Para Venda',
            'unidade': 'UN',
            'estoque_minimo': 5,
            'controla_lote': True,
            'disponivel_venda': True,
            'preco_venda': '49.90',
        }, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        produto = Produto.objects.get(empresa=self.empresa, nome='Produto Novo Para Venda')
        self.assertTrue(produto.disponivel_venda)
        self.assertEqual(float(produto.preco_venda), 49.90)

        historico = HistoricoPreco.objects.filter(produto=produto)
        self.assertEqual(historico.count(), 1)
        h = historico.first()
        self.assertEqual(float(h.preco_anterior), 0.0)
        self.assertEqual(float(h.preco_novo), 49.90)
        self.assertEqual(h.usuario, self.user)

    def test_produto_edicao_preco_registra_novo_historico(self):
        """Ao editar o preço de venda de um produto, novo registro de histórico é criado"""
        produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Produto Alteracao',
            disponivel_venda=True,
            preco_venda=30.00
        )
        HistoricoPreco.objects.create(
            empresa=self.empresa,
            produto=produto,
            preco_anterior=0.00,
            preco_novo=30.00,
            usuario=self.user,
            motivo="Inicial"
        )

        self.client.force_login(self.user)
        resp = self.client.post(f'/editar/{produto.pk}/', {
            'nome': 'Produto Alteracao',
            'unidade': 'UN',
            'estoque_minimo': 5,
            'controla_lote': True,
            'disponivel_venda': True,
            'preco_venda': '45.00',
        }, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        produto.refresh_from_db()
        self.assertEqual(float(produto.preco_venda), 45.00)

        historico = HistoricoPreco.objects.filter(produto=produto).order_by('-data_alteracao')
        self.assertEqual(historico.count(), 2)
        mais_recente = historico.first()
        self.assertEqual(float(mais_recente.preco_anterior), 30.00)
        self.assertEqual(float(mais_recente.preco_novo), 45.00)

    def test_calculo_margem_e_markup(self):
        """Garante a precisão das properties margem_lucro, markup e lucro_unitario"""
        produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Produto Margens',
            disponivel_venda=True,
            preco_venda=100.00
        )
        Lote.objects.create(
            produto=produto,
            numero_lote='LOTE-01',
            preco_compra=60.00,
            quantidade_inicial=10,
            quantidade_atual=10,
            status='ATIVO'
        )

        # Custo = 60.00, Venda = 100.00
        # Margem = ((100 - 60) / 100) * 100 = 40.0%
        # Markup = ((100 - 60) / 60) * 100 = 66.67%
        # Lucro Unitário = 40.00
        self.assertEqual(produto.preco_medio, 60.00)
        self.assertEqual(produto.margem_lucro, 40.0)
        self.assertEqual(produto.markup, 66.67)
        self.assertEqual(produto.lucro_unitario, 40.00)

    def test_tabela_precos_view_carrega_com_sucesso(self):
        """Garante que a rota /tabela-precos/ responde 200 e lista estritamente produtos para venda"""
        p_venda = Produto.objects.create(empresa=self.empresa, nome='Item Venda 1', disponivel_venda=True, preco_venda=25.00)
        p_insumo = Produto.objects.create(empresa=self.empresa, nome='Item Insumo 2', disponivel_venda=False, preco_venda=0.00)

        self.client.force_login(self.user)
        resp = self.client.get('/tabela-precos/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        # Na tabela de preços (page_obj), apenas p_venda deve constar
        self.assertEqual(list(resp.context['page_obj']), [p_venda])
        self.assertContains(resp, 'Item Venda 1')
        self.assertContains(resp, 'Tabela de Preços de Venda')
        # O insumo consta no select de inclusão de novos itens na tabela
        self.assertIn(p_insumo, resp.context['produtos_insumo'])

    def test_lista_produtos_filtro_venda_e_insumo(self):
        """Testa filtros de itens de venda e insumo na tela de estoque geral"""
        p_venda = Produto.objects.create(empresa=self.empresa, nome='Cabo de Rede Para Venda', disponivel_venda=True, preco_venda=50.00)
        p_insumo = Produto.objects.create(empresa=self.empresa, nome='Chave Phillips Insumo', disponivel_venda=False, preco_venda=0.00)

        self.client.force_login(self.user)

        # Filtro tipo=venda
        resp_venda = self.client.get('/produtos/?tipo=venda', HTTP_HOST='localhost')
        self.assertEqual(resp_venda.status_code, 200)
        self.assertContains(resp_venda, 'Cabo de Rede Para Venda')
        self.assertNotContains(resp_venda, 'Chave Phillips Insumo')

        # Filtro tipo=insumo
        resp_insumo = self.client.get('/produtos/?tipo=insumo', HTTP_HOST='localhost')
        self.assertEqual(resp_insumo.status_code, 200)
        self.assertContains(resp_insumo, 'Chave Phillips Insumo')
        self.assertNotContains(resp_insumo, 'Cabo de Rede Para Venda')

    def test_atualizar_preco_produto_api(self):
        """API de atualização rápida de preço atualiza o produto e registra histórico"""
        produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Produto API Preco',
            disponivel_venda=False,
            preco_venda=0.00
        )

        self.client.force_login(self.user)
        resp = self.client.post(f'/api/produto/{produto.pk}/atualizar-preco/', {
            'preco_venda': '88.50',
            'disponivel_venda': 'true',
            'motivo': 'Ajuste via teste automatizado'
        }, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(data['preco_venda'], '88.50')
        self.assertTrue(data['disponivel_venda'])

        produto.refresh_from_db()
        self.assertEqual(float(produto.preco_venda), 88.50)
        self.assertTrue(produto.disponivel_venda)

        historico = HistoricoPreco.objects.filter(produto=produto)
        self.assertEqual(historico.count(), 1)
        self.assertEqual(float(historico.first().preco_novo), 88.50)
        self.assertEqual(historico.first().motivo, 'Ajuste via teste automatizado')

    def test_api_historico_precos(self):
        """API retorna lista de registros de histórico do produto"""
        produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Produto Historico API',
            preco_venda=120.00
        )
        HistoricoPreco.objects.create(
            empresa=self.empresa,
            produto=produto,
            preco_anterior=100.00,
            preco_novo=120.00,
            usuario=self.user,
            motivo="Reajuste fornecedor"
        )

        self.client.force_login(self.user)
        resp = self.client.get(f'/api/produto/{produto.pk}/historico-precos/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['status'], 'success')
        self.assertEqual(len(data['historico']), 1)
        self.assertEqual(data['historico'][0]['preco_anterior'], '100.00')
        self.assertEqual(data['historico'][0]['preco_novo'], '120.00')

    def test_historico_produto_view_and_properties(self):
        """Testa a view historico_produto, context variables, KPIs e propriedades de modelo"""
        produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Teclado Mecânico RGB',
            sku='TEC-001',
            disponivel_venda=True,
            preco_venda=Decimal('150.00'),
            estoque_minimo=10
        )
        # 1. Entrada de Lote
        lote = Lote.objects.create(
            produto=produto,
            numero_lote='LOTE-2026-A',
            preco_compra=Decimal('80.00'),
            quantidade_inicial=20,
            quantidade_atual=15,
            status='ATIVO'
        )
        self.assertEqual(lote.custo_total, Decimal('1600.00'))

        # 2. Saída / Venda
        saida = SaidaEstoque.objects.create(
            produto=produto,
            quantidade=5,
            motivo='Venda PDV #1001',
            usuario=self.user,
            valor_venda=Decimal('150.00'),
            lote=lote
        )
        self.assertEqual(saida.subtotal, Decimal('750.00'))

        # 3. Alteração de Preço
        hp = HistoricoPreco.objects.create(
            empresa=self.empresa,
            produto=produto,
            preco_anterior=Decimal('120.00'),
            preco_novo=Decimal('150.00'),
            usuario=self.user,
            motivo="Reajuste inflacionário"
        )
        self.assertEqual(hp.variacao_valor, Decimal('30.00'))
        self.assertEqual(hp.variacao_percentual, 25.0)

        # 4. Requisição à View historico_produto
        self.client.force_login(self.user)
        response = self.client.get(reverse('historico_produto', args=[produto.pk]), HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 200)

        # Verifica dados no contexto
        self.assertIn('chart_labels_json', response.context)
        self.assertIn('chart_custo_json', response.context)
        self.assertIn('chart_venda_json', response.context)
        self.assertIn('chart_tabela_json', response.context)
        self.assertIn('total_investido', response.context)
        self.assertIn('total_faturado', response.context)
        self.assertIn('custo_medio', response.context)
        self.assertIn('margem_atual', response.context)
        self.assertIn('markup_atual', response.context)
        self.assertIn('lucro_unitario', response.context)

        self.assertEqual(response.context['total_entradas_qtd'], 20)
        self.assertEqual(response.context['total_saidas_qtd'], 5)
        self.assertEqual(response.context['total_investido'], 1600.0)
        self.assertEqual(response.context['total_faturado'], 750.0)
        self.assertEqual(response.context['custo_medio'], 80.0)
        self.assertEqual(response.context['lucro_unitario'], 70.0)

        # Verifica conteúdo renderizado no HTML
        content = response.content.decode('utf-8')
        self.assertIn('Teclado Mecânico RGB', content)
        self.assertIn('TEC-001', content)
        self.assertIn('Painel Gráfico de Inteligência de Estoque', content)
        self.assertIn('Evolução de Preços (R$)', content)
        self.assertIn('Fluxo de Movimentação (Qtd)', content)
        self.assertIn('LOTE-2026-A', content)
        self.assertIn('Venda PDV #1001', content)
        self.assertIn('Reajuste inflacionário', content)


class SimuladorPrecoMultiImpostosTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(
            nome='Empresa Simulador',
            cnpj='11.222.333/0001-44',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=30)
        )
        self.user = User.objects.create_user(username='gestor_simulador', password='password123')
        self.perfil = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        self.client.force_login(self.user)

        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Smartphone Pro Max',
            sku='PHONE-001',
            disponivel_venda=True,
            preco_venda=Decimal('2500.00')
        )
        self.lote = Lote.objects.create(
            produto=self.produto,
            numero_lote='LT-PHONE-01',
            preco_compra=Decimal('1000.00'),
            quantidade_inicial=10,
            quantidade_atual=10,
            status='ATIVO'
        )

        self.aliq_icms = AliquotaImposto.objects.create(
            empresa=self.empresa,
            nome='ICMS',
            percentual=Decimal('18.00')
        )
        self.aliq_pis = AliquotaImposto.objects.create(
            empresa=self.empresa,
            nome='PIS',
            percentual=Decimal('1.65')
        )
        self.aliq_cofins = AliquotaImposto.objects.create(
            empresa=self.empresa,
            nome='COFINS',
            percentual=Decimal('7.60')
        )

    def test_simulador_view_renderiza_multi_impostos(self):
        """Garante que a tela do simulador de preços carrega os elementos de seleção múltipla de impostos"""
        resp = self.client.get('/simulador/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'containerListaImpostos')
        self.assertContains(resp, 'badgeCargaTributariaTotal')
        self.assertContains(resp, 'btnLimparImpostos')
        self.assertContains(resp, 'ICMS')
        self.assertContains(resp, 'PIS')
        self.assertContains(resp, 'COFINS')

    def test_criar_e_excluir_aliquota_api(self):
        """Testa criação e exclusão de alíquotas via API AJAX"""
        resp_cria = self.client.post('/api/aliquotas/criar/', {
            'nome': 'ISSQN Serviços',
            'percentual': '5.00'
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest', HTTP_HOST='localhost')
        self.assertEqual(resp_cria.status_code, 200)
        data = resp_cria.json()
        self.assertEqual(data['status'], 'success')
        aliq_id = data['id']

        aliq = AliquotaImposto.objects.get(id=aliq_id, empresa=self.empresa)
        self.assertEqual(aliq.nome, 'ISSQN Serviços')
        self.assertEqual(float(aliq.percentual), 5.0)

        # Excluir
        resp_del = self.client.post(f'/api/aliquotas/excluir/{aliq_id}/', HTTP_X_REQUESTED_WITH='XMLHttpRequest', HTTP_HOST='localhost')
        self.assertEqual(resp_del.status_code, 200)
        self.assertFalse(AliquotaImposto.objects.filter(id=aliq_id).exists())

    def test_salvar_simulacao_com_multiplos_impostos(self):
        """Testa salvar simulação no banco com múltiplos impostos agregados"""
        payload = {
            'produto_id': self.produto.id,
            'preco_custo': 100.00,
            'quantidade_estoque': 10,
            'preco_custo_futuro': '',
            'quantidade_futura': '',
            'frete_valor': 10.00,
            'tipo_frete': 'valor',
            'outros_valor': 0,
            'tipo_outros': 'valor',
            'aliquota_nome': 'ICMS (18.00%) + PIS (1.65%) + COFINS (7.60%)',
            'aliquota_percentual': 27.25,
            'margem_desejada': 20.00,
            'metodo': 'inside',
            'preco_sugerido': 208.53,
            'preco_praticado': 210.00,
            'lucro_liquido': 42.78,
            'margem_realizada': 20.37
        }

        resp = self.client.post(
            '/api/simulacoes/salvar/',
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost'
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['status'], 'success')

        simulacao = SimulacaoPreco.objects.get(id=data['id'], empresa=self.empresa)
        self.assertEqual(simulacao.produto, self.produto)
        self.assertEqual(simulacao.aliquota_nome, 'ICMS (18.00%) + PIS (1.65%) + COFINS (7.60%)')
        self.assertEqual(float(simulacao.aliquota_percentual), 27.25)
        self.assertEqual(float(simulacao.preco_praticado), 210.00)

    def test_simulador_pdf_com_multiplos_impostos(self):
        """Testa geração de relatório PDF com detalhamento de múltiplos impostos"""
        aliquotas_ids = f"{self.aliq_icms.id},{self.aliq_pis.id},{self.aliq_cofins.id}"
        url = (
            f"/simulador/pdf/?produto_id={self.produto.id}"
            f"&preco_custo=100.00&quantidade_estoque=10"
            f"&frete_valor=0&tipo_frete=valor&outros_valor=0&tipo_outros=valor"
            f"&aliquotas_ids={aliquotas_ids}&margem_desejada=20"
            f"&metodo=inside&preco_praticado=200.00"
        )
        resp = self.client.get(url, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'ICMS')
        self.assertContains(resp, 'PIS')
        self.assertContains(resp, 'COFINS')
        self.assertContains(resp, 'Total de Impostos')
        self.assertContains(resp, '27,25%')
        self.assertContains(resp, 'Markup Realizado')

    def test_regras_matematicas_precificacao_negocio(self):
        """
        Validação matemática rigorosa das fórmulas comerciais:
        1. Custo Efetivo: C = 100.00
        2. Impostos Acumulados (ICMS 18% + PIS 1.65% + COFINS 7.60%): I = 27.25%
        3. Margem Desejada: M = 20.00%
        """
        custo = 100.00
        imposto_pct = 27.25
        margem_pct = 20.00

        # MARKUP DIVISOR (Inside - Margem sobre Faturamento Bruto)
        # Preço Sugerido = Custo / (1 - (I% + M%)) = 100 / (1 - 0.4725) = 100 / 0.5275 = 189.57
        divisor_divisor = (100 - (imposto_pct + margem_pct)) / 100
        preco_sugerido_divisor = round(custo / divisor_divisor, 2)
        self.assertEqual(preco_sugerido_divisor, 189.57)

        # Se praticar 189.57:
        imposto_val = round(preco_sugerido_divisor * (imposto_pct / 100), 2)
        receita_liquida = round(preco_sugerido_divisor - imposto_val, 2)
        lucro_liquido = round(receita_liquida - custo, 2)
        margem_realizada = round((lucro_liquido / preco_sugerido_divisor) * 100, 2)
        # 189.57 * 0.2725 = 51.66
        # Receita Líquida = 189.57 - 51.66 = 137.91
        # Lucro = 137.91 - 100.00 = 37.91
        # Margem = 37.91 / 189.57 = 19.998% (~20.0%)
        self.assertAlmostEqual(margem_realizada, 20.0, places=1)

        # MARKUP MULTIPLICADOR (Sobre Custo com Gross-Up Tributário)
        # Preço Sugerido = (Custo * (1 + M%)) / (1 - I%) = (100 * 1.20) / (1 - 0.2725) = 120 / 0.7275 = 164.95
        divisor_multiplicador = (100 - imposto_pct) / 100
        preco_sugerido_multiplicador = round((custo * (1 + margem_pct / 100)) / divisor_multiplicador, 2)
        self.assertEqual(preco_sugerido_multiplicador, 164.95)

        # Se praticar 164.95:
        imposto_val_mult = round(preco_sugerido_multiplicador * (imposto_pct / 100), 2)
        receita_liquida_mult = round(preco_sugerido_multiplicador - imposto_val_mult, 2)
        lucro_liquido_mult = round(receita_liquida_mult - custo, 2)
        markup_realizado = round((lucro_liquido_mult / custo) * 100, 2)
        # 164.95 * 0.2725 = 44.95
        # Receita Líquida = 164.95 - 44.95 = 120.00
        # Lucro = 120.00 - 100.00 = 20.00
        # Markup = 20.00 / 100.00 = 20.0%
        self.assertEqual(markup_realizado, 20.0)

        # PONTO DE EQUILÍBRIO (Preço Mínimo para Lucro = 0)
        # Preço Mínimo = Custo / (1 - I%) = 100 / 0.7275 = 137.46
        preco_equilibrio = round(custo / divisor_multiplicador, 2)
        self.assertEqual(preco_equilibrio, 137.46)
        imposto_eq = round(preco_equilibrio * (imposto_pct / 100), 2)
        receita_liq_eq = round(preco_equilibrio - imposto_eq, 2)
        lucro_eq = round(receita_liq_eq - custo, 2)
        self.assertEqual(lucro_eq, 0.0)


class BackupSystemTests(TestCase):
    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            username='admin_backup',
            email='admin@backup.com',
            password='AdminPassword123!'
        )
        self.empresa = Empresa.objects.create(
            nome='Empresa Backup Teste',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=30)
        )
        self.user_comum = User.objects.create_user(
            username='usuario_comum',
            email='comum@backup.com',
            password='Password123!'
        )
        self.perfil = UserProfile.objects.create(
            user=self.user_comum,
            empresa=self.empresa,
            e_dono=False
        )

    def test_bloqueio_acesso_painel_backups_usuario_nao_superadmin(self):
        self.client.force_login(self.user_comum)
        resp = self.client.get('/backups/', HTTP_HOST='localhost')
        self.assertRedirects(resp, '/dashboard/')

    def test_acesso_liberado_painel_backups_superadmin(self):
        self.client.force_login(self.superadmin)
        resp = self.client.get('/backups/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Gerenciador de Backups')
        self.assertContains(resp, 'Restaurar Backup do Computador')
        self.assertContains(resp, 'Executar Migrações')
        self.assertContains(resp, 'Sincronização de Esquema do Banco de Dados')

    def test_criar_backup_requer_superadmin(self):
        self.client.force_login(self.user_comum)
        resp = self.client.post('/backups/criar/', HTTP_HOST='localhost')
        self.assertRedirects(resp, '/dashboard/')

    def test_restaurar_backup_upload_bloqueio_nao_superadmin(self):
        self.client.force_login(self.user_comum)
        arquivo = SimpleUploadedFile("backup.json", b"[]", content_type="application/json")
        resp = self.client.post('/backups/restaurar-upload/', {'arquivo_backup': arquivo}, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/dashboard/')

    def test_restaurar_backup_upload_rejeita_arquivo_invalido(self):
        self.client.force_login(self.superadmin)
        # 1. Arquivo não .json
        arquivo_txt = SimpleUploadedFile("backup.txt", b"conteudo de texto", content_type="text/plain")
        resp = self.client.post('/backups/restaurar-upload/', {'arquivo_backup': arquivo_txt}, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/backups/')

        # 2. JSON malformado
        arquivo_corrompido = SimpleUploadedFile("backup.json", b"{corrompido: true", content_type="application/json")
        resp2 = self.client.post('/backups/restaurar-upload/', {'arquivo_backup': arquivo_corrompido}, HTTP_HOST='localhost')
        self.assertRedirects(resp2, '/backups/')

    def test_restaurar_backup_upload_valido_sucesso(self):
        self.client.force_login(self.superadmin)
        # Cria uma fixture JSON válida do Django para uma categoria
        fixture_data = [
            {
                "model": "estoque.categoria",
                "pk": 8888,
                "fields": {
                    "empresa": self.empresa.id,
                    "nome": "Categoria Restaurada Via Upload"
                }
            }
        ]
        conteudo = json.dumps(fixture_data).encode('utf-8')
        arquivo_valido = SimpleUploadedFile("backup_valido.json", conteudo, content_type="application/json")

        resp = self.client.post('/backups/restaurar-upload/', {'arquivo_backup': arquivo_valido}, HTTP_HOST='localhost')
        self.assertRedirects(resp, '/backups/')

        # Confirma que a categoria foi restaurada no banco
        self.assertTrue(Categoria.objects.filter(id=8888, nome="Categoria Restaurada Via Upload").exists())

    def test_executar_migracoes_superadmin_bloqueio_e_sucesso(self):
        """Testa restrição de segurança e execução de migrações do banco pelo painel web"""
        # 1. Usuário comum é bloqueado com 404
        self.client.force_login(self.user_comum)
        resp_bloqueado = self.client.get(reverse('executar_migracoes_superadmin'), HTTP_HOST='localhost')
        self.assertEqual(resp_bloqueado.status_code, 404)

        # 2. Superadmin executa com sucesso
        self.client.force_login(self.superadmin)
        resp_ok = self.client.get(reverse('executar_migracoes_superadmin'), HTTP_HOST='localhost')
        self.assertEqual(resp_ok.status_code, 200)
        self.assertContains(resp_ok, 'Execução de Migrações')
        self.assertContains(resp_ok, 'Gerenciador de Backups')
        self.assertContains(resp_ok, 'python manage.py migrate')


class MercadoPagoRequisitosHomologacaoTestCase(TestCase):
    """
    Testes unitários para validar todos os requisitos e recomendações
    do Checklist de Homologação e Qualidade do Mercado Pago.
    """
    def setUp(self):
        self.user = User.objects.create_user(
            username='comprador_teste',
            first_name='Carlos',
            last_name='Silva',
            email='carlos.silva@teste.com'
        )
        self.empresa = Empresa.objects.create(
            nome='JG Comércio e TI',
            cnpj='12.345.678/0001-99'
        )
        UserProfile.objects.create(
            user=self.user,
            empresa=self.empresa,
            e_dono=True
        )

    @patch('mercadopago.SDK')
    def test_preference_payload_completo_requisitos(self, mock_sdk_class):
        from django.test import RequestFactory
        from estoque.mercadopago_service import criar_preferencia_assinatura

        mock_sdk_instance = MagicMock()
        mock_sdk_class.return_value = mock_sdk_instance
        mock_pref = MagicMock()
        mock_sdk_instance.preference.return_value = mock_pref
        mock_pref.create.return_value = {
            'status': 201,
            'response': {
                'id': '3707862372-test-pref-id',
                'init_point': 'https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=3707862372-test-pref-id',
                'sandbox_init_point': 'https://sandbox.mercadopago.com.br/checkout/v1/redirect?pref_id=3707862372-test-pref-id'
            }
        }

        rf = RequestFactory()
        request = rf.get('/minha-assinatura/', SERVER_NAME='localhost')
        request.user = self.user

        resultado = criar_preferencia_assinatura(self.empresa, request)

        self.assertFalse(resultado['simulacao'])
        self.assertEqual(resultado['id'], '3707862372-test-pref-id')
        self.assertEqual(resultado['init_point'], 'https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=3707862372-test-pref-id')

        # Verifica chamada ao SDK
        mock_pref.create.assert_called_once()
        payload_enviado = mock_pref.create.call_args[0][0]

        # 1. Config / Statement Descriptor (+12 pontos)
        self.assertEqual(payload_enviado['statement_descriptor'], 'JGTECH')
        self.assertEqual(payload_enviado['config']['statement_descriptor'], 'JGTECH')

        # 2. Payer: Nome (+5 pts) e Sobrenome (+5 pts)
        self.assertEqual(payload_enviado['payer']['first_name'], 'Carlos')
        self.assertEqual(payload_enviado['payer']['last_name'], 'Silva')
        self.assertEqual(payload_enviado['payer']['email'], 'carlos.silva@teste.com')

        # 3. Payer: Identificação (+5 pts)
        self.assertIn('identification', payload_enviado['payer'])
        self.assertEqual(payload_enviado['payer']['identification']['type'], 'CNPJ')
        self.assertEqual(payload_enviado['payer']['identification']['number'], '12345678000199')

        # 4. Payer: Telefone (Boa prática)
        self.assertIn('phone', payload_enviado['payer'])
        self.assertIn('area_code', payload_enviado['payer']['phone'])
        self.assertIn('number', payload_enviado['payer']['phone'])

        # 5. Additional Info Antifraude: data_reg (+1 pt), primeira_compra, auth_type
        self.assertIn('additional_info', payload_enviado)
        self.assertIn('payer', payload_enviado['additional_info'])
        add_payer = payload_enviado['additional_info']['payer']
        self.assertIn('registration_date', add_payer)
        self.assertTrue(add_payer['is_first_purchase_online'])
        self.assertEqual(add_payer['authentication_type'], 'native')

        # 6. Items: category_id (+2 pts), description (+5 pts), external_code
        item = payload_enviado['items'][0]
        self.assertEqual(item['category_id'], 'services')
        self.assertEqual(item['external_code'], f'ASSINATURA-JGTECH-{self.empresa.id}')
        self.assertIn('JGTECH', item['description'])

        # 7. Exclusão de boleto (apenas Pix e Cartões)
        excluidos = [x['id'] for x in payload_enviado['payment_methods']['excluded_payment_types']]
        self.assertIn('ticket', excluidos)

    @patch('mercadopago.SDK')
    def test_gerar_order_homologacao_mp_via_sdk(self, mock_sdk_class):
        mock_sdk_instance = MagicMock()
        mock_sdk_class.return_value = mock_sdk_instance
        mock_order = MagicMock()
        mock_sdk_instance.order.return_value = mock_order

        mock_order.create.return_value = {
            'status': 201,
            'response': {
                'id': 'ORDTST01MTESTE123',
                'checkout_url': 'https://www.mercadopago.com.br/checkout/v1/redirect?order_id=ORDTST01MTESTE123'
            }
        }

        from estoque.mercadopago_service import gerar_order_homologacao_mp
        res = gerar_order_homologacao_mp(self.empresa)
        self.assertIsNotNone(res)
        self.assertEqual(res['id'], 'ORDTST01MTESTE123')
        self.assertIn('ORDTST01MTESTE123', res['checkout_url'])

        mock_order.create.assert_called_once()
        payload = mock_order.create.call_args[0][0]
        self.assertEqual(payload['config']['statement_descriptor'], 'JGTECH')
        self.assertEqual(payload['items'][0]['category_id'], 'services')

    def test_salvar_order_id_pagamento_superadmin(self):
        """Garante que o superadmin consegue salvar o Order ID completo no pagamento"""
        superuser = User.objects.create_superuser('admin_saas', 'admin@teste.com', 'pass1234')
        pag = PagamentoAssinatura.objects.create(
            empresa=self.empresa,
            valor=Decimal('50.00'),
            metodo='MERCADO_PAGO',
            status='PENDENTE',
            mp_preference_id='PREF-TEMP-123'
        )
        self.assertIsNone(pag.mp_order_id)
        self.assertIsNone(pag.order_id_exibicao)

        url = f"/superadmin/pagamento/{pag.id}/salvar-order-id/"
        full_order_id = "ORDTST01M3A2C8WFYB52ARVXW4G3Y6D5"

        # Usuário comum não pode salvar (404)
        self.client.force_login(self.user)
        resp_comum = self.client.post(url, {'order_id': full_order_id})
        self.assertEqual(resp_comum.status_code, 404)

        # Superuser salva o Order ID no formato completo
        self.client.force_login(superuser)
        resp = self.client.post(url, {'order_id': full_order_id})
        self.assertEqual(resp.status_code, 302)
        self.assertRedirects(resp, '/superadmin/assinaturas/')

        pag.refresh_from_db()
        self.assertEqual(pag.mp_order_id, full_order_id)
        self.assertEqual(pag.order_id_exibicao, full_order_id)

    def test_processar_aprovacao_persiste_mp_order_id(self):
        """Garante que processar_aprovacao_assinatura salva o Order ID informado"""
        from estoque.mercadopago_service import processar_aprovacao_assinatura
        order_id_teste = "ORDTST01M3A2C8WFYB52ARVXW4G3Y6D5"
        pag = processar_aprovacao_assinatura(
            empresa=self.empresa,
            payment_id="179671490547",
            preference_id=order_id_teste,
            order_id=order_id_teste,
            metodo='MERCADO_PAGO',
            valor=Decimal('50.00')
        )
        self.assertEqual(pag.mp_order_id, order_id_teste)
        self.assertEqual(pag.order_id_exibicao, order_id_teste)
        self.assertEqual(pag.mp_payment_id, "179671490547")

    def test_iniciar_checkout_teste_superadmin_bloqueia_usuario_comum(self):
        """Garante que usuários comuns não conseguem acessar o endpoint de pagamento de teste de R$ 1,00"""
        self.client.force_login(self.user)
        resp = self.client.get('/superadmin/pagamento-teste-1-real/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 404)

    @patch('estoque.views.criar_preferencia_assinatura')
    def test_iniciar_checkout_teste_superadmin_sucesso(self, mock_criar_pref):
        """Garante que o superadmin gera pagamento de R$ 1,00 com pendência e redirecionamento correto"""
        superuser = User.objects.create_superuser('super_tester', 'tester@saas.com', 'adminPass123!')
        mock_criar_pref.return_value = {
            'id': 'PREF-TEST-1REAL',
            'init_point': 'https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=PREF-TEST-1REAL',
            'order_id': 'ORD01M3TESTE123',
            'simulacao': False,
            'valor': Decimal('1.00'),
            'dias': 1,
        }

        self.client.force_login(superuser)
        resp = self.client.get('/superadmin/pagamento-teste-1-real/', HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, 'https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=PREF-TEST-1REAL')

        # Verifica se o pagamento de R$ 1,00 foi registrado como pendente
        pag = PagamentoAssinatura.objects.filter(mp_preference_id='PREF-TEST-1REAL').first()
        self.assertIsNotNone(pag)
        self.assertEqual(pag.valor, Decimal('1.00'))
        self.assertEqual(pag.status, 'PENDENTE')
        self.assertEqual(pag.mp_order_id, 'ORD01M3TESTE123')
        self.assertEqual(pag.dias_concedidos, 1)


class EmprestimoTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='operador', password='password123')
        self.empresa = Empresa.objects.create(nome='Oficina Central', cnpj='99.888.777/0001-11')
        UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)

        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Furadeira Bosch 750W',
            unidade='UN',
            ativo=True
        )
        self.lote_a = Lote.objects.create(
            produto=self.produto,
            numero_lote='LT-001',
            quantidade_inicial=10,
            quantidade_atual=10,
            status='ATIVO'
        )
        self.lote_b = Lote.objects.create(
            produto=self.produto,
            numero_lote='LT-002',
            quantidade_inicial=5,
            quantidade_atual=5,
            status='ATIVO'
        )

    def test_emprestimo_selecionando_lote_especifico(self):
        """Testa o registro de empréstimo escolhendo um lote específico e validando o histórico"""
        self.client.force_login(self.user)
        response = self.client.post(reverse('registrar_emprestimo'), {
            'produto': self.produto.id,
            'lote': self.lote_b.id,
            'quantidade': 3,
            'solicitante': 'Carlos Eletricista',
            'observacao': 'Serviço externo setor Norte',
        }, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse('lista_emprestimos'))

        # Lote B deve ter 2 unidades restantes
        self.lote_b.refresh_from_db()
        self.assertEqual(self.lote_b.quantidade_atual, 2)
        # Lote A não deve ter sido afetado
        self.lote_a.refresh_from_db()
        self.assertEqual(self.lote_a.quantidade_atual, 10)

        # Registro do Empréstimo
        emp = Emprestimo.objects.filter(solicitante='Carlos Eletricista').first()
        self.assertIsNotNone(emp)
        self.assertEqual(emp.produto, self.produto)
        self.assertEqual(emp.lote, self.lote_b)
        self.assertEqual(emp.quantidade, Decimal('3.00'))
        self.assertEqual(emp.quantidade_devolvida, Decimal('0.00'))
        self.assertEqual(emp.quantidade_pendente, Decimal('3.00'))
        self.assertFalse(emp.devolvido)
        self.assertEqual(emp.status_emprestimo, 'ABERTO')

        # Trilha de auditoria / Histórico
        hist = emp.historicos.first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.tipo_acao, 'CRIACAO')
        self.assertEqual(hist.quantidade, Decimal('3.00'))
        self.assertEqual(hist.saldo_restante, Decimal('3.00'))
        self.assertEqual(hist.usuario, self.user)
        self.assertIn('LT-002', hist.observacao)

    def test_emprestimo_modo_automatico_fifo(self):
        """Testa empréstimo sem selecionar lote (modo automático FIFO)"""
        self.client.force_login(self.user)
        response = self.client.post(reverse('registrar_emprestimo'), {
            'produto': self.produto.id,
            'lote': '',  # Automático
            'quantidade': 4,
            'solicitante': 'Mariana Mecânica',
            'observacao': 'Manutenção preventiva',
        }, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 302)

        # Lote A deve ter sido decrementado primeiro (10 - 4 = 6)
        self.lote_a.refresh_from_db()
        self.assertEqual(self.lote_a.quantidade_atual, 6)

        emp = Emprestimo.objects.filter(solicitante='Mariana Mecânica').first()
        self.assertIsNotNone(emp)
        self.assertEqual(emp.lote, self.lote_a)
        self.assertEqual(emp.quantidade, Decimal('4.00'))

    def test_devolucao_total(self):
        """Testa devolução total do item emprestado, retornando o saldo ao lote de origem"""
        emp = Emprestimo.objects.create(
            produto=self.produto,
            lote=self.lote_a,
            quantidade=Decimal('5.00'),
            quantidade_devolvida=Decimal('0.00'),
            solicitante='Pedro Pedreiro',
            responsavel_saida=self.user
        )
        self.lote_a.quantidade_atual = 5
        self.lote_a.save()

        self.client.force_login(self.user)
        response = self.client.post(reverse('devolver_item', args=[emp.id]), {
            'observacao': 'Devolvido limpo e revisado',
        }, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 302)

        # Estoque restaurado no lote
        self.lote_a.refresh_from_db()
        self.assertEqual(self.lote_a.quantidade_atual, 10)

        # Empréstimo finalizado
        emp.refresh_from_db()
        self.assertTrue(emp.devolvido)
        self.assertEqual(emp.quantidade_devolvida, Decimal('5.00'))
        self.assertEqual(emp.quantidade_pendente, Decimal('0.00'))
        self.assertEqual(emp.status_emprestimo, 'FINALIZADO')
        self.assertEqual(emp.responsavel_devolucao, self.user)
        self.assertIsNotNone(emp.data_devolucao)

        # Histórico de devolução total
        hist = emp.historicos.filter(tipo_acao='DEVOLUCAO_TOTAL').first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.quantidade, Decimal('5.00'))
        self.assertEqual(hist.saldo_restante, Decimal('0.00'))
        self.assertIn('Devolvido limpo e revisado', hist.observacao)

    def test_devolucao_parcial(self):
        """Testa o novo fluxo de devolução parcial, fracionando devoluções e auditando cada etapa"""
        emp = Emprestimo.objects.create(
            produto=self.produto,
            lote=self.lote_a,
            quantidade=Decimal('10.00'),
            quantidade_devolvida=Decimal('0.00'),
            solicitante='Equipe Obra 1',
            responsavel_saida=self.user
        )
        self.lote_a.quantidade_atual = 0
        self.lote_a.status = 'ESGOTADO'
        self.lote_a.save()

        self.client.force_login(self.user)

        # 1ª Devolução Parcial: devolve 4 unidades
        resp1 = self.client.post(reverse('devolver_emprestimo_parcial', args=[emp.id]), {
            'quantidade': '4',
            'observacao': '4 unidades devolvidas no final do turno',
        }, HTTP_HOST='localhost')
        self.assertEqual(resp1.status_code, 302)

        self.lote_a.refresh_from_db()
        self.assertEqual(self.lote_a.quantidade_atual, 4)
        self.assertEqual(self.lote_a.status, 'ATIVO')

        emp.refresh_from_db()
        self.assertFalse(emp.devolvido)
        self.assertEqual(emp.quantidade_devolvida, Decimal('4.00'))
        self.assertEqual(emp.quantidade_pendente, Decimal('6.00'))
        self.assertEqual(emp.status_emprestimo, 'PARCIAL')
        self.assertEqual(emp.percentual_devolvido, 40.0)

        hist1 = emp.historicos.filter(tipo_acao='DEVOLUCAO_PARCIAL').first()
        self.assertIsNotNone(hist1)
        self.assertEqual(hist1.quantidade, Decimal('4.00'))
        self.assertEqual(hist1.saldo_restante, Decimal('6.00'))

        # Tentativa inválida: tentar devolver 7 quando só restam 6
        resp_invalido = self.client.post(reverse('devolver_emprestimo_parcial', args=[emp.id]), {
            'quantidade': '7',
        }, HTTP_HOST='localhost')
        self.assertEqual(resp_invalido.status_code, 302)
        emp.refresh_from_db()
        self.assertEqual(emp.quantidade_devolvida, Decimal('4.00'))  # Não deve mudar

        # 2ª Devolução Parcial: devolve as 6 unidades restantes
        resp2 = self.client.post(reverse('devolver_emprestimo_parcial', args=[emp.id]), {
            'quantidade': '6',
            'observacao': 'Últimas 6 unidades devolvidas',
        }, HTTP_HOST='localhost')
        self.assertEqual(resp2.status_code, 302)

        self.lote_a.refresh_from_db()
        self.assertEqual(self.lote_a.quantidade_atual, 10)

        emp.refresh_from_db()
        self.assertTrue(emp.devolvido)
        self.assertEqual(emp.quantidade_devolvida, Decimal('10.00'))
        self.assertEqual(emp.quantidade_pendente, Decimal('0.00'))
        self.assertEqual(emp.status_emprestimo, 'FINALIZADO')
        self.assertEqual(emp.percentual_devolvido, 100.0)

        hist2 = emp.historicos.filter(tipo_acao='DEVOLUCAO_TOTAL').first()
        self.assertIsNotNone(hist2)
        self.assertEqual(hist2.quantidade, Decimal('6.00'))
        self.assertEqual(hist2.saldo_restante, Decimal('0.00'))

    def test_api_historico_emprestimo(self):
        """Testa o endpoint JSON de consulta à trilha de auditoria do empréstimo"""
        emp = Emprestimo.objects.create(
            produto=self.produto,
            lote=self.lote_a,
            quantidade=Decimal('3.00'),
            quantidade_devolvida=Decimal('1.00'),
            solicitante='Beto Soldador',
            responsavel_saida=self.user
        )
        HistoricoEmprestimo.objects.create(
            emprestimo=emp,
            usuario=self.user,
            tipo_acao='CRIACAO',
            quantidade=Decimal('3.00'),
            saldo_restante=Decimal('3.00'),
            observacao='Início do serviço'
        )
        HistoricoEmprestimo.objects.create(
            emprestimo=emp,
            usuario=self.user,
            tipo_acao='DEVOLUCAO_PARCIAL',
            quantidade=Decimal('1.00'),
            saldo_restante=Decimal('2.00'),
            observacao='Devolvido 1 item'
        )

        self.client.force_login(self.user)
        response = self.client.get(reverse('api_historico_emprestimo', args=[emp.id]), HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 200)

        data = response.json()
        self.assertTrue(data['sucesso'])
        self.assertEqual(data['produto'], 'Furadeira Bosch 750W')
        self.assertEqual(data['solicitante'], 'Beto Soldador')
        self.assertEqual(data['quantidade_total'], '3')
        self.assertEqual(data['quantidade_devolvida'], '1')
        self.assertEqual(data['quantidade_pendente'], '2')
        self.assertEqual(data['status'], 'PARCIAL')
        self.assertEqual(len(data['historicos']), 2)

    def test_lista_emprestimos_busca_e_filtros(self):
        """Testa a listagem de empréstimos com busca por solicitante e filtros de status"""
        e1 = Emprestimo.objects.create(
            produto=self.produto, lote=self.lote_a, quantidade=Decimal('2.00'),
            solicitante='Ana Silva', responsavel_saida=self.user, devolvido=False
        )
        e2 = Emprestimo.objects.create(
            produto=self.produto, lote=self.lote_b, quantidade=Decimal('3.00'),
            quantidade_devolvida=Decimal('3.00'), solicitante='Bruno Costa',
            responsavel_saida=self.user, devolvido=True
        )

        self.client.force_login(self.user)

        # Busca por nome
        resp_busca = self.client.get(reverse('lista_emprestimos') + '?busca=Ana', HTTP_HOST='localhost')
        self.assertContains(resp_busca, 'Ana Silva')
        self.assertNotContains(resp_busca, 'Bruno Costa')

        # Filtro por status finalizado
        resp_fin = self.client.get(reverse('lista_emprestimos') + '?status=finalizado', HTTP_HOST='localhost')
        self.assertContains(resp_fin, 'Bruno Costa')
        self.assertNotContains(resp_fin, 'Ana Silva')

    def test_lista_emprestimos_registros_legados_com_valores_nulos(self):
        """Verifica se registros legados com responsavel_saida=None, responsavel_devolucao=None
        e quantidade_devolvida=None abrem a lista sem gerar erro 500"""
        emp_legado = Emprestimo.objects.create(
            produto=self.produto,
            solicitante='Funcionário Legado',
            quantidade=Decimal('3.00'),
            quantidade_devolvida=Decimal('0.00'),
            responsavel_saida=None,
            responsavel_devolucao=None,
            devolvido=False
        )
        self.client.force_login(self.user)
        resp = self.client.get(reverse('lista_emprestimos'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Funcionário Legado')
        self.assertContains(resp, 'Sistema')

        # Testar também a API de auditoria para o registro legado
        resp_api = self.client.get(reverse('api_historico_emprestimo', kwargs={'pk': emp_legado.id}), HTTP_HOST='localhost')
        self.assertEqual(resp_api.status_code, 200)
        dados = resp_api.json()
        self.assertTrue(dados['sucesso'])
        self.assertEqual(dados['responsavel_saida'], 'Sistema')


class ModulacaoRecursosTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(
            nome='Empresa Modular',
            cnpj='11.222.333/0001-44',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=30)
        )
        self.dono = User.objects.create_user(
            username='dono_modular',
            email='dono@modular.com',
            password='Password123!'
        )
        UserProfile.objects.create(
            user=self.dono,
            empresa=self.empresa,
            e_dono=True
        )

        self.funcionario = User.objects.create_user(
            username='func_modular',
            email='func@modular.com',
            password='Password123!'
        )
        UserProfile.objects.create(
            user=self.funcionario,
            empresa=self.empresa,
            e_dono=False
        )

        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Parafusadeira Teste',
            disponivel_venda=True,
            preco_venda=Decimal('150.00')
        )

    def test_configuracao_empresa_gerada_com_padrao_ativo(self):
        """Verifica se a configuração de módulos é gerada automaticamente com tudo ativo"""
        config = self.empresa.configuracao
        self.assertIsNotNone(config)
        self.assertTrue(config.modulo_emprestimos)
        self.assertTrue(config.modulo_vendas_pdv)
        self.assertTrue(config.modulo_clientes_crediario)
        self.assertTrue(config.modulo_simulador_precos)
        self.assertTrue(config.modulo_controle_lotes)

    def test_acesso_bloqueado_quando_modulo_desativado(self):
        """Quando o módulo é desligado, usuário comum é redirecionado ao tentar acessar URL"""
        config = self.empresa.configuracao
        config.modulo_emprestimos = False
        config.save()

        self.client.force_login(self.funcionario)

        # Rota de empréstimos deve bloquear e redirecionar para dashboard
        resp = self.client.get(reverse('lista_emprestimos'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)
        self.assertRedirects(resp, reverse('dashboard'))

        # Rota de novo empréstimo também deve bloquear
        resp_novo = self.client.get(reverse('registrar_emprestimo'), HTTP_HOST='localhost')
        self.assertEqual(resp_novo.status_code, 302)
        self.assertRedirects(resp_novo, reverse('dashboard'))

    def test_acesso_liberado_quando_modulo_ativo(self):
        """Quando o módulo está ativo, acesso ocorre normalmente com status 200"""
        config = self.empresa.configuracao
        config.modulo_emprestimos = True
        config.save()

        self.client.force_login(self.funcionario)
        resp = self.client.get(reverse('lista_emprestimos'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)

    def test_superuser_ignora_bloqueio_de_modulo(self):
        """Superusuários conseguem acessar rotas de módulos desativados para suporte"""
        config = self.empresa.configuracao
        config.modulo_vendas_pdv = False
        config.save()

        super_user = User.objects.create_superuser(
            username='admin_supremo',
            password='AdminPassword123!'
        )
        UserProfile.objects.create(user=super_user, empresa=self.empresa, e_dono=True)

        self.client.force_login(super_user)
        resp = self.client.get(reverse('lista_vendas'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)

    def test_gestao_modulos_apenas_dono_ou_super(self):
        """Funcionário não pode acessar a tela de configuração de módulos, mas dono pode"""
        # Funcionário tenta acessar
        self.client.force_login(self.funcionario)
        resp_func = self.client.get(reverse('configurar_modulos'), HTTP_HOST='localhost')
        self.assertEqual(resp_func.status_code, 302)
        self.assertRedirects(resp_func, reverse('dashboard'))

        # Dono acessa normalmente
        self.client.force_login(self.dono)
        resp_dono = self.client.get(reverse('configurar_modulos'), HTTP_HOST='localhost')
        self.assertEqual(resp_dono.status_code, 200)
        self.assertContains(resp_dono, 'Módulos do Sistema')

    def test_dono_consegue_alterar_modulos(self):
        """Dono consegue postar novos estados para os switches dos módulos"""
        self.client.force_login(self.dono)

        post_data = {
            'modulo_vendas_pdv': 'on',
            # 'modulo_emprestimos' omitido (desativado no switch)
            'modulo_clientes_crediario': 'on',
            'modulo_simulador_precos': 'on',
            'modulo_controle_lotes': 'on',
        }

        resp = self.client.post(reverse('configurar_modulos'), data=post_data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)
        self.assertRedirects(resp, reverse('configurar_modulos'))

        # Recarrega do banco
        config = ConfiguracaoEmpresa.objects.get(empresa=self.empresa)
        self.assertTrue(config.modulo_vendas_pdv)
        self.assertFalse(config.modulo_emprestimos)
        self.assertTrue(config.modulo_clientes_crediario)

    def test_desativar_pdv_bloqueia_tabela_precos_e_apis(self):
        """Ao desativar o módulo de PDV/Vendas, a tabela de preços e suas APIs são bloqueadas"""
        config = self.empresa.configuracao
        config.modulo_vendas_pdv = False
        config.save()

        self.client.force_login(self.funcionario)

        # Tela da Tabela de Preços bloqueada
        resp = self.client.get(reverse('tabela_precos'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)
        self.assertRedirects(resp, reverse('dashboard'))

        # API de atualização de preços bloqueada
        resp_api = self.client.post(
            reverse('atualizar_preco_produto_api', args=[self.produto.pk]),
            data={'preco_venda': '199.90'},
            HTTP_HOST='localhost'
        )
        self.assertEqual(resp_api.status_code, 302)

        # API de histórico de preços bloqueada
        resp_hist = self.client.get(
            reverse('api_historico_precos', args=[self.produto.pk]),
            HTTP_HOST='localhost'
        )
        self.assertEqual(resp_hist.status_code, 302)

    def test_desativar_pdv_remove_dashboard_precos_do_detalhamento_produto(self):
        """Ao desativar PDV, o detalhamento do produto oculta os cards de preços, margem e aba de auditoria"""
        config = self.empresa.configuracao
        config.modulo_vendas_pdv = False
        config.save()

        self.client.force_login(self.funcionario)
        resp = self.client.get(reverse('historico_produto', args=[self.produto.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)

        # Elementos de precificação não devem estar visíveis
        self.assertNotContains(resp, 'Auditoria de Preços de Venda')
        self.assertNotContains(resp, 'Preço de Venda Vigente')
        self.assertNotContains(resp, 'Margem & Markup')
        self.assertNotContains(resp, 'id="btnModoPreco"')

        # Agora reativa o módulo PDV e verifica que reaparecem
        config.modulo_vendas_pdv = True
        config.save()

        resp_ativo = self.client.get(reverse('historico_produto', args=[self.produto.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_ativo.status_code, 200)
        self.assertContains(resp_ativo, 'Auditoria de Preços de Venda')
        self.assertContains(resp_ativo, 'Preço de Venda Vigente')
        self.assertContains(resp_ativo, 'Margem & Markup')
        self.assertContains(resp_ativo, 'id="btnModoPreco"')


class VendasPDVTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(
            nome='Loja Comercial PDV',
            cnpj='44.555.666/0001-77',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=30)
        )
        self.usuario = User.objects.create_user(
            username='vendedor_pdv',
            email='vendedor@loja.com',
            password='Password123!'
        )
        self.perfil = UserProfile.objects.create(
            user=self.usuario,
            empresa=self.empresa,
            e_dono=True
        )
        self.cliente = Cliente.objects.create(
            empresa=self.empresa,
            nome='Maria Souza',
            cpf_cnpj='123.456.789-00',
            telefone='(11) 98888-7777',
            limite_credito=Decimal('1000.00')
        )
        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Furadeira Profissional',
            preco_venda=Decimal('150.00'),
            disponivel_venda=True,
            controla_lote=True
        )
        self.lote = Lote.objects.create(
            produto=self.produto,
            numero_lote='LT-2026-01',
            quantidade_inicial=50,
            quantidade_atual=50,
            preco_compra=Decimal('80.00'),
            status='ATIVO'
        )

    def test_venda_com_frete_adicional_e_observacoes(self):
        """Valida realização de venda somando frete/acréscimo ao total e registrando observações"""
        self.client.force_login(self.usuario)

        carrinho = [
            {
                'produto_id': self.produto.id,
                'quantidade': 2,
                'preco_unitario': 150.00,
                'lote_id': self.lote.id
            }
        ]

        post_data = {
            'itens_json': json.dumps(carrinho),
            'forma_pagamento': 'PIX',
            'cliente_id': self.cliente.id,
            'desconto': '20.00',
            'valor_adicional': '35.50',
            'descricao_adicional': 'Frete Expresso Motoboy',
            'observacoes': 'Entregar na portaria do bloco B após as 14h.'
        }

        resp = self.client.post(reverse('registrar_venda'), data=post_data, HTTP_HOST='localhost')
        venda = Venda.objects.filter(empresa=self.empresa).first()
        self.assertIsNotNone(venda)
        self.assertEqual(resp.status_code, 302)
        self.assertRedirects(resp, reverse('detalhe_venda', args=[venda.pk]))

        # Subtotal: 2 x 150 = 300.00 | Desconto: 20.00 | Frete: 35.50 | Total: 300 - 20 + 35.50 = 315.50
        self.assertEqual(venda.valor_subtotal, Decimal('300.00'))
        self.assertEqual(venda.desconto, Decimal('20.00'))
        self.assertEqual(venda.valor_adicional, Decimal('35.50'))
        self.assertEqual(venda.descricao_adicional, 'Frete Expresso Motoboy')
        self.assertEqual(venda.valor_total, Decimal('315.50'))
        self.assertEqual(venda.observacoes, 'Entregar na portaria do bloco B após as 14h.')

        # Valida renderização no Detalhe da Venda
        resp_detalhe = self.client.get(reverse('detalhe_venda', args=[venda.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_detalhe.status_code, 200)
        self.assertContains(resp_detalhe, 'Frete Expresso Motoboy')
        self.assertContains(resp_detalhe, '35,50')
        self.assertContains(resp_detalhe, '315,50')
        self.assertContains(resp_detalhe, 'Entregar na portaria do bloco B após as 14h.')

        # Valida renderização no Cupom Térmico
        resp_cupom = self.client.get(reverse('imprimir_cupom_venda', args=[venda.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_cupom.status_code, 200)
        self.assertContains(resp_cupom, 'FRETE EXPRESSO MOTOBOY')
        self.assertContains(resp_cupom, '35,50')
        self.assertContains(resp_cupom, '315,50')
        self.assertContains(resp_cupom, 'Entregar na portaria do bloco B após as 14h.')

    def test_venda_crediario_parcelas_inclui_frete(self):
        """Valida que o cálculo de parcelas do crediário divide o valor total final com frete incluso"""
        self.client.force_login(self.usuario)

        carrinho = [
            {
                'produto_id': self.produto.id,
                'quantidade': 1,
                'preco_unitario': 180.00,
                'lote_id': self.lote.id
            }
        ]

        post_data = {
            'itens_json': json.dumps(carrinho),
            'forma_pagamento': 'CREDIARIO',
            'cliente_id': self.cliente.id,
            'desconto': '0.00',
            'valor_adicional': '20.00',
            'descricao_adicional': 'Taxa de Entrega',
            'num_parcelas': 2,
            'intervalo_dias': 30,
            'observacoes': 'Cliente solicitou carnê impresso.'
        }

        resp = self.client.post(reverse('registrar_venda'), data=post_data, HTTP_HOST='localhost')
        venda = Venda.objects.filter(empresa=self.empresa).first()
        self.assertIsNotNone(venda)
        self.assertEqual(venda.valor_total, Decimal('200.00'))  # 180 + 20

        # Parcelas geradas: 200.00 / 2 = 2 parcelas de R$ 100,00
        parcelas = venda.parcelas.order_by('numero_parcela')
        self.assertEqual(parcelas.count(), 2)
        self.assertEqual(parcelas[0].valor_parcela, Decimal('100.00'))
        self.assertEqual(parcelas[1].valor_parcela, Decimal('100.00'))


class TesteDashboard180DiasECheques(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='lojista_cheque', password='password123')
        self.empresa = Empresa.objects.create(
            nome='Empresa Cheques Ltda',
            cnpj='11.222.333/0001-44',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=60)
        )
        self.profile = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        self.config, _ = ConfiguracaoEmpresa.objects.get_or_create(
            empresa=self.empresa,
            defaults={
                'modulo_vendas_pdv': True,
                'modulo_controle_lotes': True,
                'modulo_clientes_crediario': True
            }
        )
        self.config.modulo_vendas_pdv = True
        self.config.modulo_controle_lotes = True
        self.config.modulo_clientes_crediario = True
        self.config.save()
        self.cliente = Cliente.objects.create(
            empresa=self.empresa,
            nome='Maria Souza',
            cpf_cnpj='123.456.789-00',
            telefone='(11) 98888-7777',
            ativo=True
        )
        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Vitamina C 1000mg',
            preco_venda=Decimal('50.00')
        )
        self.lote = Lote.objects.create(
            produto=self.produto,
            numero_lote='LOT-180',
            quantidade_inicial=100,
            quantidade_atual=100,
            preco_compra=Decimal('20.00'),
            data_fabricacao=timezone.now().date() - timedelta(days=30),
            data_validade=timezone.now().date() + timedelta(days=120),  # Vence em 120 dias
            status='ATIVO'
        )

    def test_dashboard_produtos_para_vencer_180_dias(self):
        """Valida que o dashboard inclui produtos vencendo em até 180 dias"""
        self.client.force_login(self.user)

        # Lote que vence em 150 dias (deve ser contabilizado no filtro de 180 dias)
        lote_150 = Lote.objects.create(
            produto=self.produto,
            numero_lote='LOT-150',
            quantidade_inicial=50,
            quantidade_atual=50,
            preco_compra=Decimal('20.00'),
            data_fabricacao=timezone.now().date(),
            data_validade=timezone.now().date() + timedelta(days=150),
            status='ATIVO'
        )

        # Lote que vence em 220 dias (NÃO deve ser contabilizado no filtro de 180 dias)
        lote_220 = Lote.objects.create(
            produto=self.produto,
            numero_lote='LOT-220',
            quantidade_inicial=50,
            quantidade_atual=50,
            preco_compra=Decimal('20.00'),
            data_fabricacao=timezone.now().date(),
            data_validade=timezone.now().date() + timedelta(days=220),
            status='ATIVO'
        )

        response = self.client.get(reverse('dashboard'), HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 200)

        # Deve contabilizar lote de 120 dias e 150 dias = 2 lotes
        self.assertEqual(response.context['qtd_lotes_vencendo'], 2)
        self.assertContains(response, 'Vencendo em 180 dias')

    def test_venda_cheque_individual_sucesso(self):
        """Valida fluxo de venda via cheque com 1 folha preenchida diretamente"""
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.produto.id,
                'lote_id': self.lote.id,
                'quantidade': 2,
                'preco_unitario': 50.00
            }
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'CHEQUE',
            'cliente_id': self.cliente.id,
            'desconto': '0.00',
            'cheque_numero': '000543',
            'cheque_banco': '001 - Banco do Brasil',
            'cheque_agencia': '1234-5',
            'cheque_conta': '56789-0',
            'cheque_titular': 'Maria Souza',
            'cheque_cpf_cnpj': '123.456.789-00',
            'cheque_telefone': '(11) 98888-7777',
            'cheque_tipo': 'PRE_DATADO',
            'cheque_data_compensacao': (timezone.now().date() + timedelta(days=30)).strftime('%Y-%m-%d'),
            'cheque_status': 'PENDENTE',
            'observacoes': 'Cheque para 30 dias'
        }

        response = self.client.post(reverse('registrar_venda'), data=post_data, HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 302)

        venda = Venda.objects.filter(empresa=self.empresa).first()
        self.assertIsNotNone(venda)
        self.assertEqual(venda.valor_total, Decimal('100.00'))
        self.assertEqual(venda.forma_pagamento, 'CHEQUE')
        self.assertEqual(venda.status_pagamento, 'PENDENTE')

        # Cheque criado e associado
        self.assertEqual(venda.cheques.count(), 1)
        cheque = venda.cheques.first()
        self.assertEqual(cheque.numero, '000543')
        self.assertEqual(cheque.banco, '001 - Banco do Brasil')
        self.assertEqual(cheque.titular, 'Maria Souza')
        self.assertEqual(cheque.valor, Decimal('100.00'))
        self.assertEqual(cheque.status, 'PENDENTE')

        # Detalhe da venda exibe dados do cheque
        resp_detalhe = self.client.get(reverse('detalhe_venda', args=[venda.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_detalhe.status_code, 200)
        self.assertContains(resp_detalhe, '000543')
        self.assertContains(resp_detalhe, '001 - Banco do Brasil')
        self.assertContains(resp_detalhe, 'A Compensar')

        # Cupom térmico exibe dados do cheque
        resp_cupom = self.client.get(reverse('imprimir_cupom_venda', args=[venda.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_cupom.status_code, 200)
        self.assertContains(resp_cupom, 'CHEQUE')
        self.assertContains(resp_cupom, '000543')

    def test_venda_multiplos_cheques_json(self):
        """Valida venda parcelada em múltiplas folhas de cheque via JSON"""
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.produto.id,
                'lote_id': self.lote.id,
                'quantidade': 4,
                'preco_unitario': 50.00
            }
        ]

        # Total 200.00 parcelado em 2 cheques de 100.00
        hoje = timezone.now().date()
        cheques_payload = [
            {
                'numero': 'CHQ-001',
                'banco': '341 - Itaú',
                'agencia': '0101',
                'conta': '12345',
                'titular': 'Maria Souza',
                'cpf_cnpj_titular': '123.456.789-00',
                'telefone_titular': '(11) 98888-7777',
                'valor': 100.00,
                'tipo': 'PRE_DATADO',
                'data_compensacao': (hoje + timedelta(days=30)).strftime('%Y-%m-%d'),
                'status': 'PENDENTE'
            },
            {
                'numero': 'CHQ-002',
                'banco': '341 - Itaú',
                'agencia': '0101',
                'conta': '12345',
                'titular': 'Maria Souza',
                'cpf_cnpj_titular': '123.456.789-00',
                'telefone_titular': '(11) 98888-7777',
                'valor': 100.00,
                'tipo': 'PRE_DATADO',
                'data_compensacao': (hoje + timedelta(days=60)).strftime('%Y-%m-%d'),
                'status': 'PENDENTE'
            }
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'CHEQUE',
            'cliente_id': self.cliente.id,
            'cheques_json': json.dumps(cheques_payload)
        }

        response = self.client.post(reverse('registrar_venda'), data=post_data, HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 302)

        venda = Venda.objects.filter(empresa=self.empresa).first()
        self.assertEqual(venda.cheques.count(), 2)
        ch1 = venda.cheques.filter(numero='CHQ-001').first()
        ch2 = venda.cheques.filter(numero='CHQ-002').first()
        self.assertEqual(ch1.valor, Decimal('100.00'))
        self.assertEqual(ch2.valor, Decimal('100.00'))

    def test_venda_multiplo_com_cheque(self):
        """Valida registro de venda com combinação de meios de pagamento incluindo cheque"""
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.produto.id,
                'lote_id': self.lote.id,
                'quantidade': 4,
                'preco_unitario': 50.00
            }
        ]  # Total 200.00

        hoje = timezone.now().date()
        multiplos_payload = [
            {'forma': 'DINHEIRO', 'valor': 50.00, 'observacoes': 'Entrada em dinheiro'},
            {'forma': 'CHEQUE', 'valor': 150.00, 'observacoes': 'Cheque para 30 dias'}
        ]

        cheques_payload = [
            {
                'numero': 'CHQ-MULT-001',
                'banco': '001 - Banco do Brasil',
                'agencia': '1234',
                'conta': '98765-4',
                'titular': 'Maria Souza',
                'cpf_cnpj_titular': '123.456.789-00',
                'telefone_titular': '(11) 98888-7777',
                'valor': 150.00,
                'tipo': 'PRE_DATADO',
                'data_compensacao': (hoje + timedelta(days=30)).strftime('%Y-%m-%d'),
                'status': 'PENDENTE',
                'observacoes': 'Cheque recebido em combinação'
            }
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'MULTIPLO',
            'cliente_id': self.cliente.id,
            'pagamentos_multiplos_json': json.dumps(multiplos_payload),
            'cheques_json': json.dumps(cheques_payload)
        }

        response = self.client.post(reverse('registrar_venda'), data=post_data, HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 302)

        venda = Venda.objects.filter(empresa=self.empresa, forma_pagamento='MULTIPLO').first()
        self.assertIsNotNone(venda)
        self.assertEqual(venda.valor_total, Decimal('200.00'))
        self.assertEqual(venda.pagamentos.count(), 2)
        self.assertEqual(venda.cheques.count(), 1)
        ch = venda.cheques.first()
        self.assertEqual(ch.numero, 'CHQ-MULT-001')
        self.assertEqual(ch.valor, Decimal('150.00'))
        self.assertEqual(ch.titular, 'Maria Souza')

    def test_alterar_status_cheque_e_sincronizacao_venda(self):
        """Valida que compensar todos os cheques de uma venda atualiza a venda para PAGO"""
        self.client.force_login(self.user)

        venda = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='VD-TEST-CHQ',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('100.00'),
            valor_total=Decimal('100.00'),
            forma_pagamento='CHEQUE',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )
        cheque = Cheque.objects.create(
            empresa=self.empresa,
            venda=venda,
            cliente=self.cliente,
            numero='999001',
            banco='033 - Santander',
            titular='Maria Souza',
            valor=Decimal('100.00'),
            tipo='PRE_DATADO',
            data_compensacao=timezone.now().date(),
            status='PENDENTE'
        )

        # Altera para COMPENSADO
        resp = self.client.post(
            reverse('alterar_status_cheque', args=[cheque.pk]),
            data={'novo_status': 'COMPENSADO'},
            HTTP_HOST='localhost'
        )
        self.assertEqual(resp.status_code, 302)

        cheque.refresh_from_db()
        self.assertEqual(cheque.status, 'COMPENSADO')
        self.assertIsNotNone(cheque.data_baixa)

        venda.refresh_from_db()
        self.assertEqual(venda.status_pagamento, 'PAGO')

        # Altera para DEVOLVIDO
        self.client.post(
            reverse('alterar_status_cheque', args=[cheque.pk]),
            data={'novo_status': 'DEVOLVIDO'},
            HTTP_HOST='localhost'
        )
        cheque.refresh_from_db()
        self.assertEqual(cheque.status, 'DEVOLVIDO')

        venda.refresh_from_db()
        self.assertEqual(venda.status_pagamento, 'PENDENTE')

    def test_cancelamento_venda_cheques(self):
        """Valida que o cancelamento de uma venda cancela os cheques vinculados"""
        self.client.force_login(self.user)

        venda = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='VD-CANCEL-CHQ',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('80.00'),
            valor_total=Decimal('80.00'),
            forma_pagamento='CHEQUE',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )
        cheque = Cheque.objects.create(
            empresa=self.empresa,
            venda=venda,
            cliente=self.cliente,
            numero='888001',
            banco='104 - Caixa',
            titular='Maria Souza',
            valor=Decimal('80.00'),
            tipo='PRE_DATADO',
            data_compensacao=timezone.now().date() + timedelta(days=15),
            status='PENDENTE'
        )

        resp = self.client.post(reverse('cancelar_venda', args=[venda.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        venda.refresh_from_db()
        cheque.refresh_from_db()
        self.assertEqual(venda.status, 'CANCELADA')
        self.assertEqual(cheque.status, 'CANCELADO')

    def test_painel_controle_cheques_view(self):
        """Valida renderização e filtros do painel de controle de cheques"""
        self.client.force_login(self.user)

        venda = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='VD-LIST-CHQ',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('150.00'),
            valor_total=Decimal('150.00'),
            forma_pagamento='CHEQUE',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )
        Cheque.objects.create(
            empresa=self.empresa,
            venda=venda,
            cliente=self.cliente,
            numero='777001',
            banco='237 - Bradesco',
            titular='Maria Souza',
            valor=Decimal('150.00'),
            tipo='PRE_DATADO',
            data_compensacao=timezone.now().date() + timedelta(days=20),
            status='PENDENTE'
        )

        resp = self.client.get(reverse('lista_cheques'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Controle de Cheques')
        self.assertContains(resp, '777001')
        self.assertContains(resp, '237 - Bradesco')
        self.assertEqual(resp.context['total_a_compensar'], Decimal('150.00'))


class VendaCombinarPagamentosTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='operador_pdv', password='password123')
        self.empresa = Empresa.objects.create(
            nome='Farmácia Central',
            cnpj='55.666.777/0001-88',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=60)
        )
        self.profile = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        self.config, _ = ConfiguracaoEmpresa.objects.get_or_create(
            empresa=self.empresa,
            defaults={
                'modulo_vendas_pdv': True,
                'modulo_controle_lotes': True,
                'modulo_clientes_crediario': True
            }
        )
        self.config.modulo_vendas_pdv = True
        self.config.modulo_controle_lotes = True
        self.config.modulo_clientes_crediario = True
        self.config.save()

        self.cliente = Cliente.objects.create(
            empresa=self.empresa,
            nome='Carlos Alberto',
            cpf_cnpj='222.333.444-55',
            limite_credito=Decimal('500.00'),
            ativo=True
        )
        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Kit Primeiros Socorros',
            preco_venda=Decimal('100.00')
        )
        self.lote = Lote.objects.create(
            produto=self.produto,
            numero_lote='LT-K100',
            quantidade_inicial=50,
            quantidade_atual=50,
            preco_compra=Decimal('40.00'),
            data_fabricacao=timezone.now().date() - timedelta(days=10),
            data_validade=timezone.now().date() + timedelta(days=365)
        )

    def test_venda_combinada_dinheiro_pix_sucesso(self):
        """Valida venda combinada (Dinheiro + PIX) totalizando 200.00 sem crediário (status PAGO)"""
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.produto.id,
                'lote_id': self.lote.id,
                'quantidade': 2,
                'preco_unitario': 100.00
            }
        ]

        pagamentos_payload = [
            {'forma': 'DINHEIRO', 'valor': 50.00, 'observacoes': 'Entrada'},
            {'forma': 'PIX', 'valor': 150.00, 'observacoes': 'Chave CNPJ'}
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'MULTIPLO',
            'desconto': '0.00',
            'pagamentos_multiplos_json': json.dumps(pagamentos_payload)
        }

        resp = self.client.post(reverse('registrar_venda'), post_data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        venda = Venda.objects.filter(empresa=self.empresa).latest('id')
        self.assertEqual(venda.valor_total, Decimal('200.00'))
        self.assertEqual(venda.forma_pagamento, 'MULTIPLO')
        self.assertEqual(venda.status_pagamento, 'PAGO')
        self.assertEqual(venda.total_pago, Decimal('200.00'))
        self.assertEqual(venda.saldo_restante, Decimal('0.00'))

        # Confere registros no PagamentoVenda
        pgs = list(venda.pagamentos.order_by('id'))
        self.assertEqual(len(pgs), 2)
        self.assertEqual(pgs[0].forma_pagamento, 'DINHEIRO')
        self.assertEqual(pgs[0].valor, Decimal('50.00'))
        self.assertEqual(pgs[1].forma_pagamento, 'PIX')
        self.assertEqual(pgs[1].valor, Decimal('150.00'))

    def test_venda_combinada_dinheiro_crediario_parcelado(self):
        """Valida venda combinada: R$ 50 entrada dinheiro + R$ 150 parcelado em 2x no crediário"""
        self.client.force_login(self.user)

        itens_payload = [
            {
                'produto_id': self.produto.id,
                'lote_id': self.lote.id,
                'quantidade': 2,
                'preco_unitario': 100.00
            }
        ]

        hoje = timezone.now().date()
        venc_1 = (hoje + timedelta(days=30)).strftime('%Y-%m-%d')
        pagamentos_payload = [
            {'forma': 'DINHEIRO', 'valor': 50.00, 'observacoes': 'Entrada em espécie'},
            {
                'forma': 'CREDIARIO',
                'valor': 150.00,
                'num_parcelas': 2,
                'primeiro_vencimento': venc_1,
                'intervalo_dias': 30,
                'observacoes': 'Restante em 2 parcelas'
            }
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'MULTIPLO',
            'cliente_id': self.cliente.id,
            'desconto': '0.00',
            'pagamentos_multiplos_json': json.dumps(pagamentos_payload)
        }

        resp = self.client.post(reverse('registrar_venda'), post_data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        venda = Venda.objects.filter(empresa=self.empresa).latest('id')
        self.assertEqual(venda.valor_total, Decimal('200.00'))
        self.assertEqual(venda.forma_pagamento, 'MULTIPLO')
        self.assertEqual(venda.status_pagamento, 'PARCIAL')
        self.assertEqual(venda.total_pago, Decimal('50.00'))
        self.assertEqual(venda.saldo_restante, Decimal('150.00'))

        # Confere parcelas do crediário geradas para a venda
        parcelas = list(venda.parcelas.order_by('numero_parcela'))
        self.assertEqual(len(parcelas), 2)
        self.assertEqual(parcelas[0].valor_parcela, Decimal('75.00'))
        self.assertEqual(parcelas[1].valor_parcela, Decimal('75.00'))
        self.assertEqual(parcelas[0].status, 'PENDENTE')

        # Saldo devedor do cliente deve ser R$ 150.00
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.saldo_devedor, Decimal('150.00'))

    def test_venda_combinada_erro_soma_invalida(self):
        """Valida que soma diferente do total da venda gera erro e não cria a venda"""
        self.client.force_login(self.user)

        itens_payload = [
            {'produto_id': self.produto.id, 'lote_id': self.lote.id, 'quantidade': 1, 'preco_unitario': 100.00}
        ]
        pagamentos_payload = [
            {'forma': 'DINHEIRO', 'valor': 40.00},
            {'forma': 'PIX', 'valor': 40.00}  # Total 80 vs 100 esperado
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'MULTIPLO',
            'desconto': '0.00',
            'pagamentos_multiplos_json': json.dumps(pagamentos_payload)
        }

        resp = self.client.post(reverse('registrar_venda'), post_data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'não confere com o total da venda')
        self.assertFalse(Venda.objects.filter(empresa=self.empresa).exists())

    def test_venda_combinada_crediario_sem_cliente_bloqueado(self):
        """Valida que não é permitido usar crediário em pagamento combinado sem cliente selecionado"""
        self.client.force_login(self.user)

        itens_payload = [
            {'produto_id': self.produto.id, 'lote_id': self.lote.id, 'quantidade': 1, 'preco_unitario': 100.00}
        ]
        pagamentos_payload = [
            {'forma': 'DINHEIRO', 'valor': 20.00},
            {'forma': 'CREDIARIO', 'valor': 80.00, 'num_parcelas': 1}
        ]

        post_data = {
            'itens_json': json.dumps(itens_payload),
            'forma_pagamento': 'MULTIPLO',
            'desconto': '0.00',
            # Sem cliente_id
            'pagamentos_multiplos_json': json.dumps(pagamentos_payload)
        }

        resp = self.client.post(reverse('registrar_venda'), post_data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'obrigatório selecionar um cliente')
        self.assertFalse(Venda.objects.filter(empresa=self.empresa).exists())


class VendaAdiantamentoPagamentoTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='operador_caixa', password='password123')
        self.empresa = Empresa.objects.create(
            nome='Drogaria Aliança',
            cnpj='88.999.000/0001-11',
            status_assinatura='ATIVA',
            assinatura_fim=timezone.now() + timedelta(days=60)
        )
        self.profile = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        self.config, _ = ConfiguracaoEmpresa.objects.get_or_create(
            empresa=self.empresa,
            defaults={
                'modulo_vendas_pdv': True,
                'modulo_controle_lotes': True,
                'modulo_clientes_crediario': True
            }
        )
        self.config.modulo_vendas_pdv = True
        self.config.modulo_controle_lotes = True
        self.config.modulo_clientes_crediario = True
        self.config.save()

        self.cliente = Cliente.objects.create(
            empresa=self.empresa,
            nome='Fernanda Lima',
            cpf_cnpj='333.444.555-66',
            limite_credito=Decimal('1000.00'),
            ativo=True
        )

        # Cria uma venda a prazo de R$ 300 com 3 parcelas de R$ 100
        self.venda = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='VD-ADIANT-01',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('300.00'),
            valor_total=Decimal('300.00'),
            forma_pagamento='CREDIARIO',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )

        hoje = timezone.now().date()
        self.p1 = ContaReceber.objects.create(
            empresa=self.empresa,
            venda=self.venda,
            cliente=self.cliente,
            numero_parcela=1,
            total_parcelas=3,
            valor_parcela=Decimal('100.00'),
            valor_pago=Decimal('0.00'),
            data_vencimento=hoje + timedelta(days=30),
            status='PENDENTE'
        )
        self.p2 = ContaReceber.objects.create(
            empresa=self.empresa,
            venda=self.venda,
            cliente=self.cliente,
            numero_parcela=2,
            total_parcelas=3,
            valor_parcela=Decimal('100.00'),
            valor_pago=Decimal('0.00'),
            data_vencimento=hoje + timedelta(days=60),
            status='PENDENTE'
        )
        self.p3 = ContaReceber.objects.create(
            empresa=self.empresa,
            venda=self.venda,
            cliente=self.cliente,
            numero_parcela=3,
            total_parcelas=3,
            valor_parcela=Decimal('100.00'),
            valor_pago=Decimal('0.00'),
            data_vencimento=hoje + timedelta(days=90),
            status='PENDENTE'
        )

    def test_registrar_adiantamento_parcial_simples(self):
        """Registra adiantamento de R$ 50 em dinheiro amortizando metade da 1ª parcela"""
        self.client.force_login(self.user)

        data = {
            'modo_adiantamento': 'SIMPLES',
            'valor': '50,00',
            'forma_pagamento': 'DINHEIRO',
            'observacoes': 'Adiantamento balcão'
        }

        resp = self.client.post(reverse('registrar_adiantamento_venda', args=[self.venda.pk]), data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        self.p1.refresh_from_db()
        self.assertEqual(self.p1.valor_pago, Decimal('50.00'))
        self.assertEqual(self.p1.status, 'PENDENTE')

        self.venda.refresh_from_db()
        self.assertEqual(self.venda.total_pago, Decimal('50.00'))
        self.assertEqual(self.venda.saldo_restante, Decimal('250.00'))
        self.assertEqual(self.venda.status_pagamento, 'PARCIAL')

        # Verifica criação do PagamentoVenda
        pg = PagamentoVenda.objects.filter(venda=self.venda, tipo='ADIANTAMENTO').latest('id')
        self.assertEqual(pg.valor, Decimal('50.00'))
        self.assertEqual(pg.forma_pagamento, 'DINHEIRO')

        # Verifica comprovante de adiantamento
        resp_cupom = self.client.get(reverse('imprimir_cupom_adiantamento', args=[pg.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_cupom.status_code, 200)
        self.assertContains(resp_cupom, 'COMPROVANTE DE ADIANTAMENTO')
        self.assertContains(resp_cupom, '50,00')

    def test_registrar_adiantamento_amortiza_multiplas_parcelas_e_quita(self):
        """Registra adiantamento que cobre a parcela 1 e amortiza a parcela 2"""
        self.client.force_login(self.user)

        # Adiantamento de R$ 150 (quita p1 de 100 e amortiza 50 de p2)
        data = {
            'modo_adiantamento': 'SIMPLES',
            'valor': '150.00',
            'forma_pagamento': 'PIX',
            'observacoes': 'Adiantamento via PIX'
        }

        resp = self.client.post(reverse('registrar_adiantamento_venda', args=[self.venda.pk]), data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        self.p1.refresh_from_db()
        self.p2.refresh_from_db()
        self.p3.refresh_from_db()

        self.assertEqual(self.p1.valor_pago, Decimal('100.00'))
        self.assertEqual(self.p1.status, 'PAGO')
        self.assertEqual(self.p2.valor_pago, Decimal('50.00'))
        self.assertEqual(self.p2.status, 'PENDENTE')
        self.assertEqual(self.p3.valor_pago, Decimal('0.00'))

        self.venda.refresh_from_db()
        self.assertEqual(self.venda.total_pago, Decimal('150.00'))
        self.assertEqual(self.venda.saldo_restante, Decimal('150.00'))
        self.assertEqual(self.venda.status_pagamento, 'PARCIAL')

        # Quita o restante de R$ 150
        data2 = {
            'modo_adiantamento': 'SIMPLES',
            'valor': '150.00',
            'forma_pagamento': 'DEBITO',
            'observacoes': 'Quitação final'
        }
        self.client.post(reverse('registrar_adiantamento_venda', args=[self.venda.pk]), data2, HTTP_HOST='localhost')

        self.p2.refresh_from_db()
        self.p3.refresh_from_db()
        self.assertEqual(self.p2.status, 'PAGO')
        self.assertEqual(self.p3.status, 'PAGO')

        self.venda.refresh_from_db()
        self.assertEqual(self.venda.status_pagamento, 'PAGO')
        self.assertEqual(self.venda.saldo_restante, Decimal('0.00'))
        self.assertEqual(self.venda.pode_receber_adiantamento, False)

    def test_bloqueio_adiantamento_acima_do_saldo(self):
        """Impede registro de adiantamento com valor superior ao saldo restante da venda"""
        self.client.force_login(self.user)

        data = {
            'modo_adiantamento': 'SIMPLES',
            'valor': '350.00',  # Saldo restante é 300.00
            'forma_pagamento': 'DINHEIRO'
        }

        resp = self.client.post(reverse('registrar_adiantamento_venda', args=[self.venda.pk]), data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        self.assertEqual(PagamentoVenda.objects.filter(venda=self.venda, tipo='ADIANTAMENTO').count(), 0)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.total_pago, Decimal('0.00'))

    def test_bloqueio_cancelamento_venda_com_adiantamento(self):
        """Impede cancelamento de venda que já possui adiantamento registrado"""
        self.client.force_login(self.user)

        # Registra adiantamento
        PagamentoVenda.objects.create(
            empresa=self.empresa,
            venda=self.venda,
            tipo='ADIANTAMENTO',
            forma_pagamento='PIX',
            valor=Decimal('50.00'),
            usuario=self.user
        )

        resp = self.client.post(reverse('cancelar_venda', args=[self.venda.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        self.venda.refresh_from_db()
        self.assertEqual(self.venda.status, 'CONCLUIDA')  # Não foi cancelada!

    def test_registrar_adiantamento_multiplo(self):
        """Valida registro de adiantamento com múltiplos meios combinados (ex: R$ 50 Dinheiro + R$ 50 PIX)"""
        self.client.force_login(self.user)

        pgs_adiantamento = [
            {'forma': 'DINHEIRO', 'valor': 50.00, 'observacoes': 'Parte em espécie'},
            {'forma': 'PIX', 'valor': 50.00, 'observacoes': 'Parte em PIX'}
        ]

        data = {
            'modo_adiantamento': 'MULTIPLO',
            'pagamentos_multiplos_json': json.dumps(pgs_adiantamento)
        }

        resp = self.client.post(reverse('registrar_adiantamento_venda', args=[self.venda.pk]), data, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 302)

        self.p1.refresh_from_db()
        self.assertEqual(self.p1.valor_pago, Decimal('100.00'))
        self.assertEqual(self.p1.status, 'PAGO')

        self.venda.refresh_from_db()
        self.assertEqual(self.venda.total_pago, Decimal('100.00'))
        self.assertEqual(self.venda.saldo_restante, Decimal('200.00'))
        self.assertEqual(self.venda.status_pagamento, 'PARCIAL')

        pgs_criados = list(PagamentoVenda.objects.filter(venda=self.venda, tipo='ADIANTAMENTO').order_by('id'))
        self.assertEqual(len(pgs_criados), 2)
        self.assertEqual(pgs_criados[0].forma_pagamento, 'DINHEIRO')
        self.assertEqual(pgs_criados[0].valor, Decimal('50.00'))
        self.assertEqual(pgs_criados[1].forma_pagamento, 'PIX')
        self.assertEqual(pgs_criados[1].valor, Decimal('50.00'))


class RelatoriosViewsTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(nome='Empresa Relatórios', cnpj='11.222.333/0001-44')
        ConfiguracaoEmpresa.objects.get_or_create(empresa=self.empresa, defaults={'modulo_vendas_pdv': True})
        self.user = User.objects.create_user(username='operador_relatorios', password='RelatorioPass123!')
        self.profile = UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)
        self.client.force_login(self.user)

        self.cliente = Cliente.objects.create(empresa=self.empresa, nome='Cliente Relatório Especial', cpf_cnpj='123.456.789-00')
        self.categoria = Categoria.objects.create(empresa=self.empresa, nome='Eletrônicos')
        self.produto = Produto.objects.create(
            empresa=self.empresa,
            nome='Teclado Mecânico Pro',
            sku='TEC-001',
            categoria=self.categoria,
            preco_venda=Decimal('150.00')
        )
        hoje = timezone.localdate()
        self.lote = Lote.objects.create(
            produto=self.produto,
            numero_lote='LOTE-REL-01',
            quantidade_inicial=50,
            quantidade_atual=40,
            preco_compra=Decimal('80.00'),
            data_validade=hoje + timedelta(days=20)
        )

        # Venda 1: Quitada à vista (R$ 300.00)
        self.venda1 = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='V-REL-001',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('300.00'),
            desconto=Decimal('0.00'),
            valor_adicional=Decimal('0.00'),
            valor_total=Decimal('300.00'),
            forma_pagamento='PIX',
            status='CONCLUIDA',
            status_pagamento='PAGO'
        )
        ItemVenda.objects.create(
            venda=self.venda1,
            produto=self.produto,
            lote=self.lote,
            quantidade=2,
            preco_unitario=Decimal('150.00'),
            subtotal=Decimal('300.00')
        )
        PagamentoVenda.objects.create(
            empresa=self.empresa,
            venda=self.venda1,
            forma_pagamento='PIX',
            valor=Decimal('300.00'),
            usuario=self.user
        )

    def test_central_relatorios_gerais(self):
        resp = self.client.get(reverse('relatorios_gerais'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/relatorios_index.html')
        self.assertIn('total_faturado_mes', resp.context)
        self.assertIn('qtd_vendas_mes', resp.context)
        self.assertIn('valor_estoque', resp.context)
        self.assertEqual(resp.context['total_faturado_mes'], Decimal('300.00'))
        self.assertEqual(resp.context['qtd_vendas_mes'], 1)

    def test_relatorio_vendas_view(self):
        resp = self.client.get(reverse('relatorio_vendas'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/relatorio_vendas.html')
        self.assertEqual(resp.context['total_registros'], 1)
        self.assertEqual(resp.context['faturamento_liquido'], Decimal('300.00'))
        self.assertEqual(resp.context['itens_vendidos_total'], 2)
        self.assertEqual(len(resp.context['top_produtos']), 1)

    def test_relatorio_vendas_com_filtros(self):
        # Filtro com cliente correto
        resp = self.client.get(reverse('relatorio_vendas'), {'cliente': self.cliente.id, 'forma_pagamento': 'PIX'}, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['total_registros'], 1)

        # Filtro com busca sem resultado
        resp_vazio = self.client.get(reverse('relatorio_vendas'), {'q': 'Inexistente999'}, HTTP_HOST='localhost')
        self.assertEqual(resp_vazio.status_code, 200)
        self.assertEqual(resp_vazio.context['total_registros'], 0)

    def test_exportar_relatorio_vendas_csv(self):
        resp = self.client.get(reverse('exportar_relatorio_vendas_csv'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('Content-Type'), 'text/csv; charset=utf-8-sig')
        content = resp.content.decode('utf-8-sig')
        self.assertIn('Código da Venda;Data/Hora;Cliente', content)
        self.assertIn(self.venda1.codigo_venda, content)
        self.assertIn('Cliente Relatório Especial', content)

    def test_relatorio_estoque_saldo(self):
        resp = self.client.get(reverse('relatorio_estoque_saldo'), {'q': 'Teclado'}, HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/relatorio_saldo.html')
        self.assertEqual(resp.context['total_itens'], 40)
        self.assertEqual(resp.context['total_lotes'], 1)
        self.assertEqual(resp.context['valor_total_estoque'], Decimal('3200.00'))

    def test_relatorio_movimentacoes(self):
        resp = self.client.get(reverse('relatorio_movimentacoes'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/relatorio_movimentacoes.html')
        self.assertIn('movimentacoes', resp.context)

    def test_relatorio_vendas_cliente_pdf(self):
        resp = self.client.get(reverse('relatorio_vendas_cliente_pdf', args=[self.cliente.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/relatorio_vendas_cliente_pdf.html')
        self.assertEqual(resp.context['cliente'], self.cliente)
        self.assertEqual(resp.context['total_vendas'], 1)
        self.assertEqual(resp.context['faturamento_liquido'], Decimal('300.00'))
        self.assertContains(resp, self.cliente.nome)
        self.assertContains(resp, self.venda1.codigo_venda)

    def test_relatorio_vendas_cliente_pdf_apenas_pendentes(self):
        # Cria uma venda com dívida pendente no crediário
        venda_pendente = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='V-REL-PEND-02',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('200.00'),
            desconto=Decimal('0.00'),
            valor_adicional=Decimal('0.00'),
            valor_total=Decimal('200.00'),
            forma_pagamento='CREDIARIO',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )
        ContaReceber.objects.create(
            empresa=self.empresa,
            cliente=self.cliente,
            venda=venda_pendente,
            numero_parcela=1,
            total_parcelas=1,
            valor_parcela=Decimal('200.00'),
            valor_pago=Decimal('0.00'),
            data_vencimento=timezone.localdate() + timedelta(days=15),
            status='PENDENTE'
        )

        # Sem filtro: traz ambas (venda1 quitada e venda_pendente)
        resp_todas = self.client.get(reverse('relatorio_vendas_cliente_pdf', args=[self.cliente.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp_todas.status_code, 200)
        self.assertEqual(resp_todas.context['total_vendas'], 2)

        # Com filtro apenas_pendentes=1: traz apenas venda_pendente
        resp_pend = self.client.get(reverse('relatorio_vendas_cliente_pdf', args=[self.cliente.pk]), {'apenas_pendentes': '1'}, HTTP_HOST='localhost')
        self.assertEqual(resp_pend.status_code, 200)
        self.assertTrue(resp_pend.context['apenas_pendentes'])
        self.assertEqual(resp_pend.context['total_vendas'], 1)
        self.assertEqual(resp_pend.context['total_em_aberto'], Decimal('200.00'))
        self.assertContains(resp_pend, 'V-REL-PEND-02')
        self.assertNotContains(resp_pend, 'V-REL-001')

    def test_botao_relatorio_pdf_na_ficha_cliente(self):
        resp = self.client.get(reverse('detalhe_cliente', args=[self.cliente.pk]), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse('relatorio_vendas_cliente_pdf', args=[self.cliente.pk]))
        self.assertContains(resp, 'apenas_pendentes=1')

    def test_relatorio_clientes_debitos_view(self):
        # Cria uma venda com dívida em aberto no crediário
        venda_pendente = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='V-DEB-01',
            cliente=self.cliente,
            usuario=self.user,
            valor_subtotal=Decimal('350.00'),
            desconto=Decimal('0.00'),
            valor_adicional=Decimal('0.00'),
            valor_total=Decimal('350.00'),
            forma_pagamento='CREDIARIO',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )
        ContaReceber.objects.create(
            empresa=self.empresa,
            cliente=self.cliente,
            venda=venda_pendente,
            numero_parcela=1,
            total_parcelas=1,
            valor_parcela=Decimal('350.00'),
            valor_pago=Decimal('0.00'),
            data_vencimento=timezone.localdate() + timedelta(days=10),
            status='PENDENTE'
        )
        ItemVenda.objects.create(
            venda=venda_pendente,
            produto=self.produto,
            quantidade=1,
            preco_unitario=Decimal('350.00'),
            subtotal=Decimal('350.00')
        )

        resp = self.client.get(reverse('relatorio_clientes_debitos'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, 'estoque/relatorio_clientes_debitos_pdf.html')
        self.assertEqual(resp.context['total_clientes'], 1)
        self.assertEqual(resp.context['total_compras_pendentes'], 1)
        self.assertEqual(resp.context['total_geral_em_aberto'], Decimal('350.00'))
        self.assertContains(resp, self.cliente.nome)
        self.assertContains(resp, 'V-DEB-01')

    def test_relatorio_clientes_debitos_filtros_e_ordenacao(self):
        # Cria um segundo cliente com débito vencido
        cliente2 = Cliente.objects.create(
            empresa=self.empresa,
            nome='Ana Vencida',
            cpf_cnpj='111.222.333-44',
            telefone='(11) 98888-7777',
            cidade='São Paulo',
            limite_credito=Decimal('1000.00')
        )
        venda2 = Venda.objects.create(
            empresa=self.empresa,
            codigo_venda='V-DEB-VENC-02',
            cliente=cliente2,
            usuario=self.user,
            valor_subtotal=Decimal('500.00'),
            desconto=Decimal('0.00'),
            valor_adicional=Decimal('0.00'),
            valor_total=Decimal('500.00'),
            forma_pagamento='CREDIARIO',
            status='CONCLUIDA',
            status_pagamento='PENDENTE'
        )
        ContaReceber.objects.create(
            empresa=self.empresa,
            cliente=cliente2,
            venda=venda2,
            numero_parcela=1,
            total_parcelas=1,
            valor_parcela=Decimal('500.00'),
            valor_pago=Decimal('0.00'),
            data_vencimento=timezone.localdate() - timedelta(days=5),
            status='ATRASADO'
        )

        # Filtro de busca por nome
        resp_q = self.client.get(reverse('relatorio_clientes_debitos'), {'q': 'Ana'}, HTTP_HOST='localhost')
        self.assertEqual(resp_q.status_code, 200)
        self.assertEqual(resp_q.context['total_clientes'], 1)
        self.assertContains(resp_q, 'Ana Vencida')

        # Filtro apenas vencidas
        resp_venc = self.client.get(reverse('relatorio_clientes_debitos'), {'apenas_vencidas': '1'}, HTTP_HOST='localhost')
        self.assertEqual(resp_venc.status_code, 200)
        self.assertContains(resp_venc, 'Ana Vencida')

        # Ordenação por maior dívida
        resp_ord = self.client.get(reverse('relatorio_clientes_debitos'), {'ordem': 'maior_divida'}, HTTP_HOST='localhost')
        self.assertEqual(resp_ord.status_code, 200)
        self.assertTrue(len(resp_ord.context['grupos_clientes']) >= 1)

    def test_exportar_relatorio_clientes_debitos_csv(self):
        resp = self.client.get(reverse('exportar_relatorio_clientes_debitos_csv'), HTTP_HOST='localhost')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('Content-Type'), 'text/csv; charset=utf-8-sig')
        content = resp.content.decode('utf-8-sig')
        self.assertIn('Cliente;CPF/CNPJ;Telefone;Cidade', content)


class ListaLotesBuscaTests(TestCase):
    """Busca (q) e paginação da página de Entradas (lista_lotes)."""

    def setUp(self):
        self.empresa = Empresa.objects.create(nome='Empresa Lotes A')
        self.user = User.objects.create_user(username='lotes.a', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user, empresa=self.empresa, e_dono=True)

        self.parafuso = Produto.objects.create(
            empresa=self.empresa, nome='Parafuso Sextavado', sku='PAR-001', ean='7890000000011'
        )
        self.tinta = Produto.objects.create(
            empresa=self.empresa, nome='Tinta Acrilica', sku='TIN-777', ean='7890000000022'
        )
        self.lote_parafuso = Lote.objects.create(
            produto=self.parafuso, numero_lote='L-ALFA-01', fornecedor='Ferragens Norte',
            numero_nota_fiscal='NF-1001', quantidade_inicial=10, quantidade_atual=10,
            preco_compra=Decimal('1.50'),
        )
        self.lote_tinta = Lote.objects.create(
            produto=self.tinta, numero_lote='L-BETA-02', fornecedor='Cores do Sul',
            numero_nota_fiscal='NF-2002', quantidade_inicial=5, quantidade_atual=5,
            preco_compra=Decimal('20.00'),
        )

        # Outra empresa (isolamento multi-tenant)
        self.empresa_b = Empresa.objects.create(nome='Empresa Lotes B')
        self.user_b = User.objects.create_user(username='lotes.b', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user_b, empresa=self.empresa_b, e_dono=True)
        self.produto_b = Produto.objects.create(empresa=self.empresa_b, nome='Parafuso Concorrente')
        self.lote_b = Lote.objects.create(
            produto=self.produto_b, numero_lote='L-ALFA-99', fornecedor='Ferragens Norte',
            numero_nota_fiscal='NF-9999', quantidade_inicial=3, quantidade_atual=3,
        )

        self.url = reverse('lista_lotes')
        self.client.force_login(self.user)

    def _lotes(self, resp):
        return list(resp.context['page_obj'])

    def test_sem_busca_lista_todos_da_empresa(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        lotes = self._lotes(resp)
        self.assertEqual(len(lotes), 2)
        self.assertNotIn(self.lote_b, lotes)
        self.assertEqual(resp.context['total_resultados'], 2)

    def test_busca_vazia_ou_so_espacos_equivale_a_sem_busca(self):
        resp = self.client.get(self.url, {'q': '   '})
        self.assertEqual(len(self._lotes(resp)), 2)
        self.assertEqual(resp.context['query'], '')

    def test_busca_por_nome_do_produto(self):
        resp = self.client.get(self.url, {'q': 'sextavado'})
        self.assertEqual(self._lotes(resp), [self.lote_parafuso])

    def test_busca_por_sku(self):
        resp = self.client.get(self.url, {'q': 'TIN-777'})
        self.assertEqual(self._lotes(resp), [self.lote_tinta])

    def test_busca_por_ean(self):
        resp = self.client.get(self.url, {'q': '7890000000022'})
        self.assertEqual(self._lotes(resp), [self.lote_tinta])

    def test_busca_por_numero_do_lote(self):
        resp = self.client.get(self.url, {'q': 'l-beta'})
        self.assertEqual(self._lotes(resp), [self.lote_tinta])

    def test_busca_por_fornecedor(self):
        resp = self.client.get(self.url, {'q': 'cores do sul'})
        self.assertEqual(self._lotes(resp), [self.lote_tinta])

    def test_busca_por_nota_fiscal(self):
        resp = self.client.get(self.url, {'q': 'NF-1001'})
        self.assertEqual(self._lotes(resp), [self.lote_parafuso])

    def test_busca_sem_resultado_mostra_mensagem_diferenciada(self):
        resp = self.client.get(self.url, {'q': 'inexistente-xyz'})
        self.assertEqual(self._lotes(resp), [])
        self.assertContains(resp, 'Nenhuma entrada encontrada para')
        self.assertNotContains(resp, 'Nenhuma entrada registrada.')

    def test_isolamento_entre_empresas_na_busca(self):
        # 'Ferragens Norte' existe nas duas empresas: so a da empresa A pode aparecer
        resp = self.client.get(self.url, {'q': 'Ferragens Norte'})
        self.assertEqual(self._lotes(resp), [self.lote_parafuso])

        self.client.force_login(self.user_b)
        resp_b = self.client.get(self.url, {'q': 'Ferragens Norte'})
        self.assertEqual(self._lotes(resp_b), [self.lote_b])

    def test_paginacao_mantem_busca_q(self):
        for i in range(25):
            Lote.objects.create(
                produto=self.parafuso, numero_lote=f'PAG-{i:02d}', fornecedor='Fornecedor Paginado',
                quantidade_inicial=1, quantidade_atual=1,
            )
        resp = self.client.get(self.url, {'q': 'Fornecedor Paginado'})
        self.assertEqual(len(self._lotes(resp)), 20)
        self.assertEqual(resp.context['total_resultados'], 25)
        self.assertContains(resp, 'page=2&q=Fornecedor%20Paginado')

        resp2 = self.client.get(self.url, {'q': 'Fornecedor Paginado', 'page': 2})
        self.assertEqual(len(self._lotes(resp2)), 5)
        self.assertContains(resp2, 'page=1&q=Fornecedor%20Paginado')

    def test_pagina_invalida_nao_quebra(self):
        resp = self.client.get(self.url, {'page': 'abc'})
        self.assertEqual(resp.status_code, 200)

    def test_acoes_de_edicao_apenas_para_dono(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, reverse('editar_lote', args=[self.lote_parafuso.pk]))

        funcionario = User.objects.create_user(username='lotes.func', password='SenhaForte123!')
        UserProfile.objects.create(user=funcionario, empresa=self.empresa, e_dono=False)
        self.client.force_login(funcionario)
        resp_f = self.client.get(self.url)
        self.assertNotContains(resp_f, reverse('editar_lote', args=[self.lote_parafuso.pk]))


# ===========================================================================
# ORÇAMENTOS / PRÉ-VENDA
# ===========================================================================
from .models import Orcamento, ItemOrcamento


class OrcamentoModeloTests(TestCase):
    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp Modelo')
        self.p1 = Produto.objects.create(empresa=self.emp, nome='Item A', disponivel_venda=True, preco_venda=Decimal('10.00'))
        self.p2 = Produto.objects.create(empresa=self.emp, nome='Item B', disponivel_venda=True, preco_venda=Decimal('20.00'))

    def _orc(self, **extra):
        return Orcamento.objects.create(empresa=self.emp, **extra)

    def _item(self, orc, produto, qtd, preco):
        return ItemOrcamento.objects.create(
            orcamento=orc, produto=produto, nome_produto=produto.nome, quantidade=qtd,
            preco_unitario=Decimal(preco), subtotal=Decimal(preco) * qtd)

    def test_codigo_gerado_no_formato_e_unico(self):
        a, b = self._orc(), self._orc()
        self.assertRegex(a.codigo, r'^OR-\d{6}-[0-9A-F]{6}$')
        self.assertNotEqual(a.codigo, b.codigo)

    def test_status_padrao_aberto_e_totais_zerados(self):
        o = self._orc()
        self.assertEqual(o.status, 'ABERTO')
        self.assertEqual(o.valor_total, Decimal('0.00'))
        self.assertIsNone(o.venda)

    def test_validade_padrao_sete_dias_na_criacao(self):
        o = self._orc()
        self.assertEqual(o.validade_ate, timezone.localdate() + timedelta(days=7))

    def test_validade_informada_e_preservada(self):
        data = timezone.localdate() + timedelta(days=30)
        o = self._orc(validade_ate=data)
        self.assertEqual(o.validade_ate, data)

    def test_validade_vazia_na_edicao_nao_e_reposta(self):
        o = self._orc()
        o.validade_ate = None
        o.save()
        o.refresh_from_db()
        self.assertIsNone(o.validade_ate)

    def test_recalcular_totais_soma_itens_desconto_e_adicional(self):
        o = self._orc(desconto=Decimal('5.00'), valor_adicional=Decimal('3.00'))
        self._item(o, self.p1, 4, '2.50')
        self._item(o, self.p2, 1, '30.00')
        total = o.recalcular_totais()
        o.refresh_from_db()
        self.assertEqual(total, Decimal('38.00'))
        self.assertEqual(o.valor_subtotal, Decimal('40.00'))
        self.assertEqual(o.valor_total, Decimal('38.00'))

    def test_recalcular_totais_nunca_negativo(self):
        o = self._orc(desconto=Decimal('500.00'))
        self._item(o, self.p1, 1, '10.00')
        o.recalcular_totais()
        self.assertEqual(o.valor_total, Decimal('0.00'))

    def test_recalcular_totais_sem_salvar_nao_grava(self):
        o = self._orc()
        self._item(o, self.p1, 2, '10.00')
        o.recalcular_totais(salvar=False)
        self.assertEqual(o.valor_total, Decimal('20.00'))
        self.assertEqual(Orcamento.objects.get(pk=o.pk).valor_total, Decimal('0.00'))

    def test_esta_expirado_e_pode_editar(self):
        hoje = timezone.localdate()
        aberto = self._orc(validade_ate=hoje)
        self.assertFalse(aberto.esta_expirado)
        self.assertTrue(aberto.pode_editar)
        vencido = self._orc(validade_ate=hoje - timedelta(days=1))
        self.assertTrue(vencido.esta_expirado)
        self.assertFalse(vencido.pode_editar)

    def test_status_nao_aberto_nao_edita_nem_expira(self):
        ontem = timezone.localdate() - timedelta(days=1)
        for status in ('CONVERTIDO', 'CANCELADO'):
            o = self._orc(status=status, validade_ate=ontem)
            self.assertFalse(o.esta_expirado, status)
            self.assertFalse(o.pode_editar, status)

    def test_nome_cliente_exibicao(self):
        self.assertEqual(self._orc().nome_cliente_exibicao, 'Consumidor Final')
        self.assertEqual(self._orc(cliente_nome_avulso='Joao').nome_cliente_exibicao, 'Joao')
        cli = Cliente.objects.create(empresa=self.emp, nome='Maria')
        self.assertEqual(self._orc(cliente=cli, cliente_nome_avulso='Joao').nome_cliente_exibicao, 'Maria')

    def test_item_nome_exibicao_com_produto_excluido(self):
        o = self._orc()
        item = self._item(o, self.p1, 1, '10.00')
        self.p1.delete()
        item.refresh_from_db()
        self.assertIsNone(item.produto)
        self.assertEqual(item.nome_exibicao, 'Item A')

    def test_excluir_orcamento_remove_itens_e_cliente_excluido_preserva_orcamento(self):
        cli = Cliente.objects.create(empresa=self.emp, nome='Maria')
        o = self._orc(cliente=cli)
        self._item(o, self.p1, 1, '10.00')
        cli.delete()
        o.refresh_from_db()
        self.assertIsNone(o.cliente)
        o.delete()
        self.assertEqual(ItemOrcamento.objects.count(), 0)


class OrcamentoViewsTests(TestCase):
    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp A')
        self.dono = User.objects.create_user('a.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.dono, empresa=self.emp, e_dono=True)
        self.func = User.objects.create_user('a.func', password='SenhaForte123!')
        UserProfile.objects.create(user=self.func, empresa=self.emp, e_dono=False)
        self.p1 = Produto.objects.create(empresa=self.emp, nome='Parafuso', disponivel_venda=True, preco_venda=Decimal('2.50'))
        self.p2 = Produto.objects.create(empresa=self.emp, nome='Tinta', disponivel_venda=True, preco_venda=Decimal('30.00'))
        self.cli = Cliente.objects.create(empresa=self.emp, nome='Maria Cliente')
        self.emp_b = Empresa.objects.create(nome='Emp B')
        self.user_b = User.objects.create_user('b.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user_b, empresa=self.emp_b, e_dono=True)
        self.p_b = Produto.objects.create(empresa=self.emp_b, nome='Alheio', disponivel_venda=True)
        self.client.force_login(self.dono)

    def _post(self, itens, **extra):
        data = {'itens_json': json.dumps(itens), 'desconto': '0', 'valor_adicional': '0',
                'cliente_id': '', 'cliente_nome_avulso': 'Joao', 'observacoes': '', 'validade_ate': ''}
        data.update(extra)
        return self.client.post(reverse('criar_orcamento'), data)

    def _criar(self, **extra):
        r = self._post([
            {'produto_id': self.p1.id, 'quantidade': 4, 'preco_unitario': '2.50'},
            {'produto_id': self.p2.id, 'quantidade': 1, 'preco_unitario': '30.00'},
        ], **extra)
        self.assertEqual(r.status_code, 302, getattr(r, 'context', None) and r.context.get('erro'))
        return Orcamento.objects.latest('pk')

    def test_get_paginas(self):
        self.assertEqual(self.client.get(reverse('lista_orcamentos')).status_code, 200)
        self.assertEqual(self.client.get(reverse('criar_orcamento')).status_code, 200)
        o = self._criar()
        for nome in ['detalhe_orcamento', 'editar_orcamento', 'imprimir_orcamento']:
            self.assertEqual(self.client.get(reverse(nome, args=[o.pk])).status_code, 200, nome)
        self.assertEqual(self.client.get(reverse('imprimir_orcamento', args=[o.pk]) + '?modo=pdf').status_code, 200)

    def test_criar_totais_e_validade_padrao(self):
        o = self._criar(desconto='5,00', valor_adicional='10', descricao_adicional='')
        self.assertEqual(o.valor_subtotal, Decimal('40.00'))
        self.assertEqual(o.valor_total, Decimal('45.00'))
        self.assertEqual(o.descricao_adicional, 'Frete / Acréscimo')
        self.assertEqual(o.validade_ate, timezone.localdate() + timedelta(days=7))
        self.assertEqual(o.itens.count(), 2)
        self.assertEqual(o.usuario, self.dono)
        self.assertTrue(o.codigo.startswith('OR-'))
        self.assertEqual(o.itens.first().nome_produto in ('Parafuso', 'Tinta'), True)

    def test_validacoes(self):
        base = {'produto_id': self.p1.id, 'quantidade': 1, 'preco_unitario': '1.00'}
        casos = {
            'sem itens': [],
            'qtd zero': [dict(base, quantidade=0)],
            'qtd fracionada': [dict(base, quantidade='1.5')],
            'preco negativo': [dict(base, preco_unitario='-1')],
            'preco texto': [dict(base, preco_unitario='abc')],
            'preco NaN': [dict(base, preco_unitario='NaN')],
            'produto de outra empresa': [dict(base, produto_id=self.p_b.id)],
            'produto inexistente': [dict(base, produto_id=999999)],
            'valor gigante': [dict(base, preco_unitario='99999999.99', quantidade=2)],
        }
        for nome, itens in casos.items():
            r = self._post(itens)
            self.assertEqual(r.status_code, 200, nome)
            self.assertTrue(r.context['erro'], nome)
        self.assertEqual(Orcamento.objects.count(), 0)
        r = self._post([base], desconto='50')
        self.assertEqual(r.status_code, 200)
        r = self._post([base], desconto='-1')
        self.assertEqual(r.status_code, 200)
        r = self._post([base], validade_ate='2000-01-01')
        self.assertEqual(r.status_code, 200)
        r = self._post([base], cliente_id='999999')
        self.assertEqual(r.status_code, 200)
        r = self._post('nao e json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Orcamento.objects.count(), 0)

    def test_cliente_cadastrado_zera_avulso(self):
        o = self._criar(cliente_id=str(self.cli.id), cliente_nome_avulso='Ignorado')
        self.assertEqual(o.cliente, self.cli)
        self.assertEqual(o.cliente_nome_avulso, '')

    def test_editar_recria_itens(self):
        o = self._criar()
        r = self.client.post(reverse('editar_orcamento', args=[o.pk]), {
            'itens_json': json.dumps([{'produto_id': self.p2.id, 'quantidade': 2, 'preco_unitario': '31.00'}]),
            'desconto': '2', 'valor_adicional': '0', 'cliente_id': '', 'cliente_nome_avulso': 'Novo', 'observacoes': 'obs',
            'validade_ate': (timezone.localdate() + timedelta(days=3)).isoformat()})
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.itens.count(), 1)
        self.assertEqual(o.valor_total, Decimal('60.00'))
        self.assertEqual(o.cliente_nome_avulso, 'Novo')

    def test_edicao_erro_mantem_orcamento(self):
        o = self._criar()
        r = self.client.post(reverse('editar_orcamento', args=[o.pk]), {'itens_json': '[]'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(o.itens.count(), 2)

    def test_cancelar_e_bloqueios(self):
        o = self._criar()
        r = self.client.get(reverse('cancelar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 405)
        r = self.client.post(reverse('cancelar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.status, 'CANCELADO')
        r = self.client.get(reverse('editar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 302)
        r = self.client.post(reverse('editar_orcamento', args=[o.pk]), {'itens_json': '[]'})
        self.assertEqual(r.status_code, 302)

    def test_funcionario_so_cancela_o_proprio(self):
        o = self._criar()  # criado pelo dono
        self.client.force_login(self.func)
        self.client.post(reverse('cancelar_orcamento', args=[o.pk]))
        o.refresh_from_db()
        self.assertEqual(o.status, 'ABERTO')
        # funcionário cria e cancela o seu
        self.client.post(reverse('criar_orcamento'), {
            'itens_json': json.dumps([{'produto_id': self.p1.id, 'quantidade': 1, 'preco_unitario': '1'}]),
            'cliente_nome_avulso': 'X'})
        meu = Orcamento.objects.filter(usuario=self.func).get()
        self.client.post(reverse('cancelar_orcamento', args=[meu.pk]))
        meu.refresh_from_db()
        self.assertEqual(meu.status, 'CANCELADO')

    def test_isolamento_entre_empresas(self):
        o = self._criar()
        self.client.force_login(self.user_b)
        for nome in ['detalhe_orcamento', 'editar_orcamento', 'imprimir_orcamento']:
            self.assertEqual(self.client.get(reverse(nome, args=[o.pk])).status_code, 404, nome)
        self.assertEqual(self.client.post(reverse('cancelar_orcamento', args=[o.pk])).status_code, 404)
        lista = self.client.get(reverse('lista_orcamentos'))
        self.assertEqual(len(list(lista.context['page_obj'])), 0)
        # B tenta usar produto de A
        r = self.client.post(reverse('criar_orcamento'), {
            'itens_json': json.dumps([{'produto_id': self.p1.id, 'quantidade': 1, 'preco_unitario': '1'}])})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Orcamento.objects.filter(empresa=self.emp_b).count(), 0)

    def test_expirado_nao_edita_e_filtros(self):
        o = self._criar()
        Orcamento.objects.filter(pk=o.pk).update(validade_ate=timezone.localdate() - timedelta(days=1))
        self.assertEqual(self.client.get(reverse('editar_orcamento', args=[o.pk])).status_code, 302)
        url = reverse('lista_orcamentos')
        def ids(**q):
            return [x.pk for x in self.client.get(url, q).context['page_obj']]
        self.assertEqual(ids(status='EXPIRADO'), [o.pk])
        self.assertEqual(ids(status='ABERTO'), [])
        self.assertEqual(ids(q=o.codigo), [o.pk])
        self.assertEqual(ids(q='Joao'), [o.pk])
        self.assertEqual(ids(q='inexistente'), [])
        self.assertEqual(ids(status='CANCELADO'), [])
        self.assertEqual(ids(status='LIXO'), [o.pk])  # status inválido é ignorado
        self.client.post(reverse('cancelar_orcamento', args=[o.pk]))  # expirado ainda cancela
        o.refresh_from_db()
        self.assertEqual(o.status, 'CANCELADO')

    def test_paginacao(self):
        for _ in range(17):
            self._criar()
        r = self.client.get(reverse('lista_orcamentos'))
        self.assertEqual(len(list(r.context['page_obj'])), 15)
        self.assertEqual(len(list(self.client.get(reverse('lista_orcamentos'), {'page': 2}).context['page_obj'])), 2)

    def test_xss_escapado(self):
        o = self._criar(observacoes='<script>alert(1)</script>', cliente_nome_avulso='<b>x</b>')
        for nome in ['detalhe_orcamento', 'imprimir_orcamento']:
            html = self.client.get(reverse(nome, args=[o.pk])).content.decode()
            self.assertNotIn('<script>alert(1)</script>', html, nome)
            self.assertNotIn('<b>x</b>', html, nome)
        html = self.client.get(reverse('editar_orcamento', args=[o.pk])).content.decode()
        self.assertNotIn('<script>alert(1)</script>', html)

    def test_modulo_desativado_redireciona(self):
        cfg = self.emp.configuracao
        cfg.modulo_vendas_pdv = False
        cfg.save()
        for nome in ['lista_orcamentos', 'criar_orcamento']:
            self.assertEqual(self.client.get(reverse(nome)).status_code, 302, nome)

    def test_anonimo_redireciona_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('lista_orcamentos')).status_code, 302)

    def test_menu_presente(self):
        html = self.client.get(reverse('lista_orcamentos')).content.decode()
        self.assertIn(reverse('criar_orcamento'), html)

    def test_nao_afeta_vendas_nem_estoque(self):
        from estoque.models import Venda, SaidaEstoque
        self._criar()
        self.assertEqual(Venda.objects.count(), 0)
        self.assertEqual(SaidaEstoque.objects.count(), 0)

    def test_imprimir_orcamento_traz_aviso_sem_valor_fiscal(self):
        o = self._criar()
        r = self.client.get(reverse('imprimir_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'sem valor fiscal')
        self.assertContains(r, o.codigo)
        self.assertContains(r, 'window.print()')
        self.assertContains(r, 'Parafuso')

    def test_imprimir_orcamento_modo_pdf_e_outra_empresa(self):
        o = self._criar()
        r = self.client.get(reverse('imprimir_orcamento', args=[o.pk]) + '?modo=pdf')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'sem valor fiscal')
        self.client.force_login(self.user_b)
        r = self.client.get(reverse('imprimir_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 404)


class OrcamentoConversaoPDVTests(TestCase):
    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp A')
        self.dono = User.objects.create_user('a.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.dono, empresa=self.emp, e_dono=True)
        self.p1 = Produto.objects.create(empresa=self.emp, nome='Parafuso', disponivel_venda=True, preco_venda=Decimal('2.50'))
        self.p2 = Produto.objects.create(empresa=self.emp, nome='Tinta', disponivel_venda=True, preco_venda=Decimal('30.00'))
        self.l1 = Lote.objects.create(produto=self.p1, numero_lote='L1', preco_compra=1, quantidade_inicial=10, quantidade_atual=10)
        self.l2 = Lote.objects.create(produto=self.p2, numero_lote='L2', preco_compra=10, quantidade_inicial=5, quantidade_atual=5)
        self.cli = Cliente.objects.create(empresa=self.emp, nome='Maria Cliente')
        self.emp_b = Empresa.objects.create(nome='Emp B')
        self.user_b = User.objects.create_user('b.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user_b, empresa=self.emp_b, e_dono=True)
        self.client.force_login(self.dono)

    # -------- helpers
    def _orc(self, status='ABERTO', **extra):
        o = Orcamento.objects.create(empresa=self.emp, usuario=self.dono, cliente=self.cli,
                                     desconto=Decimal('5.00'), valor_adicional=Decimal('3.00'),
                                     descricao_adicional='Frete', observacoes='Entregar cedo', status=status, **extra)
        ItemOrcamento.objects.create(orcamento=o, produto=self.p1, nome_produto='Parafuso', quantidade=4,
                                     preco_unitario=Decimal('2.50'), subtotal=Decimal('10.00'))
        ItemOrcamento.objects.create(orcamento=o, produto=self.p2, nome_produto='Tinta', quantidade=1,
                                     preco_unitario=Decimal('30.00'), subtotal=Decimal('30.00'))
        o.recalcular_totais()
        return o

    def _get(self, orc_id):
        return self.client.get(reverse('registrar_venda') + f'?orcamento={orc_id}')

    def _post_venda(self, itens, orc_id=None, **extra):
        data = {'itens_json': json.dumps(itens), 'forma_pagamento': 'DINHEIRO', 'desconto': '5.00',
                'valor_adicional': '3.00', 'descricao_adicional': 'Frete', 'cliente_id': str(self.cli.id),
                'observacoes': 'Origem'}
        if orc_id is not None:
            data['orcamento_id'] = str(orc_id)
        data.update(extra)
        return self.client.post(reverse('registrar_venda'), data)

    def _itens_ok(self):
        return [{'produto_id': self.p1.id, 'quantidade': 4, 'preco_unitario': 2.5, 'lote_id': None},
                {'produto_id': self.p2.id, 'quantidade': 1, 'preco_unitario': 30.0, 'lote_id': None}]

    def _saldos(self):
        self.l1.refresh_from_db(); self.l2.refresh_from_db()
        return self.l1.quantidade_atual, self.l2.quantidade_atual

    # -------- GET do PDV
    def test_get_preload_aberto(self):
        o = self._orc()
        r = self._get(o.pk)
        self.assertEqual(r.status_code, 200)
        pre = r.context['preload_orcamento']
        self.assertEqual(pre['orcamento_id'], o.pk)
        self.assertEqual(len(pre['itens']), 2)
        self.assertEqual(pre['cliente_id'], self.cli.id)
        self.assertEqual(pre['desconto'], 5.0)
        self.assertEqual(pre['valor_adicional'], 3.0)
        self.assertEqual(pre['descricao_adicional'], 'Frete')
        self.assertTrue(pre['observacoes'].startswith(f'Origem: orçamento {o.codigo}'))
        self.assertIn('Entregar cedo', pre['observacoes'])
        self.assertTrue(all('lote_id' not in i for i in pre['itens']))
        html = r.content.decode()
        self.assertIn('name="orcamento_id"', html)
        self.assertIn('id="preload-orcamento-data"', html)
        self.assertIn(o.codigo, html)
        self.assertIn('preCarregarOrcamento', html)

    def test_get_sem_orcamento_igual_antes(self):
        r = self.client.get(reverse('registrar_venda'))
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context['preload_orcamento'])
        html = r.content.decode()
        self.assertNotIn('name="orcamento_id"', html)
        self.assertNotIn('id="preload-orcamento-data"', html)

    def test_get_convertido_nao_carrega(self):
        o = self._orc(status='CONVERTIDO')
        r = self._get(o.pk)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context['preload_orcamento'])
        html = r.content.decode()
        self.assertNotIn('name="orcamento_id"', html)
        self.assertIn('não pode ser convertido', html)

    def test_get_cancelado_nao_carrega(self):
        o = self._orc(status='CANCELADO')
        r = self._get(o.pk)
        self.assertIsNone(r.context['preload_orcamento'])

    def test_get_outra_empresa_404_e_id_invalido_404(self):
        o = self._orc()
        self.client.force_login(self.user_b)
        self.assertEqual(self._get(o.pk).status_code, 404)
        self.client.force_login(self.dono)
        self.assertEqual(self._get('abc').status_code, 404)
        self.assertEqual(self._get(999999).status_code, 404)

    def test_get_produto_inativo_ignorado_e_nao_marcado_para_venda_carrega(self):
        o = self._orc()
        self.p2.ativo = False; self.p2.save()
        r = self._get(o.pk)
        pre = r.context['preload_orcamento']
        self.assertEqual([i['produto_id'] for i in pre['itens']], [self.p1.id])
        self.assertIn('produto inativo', r.content.decode())
        # O PDV vende qualquer produto ativo: "disponivel_venda=False" NÃO impede a pré-carga.
        self.p2.ativo = True; self.p2.disponivel_venda = False; self.p2.save()
        r = self._get(o.pk)
        self.assertEqual(len(r.context['preload_orcamento']['itens']), 2)
        self.assertNotIn('não disponível para venda', r.content.decode())

    def test_get_produto_excluido_ignorado(self):
        o = self._orc()
        self.p2.delete()
        r = self._get(o.pk)
        self.assertEqual(len(r.context['preload_orcamento']['itens']), 1)
        self.assertIn('produto excluído', r.content.decode())

    def test_get_todos_itens_ignorados_vira_pdv_vazio(self):
        o = self._orc()
        Produto.objects.filter(pk__in=[self.p1.pk, self.p2.pk]).update(ativo=False)
        r = self._get(o.pk)
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context['preload_orcamento'])
        self.assertNotIn('name="orcamento_id"', r.content.decode())

    def test_get_aviso_preco_e_saldo_e_expirado(self):
        o = self._orc()
        Orcamento.objects.filter(pk=o.pk).update(validade_ate=timezone.localdate() - timedelta(days=3))
        Produto.objects.filter(pk=self.p1.pk).update(preco_venda=Decimal('9.99'))
        Lote.objects.filter(pk=self.l1.pk).update(quantidade_atual=2)
        r = self._get(o.pk)
        html = r.content.decode()
        pre = r.context['preload_orcamento']
        self.assertIsNotNone(pre)                              # expirado ainda converte
        self.assertEqual(pre['itens'][0]['preco_unitario'], 2.5)  # mantém preço do orçamento
        self.assertIn('venceu em', html)
        self.assertIn('preço de tabela mudou', html)
        self.assertIn('Saldo insuficiente no momento', html)

    def test_get_cliente_inativo_nao_pre_seleciona(self):
        o = self._orc()
        self.cli.ativo = False; self.cli.save()
        r = self._get(o.pk)
        self.assertIsNone(r.context['preload_orcamento']['cliente_id'])
        self.assertIn('inativo ou indisponível', r.content.decode())

    # -------- POST: conversão
    def test_post_converte_baixa_estoque_uma_vez_e_marca(self):
        o = self._orc()
        r = self._post_venda(self._itens_ok(), orc_id=o.pk)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Venda.objects.count(), 1)
        v = Venda.objects.get()
        o.refresh_from_db()
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(o.venda_id, v.pk)
        self.assertEqual(self._saldos(), (6, 4))
        self.assertEqual(SaidaEstoque.objects.count(), 2)
        self.assertEqual(ItemVenda.objects.filter(venda=v).count(), 2)
        self.assertEqual(v.valor_total, Decimal('38.00'))

    def test_post_orcamento_ja_convertido_faz_rollback(self):
        o = self._orc()
        self.assertEqual(self._post_venda(self._itens_ok(), orc_id=o.pk).status_code, 302)
        r = self._post_venda(self._itens_ok(), orc_id=o.pk)      # reenvio / segunda aba
        self.assertEqual(r.status_code, 200)
        self.assertIn('não está mais em aberto', r.context['error_message'])
        self.assertEqual(Venda.objects.count(), 1)
        self.assertEqual(self._saldos(), (6, 4))                 # não baixou de novo
        self.assertEqual(SaidaEstoque.objects.count(), 2)
        self.assertIsNone(r.context['preload_orcamento'])

    def test_post_orcamento_cancelado_nao_vende(self):
        o = self._orc(status='CANCELADO')
        r = self._post_venda(self._itens_ok(), orc_id=o.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Venda.objects.count(), 0)
        self.assertEqual(self._saldos(), (10, 5))
        o.refresh_from_db(); self.assertEqual(o.status, 'CANCELADO')

    def test_post_orcamento_de_outra_empresa_ou_inexistente_ou_invalido(self):
        o = self._orc()
        for oid in ('999999', 'abc'):
            r = self._post_venda(self._itens_ok(), orc_id=oid)
            self.assertEqual(r.status_code, 200, oid)
            self.assertTrue(r.context['error_message'], oid)
        self.client.force_login(self.user_b)
        pb = Produto.objects.create(empresa=self.emp_b, nome='B', disponivel_venda=True)
        lb = Lote.objects.create(produto=pb, numero_lote='B', quantidade_inicial=5, quantidade_atual=5)
        r = self.client.post(reverse('registrar_venda'), {
            'itens_json': json.dumps([{'produto_id': pb.id, 'quantidade': 1, 'preco_unitario': 1, 'lote_id': None}]),
            'forma_pagamento': 'DINHEIRO', 'orcamento_id': str(o.pk)})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Venda.objects.count(), 0)
        lb.refresh_from_db(); self.assertEqual(lb.quantidade_atual, 5)
        o.refresh_from_db(); self.assertEqual(o.status, 'ABERTO')
        self.assertEqual(self._saldos(), (10, 5))

    def test_post_sem_orcamento_id_continua_igual(self):
        o = self._orc()
        r = self._post_venda(self._itens_ok())
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Venda.objects.count(), 1)
        self.assertEqual(self._saldos(), (6, 4))
        o.refresh_from_db()
        self.assertEqual(o.status, 'ABERTO')
        self.assertIsNone(o.venda_id)

    def test_post_falha_de_estoque_mantem_orcamento_aberto_e_recarrega_carrinho(self):
        o = self._orc()
        itens = self._itens_ok(); itens[0]['quantidade'] = 99
        r = self._post_venda(itens, orc_id=o.pk)
        self.assertEqual(r.status_code, 200)
        self.assertIn('Saldo insuficiente', r.context['error_message'])
        o.refresh_from_db(); self.assertEqual(o.status, 'ABERTO'); self.assertIsNone(o.venda_id)
        self.assertEqual(Venda.objects.count(), 0)
        self.assertEqual(self._saldos(), (10, 5))
        self.assertIsNotNone(r.context['preload_orcamento'])      # carrinho reaparece
        self.assertIn('name="orcamento_id"', r.content.decode())

    def test_post_falha_de_pagamento_reverte_estoque_e_orcamento(self):
        o = self._orc()
        r = self._post_venda(self._itens_ok(), orc_id=o.pk, forma_pagamento='MULTIPLO', pagamentos_multiplos_json='[]')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Venda.objects.count(), 0)
        self.assertEqual(self._saldos(), (10, 5))
        self.assertEqual(SaidaEstoque.objects.count(), 0)
        o.refresh_from_db(); self.assertEqual(o.status, 'ABERTO')

    # -------- pós-conversão
    def test_convertido_nao_edita_nem_cancela(self):
        o = self._orc()
        self._post_venda(self._itens_ok(), orc_id=o.pk)
        o.refresh_from_db()
        total = o.valor_total
        r = self.client.get(reverse('editar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 302)
        r = self.client.post(reverse('editar_orcamento', args=[o.pk]), {
            'itens_json': json.dumps([{'produto_id': self.p1.id, 'quantidade': 1, 'preco_unitario': '1.00'}]),
            'desconto': '0', 'valor_adicional': '0', 'observacoes': 'x'})
        self.assertIn(r.status_code, (302, 200))
        o.refresh_from_db()
        self.assertEqual(o.valor_total, total)
        self.assertEqual(o.itens.count(), 2)
        self.client.post(reverse('cancelar_orcamento', args=[o.pk]))
        o.refresh_from_db(); self.assertEqual(o.status, 'CONVERTIDO')

    def test_detalhe_botao_e_link_da_venda(self):
        o = self._orc()
        html = self.client.get(reverse('detalhe_orcamento', args=[o.pk])).content.decode()
        self.assertIn('Converter em venda', html)
        self.assertIn(f"{reverse('registrar_venda')}?orcamento={o.pk}", html)
        self._post_venda(self._itens_ok(), orc_id=o.pk)
        o.refresh_from_db()
        html = self.client.get(reverse('detalhe_orcamento', args=[o.pk])).content.decode()
        self.assertNotIn('Converter em venda', html)
        self.assertIn(o.venda.codigo_venda, html)
        self.assertIn(reverse('detalhe_venda', args=[o.venda.pk]), html)

    def test_expirado_mostra_botao_converter(self):
        o = self._orc()
        Orcamento.objects.filter(pk=o.pk).update(validade_ate=timezone.localdate() - timedelta(days=1))
        html = self.client.get(reverse('detalhe_orcamento', args=[o.pk])).content.decode()
        self.assertIn('Converter em venda', html)

    def test_modulo_pdv_desativado_bloqueia(self):
        o = self._orc()
        cfg = self.emp.configuracao
        cfg.modulo_vendas_pdv = False; cfg.save()
        r = self._get(o.pk)
        self.assertEqual(r.status_code, 302)


import time as _time_robustez


class OrcamentoValidacaoRobustezTests(TestCase):
    """Regressão dos achados do revisor: DoS por expoente, 500 por valor grande/malformado e estouro de max_digits."""

    LIMITE = Decimal('99999999.99')

    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp Robustez')
        self.user = User.objects.create_user('r.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user, empresa=self.emp, e_dono=True)
        self.p1 = Produto.objects.create(empresa=self.emp, nome='Item R', disponivel_venda=True, preco_venda=Decimal('2.50'))
        self.client.force_login(self.user)

    def _item(self, **extra):
        item = {'produto_id': self.p1.id, 'quantidade': 1, 'preco_unitario': '1.00'}
        item.update(extra)
        return item

    def _post(self, itens, **extra):
        data = {'itens_json': json.dumps(itens), 'desconto': '0', 'valor_adicional': '0',
                'cliente_id': '', 'cliente_nome_avulso': 'Joao', 'observacoes': '', 'validade_ate': ''}
        data.update(extra)
        return self.client.post(reverse('criar_orcamento'), data)

    def _rejeitado(self, resposta, nome, limite_s=None, inicio=None):
        self.assertNotEqual(resposta.status_code, 500, nome)
        self.assertEqual(resposta.status_code, 200, nome)
        self.assertTrue(resposta.context['erro'], nome)
        self.assertEqual(Orcamento.objects.count(), 0, nome)
        if limite_s is not None:
            gasto = _time_robustez.monotonic() - inicio
            self.assertLess(gasto, limite_s, f"{nome}: demorou {gasto:.2f}s")

    def _aquecer(self):
        # A primeira requisição compila templates e importa módulos; não faz parte do que se mede.
        r = self._post([self._item(quantidade=0)])
        self.assertEqual(r.status_code, 200)

    def test_quantidade_com_expoente_gigante_e_rejeitada_rapido(self):
        self._aquecer()
        for qtd in ['1e1000000', '1e999999999', '1E999999999999', '9e99999', '1e30']:
            inicio = _time_robustez.monotonic()
            r = self._post([self._item(quantidade=qtd)])
            self._rejeitado(r, f"quantidade {qtd}", 2.0, inicio)

    def test_quantidade_acima_do_limite_e_nao_inteira_rejeitadas(self):
        for qtd in [1000001, '1000001', '1e7', '0', '-1', '1.5', '1e-7', 'Infinity', 'NaN', '', None, 'x' * 60]:
            r = self._post([self._item(quantidade=qtd)])
            self._rejeitado(r, f"quantidade {qtd!r}")

    def test_edicao_tambem_rejeita_quantidade_gigante(self):
        r = self._post([self._item(quantidade=2, preco_unitario='5.00')])
        self.assertEqual(r.status_code, 302)
        orc = Orcamento.objects.get()
        self._aquecer()
        inicio = _time_robustez.monotonic()
        r = self.client.post(reverse('editar_orcamento', args=[orc.pk]), {
            'itens_json': json.dumps([self._item(quantidade='1e1000000')]),
            'desconto': '0', 'valor_adicional': '0', 'cliente_id': '',
            'cliente_nome_avulso': 'Joao', 'observacoes': '', 'validade_ate': ''})
        self.assertLess(_time_robustez.monotonic() - inicio, 2.0)
        self.assertEqual(r.status_code, 200)
        orc.refresh_from_db()
        self.assertEqual(orc.valor_total, Decimal('10.00'))
        self.assertEqual(orc.itens.count(), 1)

    def test_preco_desconto_e_acrescimo_exponenciais_viram_erro_amigavel(self):
        r = self._post([self._item(preco_unitario='1e30')])
        self._rejeitado(r, 'preco 1e30')
        r = self._post([self._item(preco_unitario='5.00')], desconto='1e30')
        self._rejeitado(r, 'desconto 1e30')
        r = self._post([self._item(preco_unitario='5.00')], valor_adicional='1e30')
        self._rejeitado(r, 'acrescimo 1e30')
        for valor in ['1e999999999', '-1e30', '1' * 60, '9' * 29]:
            r = self._post([self._item(preco_unitario=valor)])
            self._rejeitado(r, f"preco {valor[:20]}")
            r = self._post([self._item(preco_unitario='5.00')], desconto=valor)
            self._rejeitado(r, f"desconto {valor[:20]}")
            r = self._post([self._item(preco_unitario='5.00')], valor_adicional=valor)
            self._rejeitado(r, f"acrescimo {valor[:20]}")

    def test_estouro_de_max_digits_em_subtotal_e_desconto(self):
        item = self._item(preco_unitario='99999999.99')
        r = self._post([item, dict(item), dict(item)], desconto='299999999.97')
        self._rejeitado(r, 'subtotal 3x limite com desconto igual')
        r = self._post([item, dict(item)])
        self._rejeitado(r, 'subtotal acima do limite sem desconto')
        r = self._post([item], valor_adicional='0.01')
        self._rejeitado(r, 'total acima do limite por acrescimo')

    def test_produto_id_malformado_nunca_gera_500(self):
        valores = [
            float('inf'), float('-inf'), float('nan'), -1, 0, 10 ** 30, 10 ** 19, True, False, 1.5,
            '1e5', '²', '', '  ', None, [1], {'a': 1}, '9' * 5000, '-1', '0x10', '1.0',
        ]
        for valor in valores:
            r = self._post([self._item(produto_id=valor)])
            self._rejeitado(r, f"produto_id {str(valor)[:30]}")

    def test_produto_id_gigante_em_json_cru_nao_gera_500(self):
        cru = '[{"produto_id": ' + ('9' * 5000) + ', "quantidade": 1, "preco_unitario": "1.00"}]'
        r = self.client.post(reverse('criar_orcamento'), {
            'itens_json': cru, 'desconto': '0', 'valor_adicional': '0', 'cliente_id': '',
            'cliente_nome_avulso': 'Joao', 'observacoes': '', 'validade_ate': ''})
        self._rejeitado(r, 'produto_id com 5000 digitos em JSON cru')

    def test_formas_validas_de_produto_id_continuam_aceitas(self):
        for valor in [self.p1.id, str(self.p1.id), float(self.p1.id), f" {self.p1.id} "]:
            Orcamento.objects.all().delete()
            r = self._post([self._item(produto_id=valor)])
            self.assertEqual(r.status_code, 302, repr(valor))
            self.assertEqual(Orcamento.objects.count(), 1)

    def test_valores_validos_proximos_do_limite_continuam_aceitos(self):
        r = self._post([self._item(preco_unitario='99999999.99')])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Orcamento.objects.get().valor_total, self.LIMITE)
        Orcamento.objects.all().delete()
        # quantidade no limite (1.000.000) x 99,99 = 99.990.000,00
        r = self._post([self._item(quantidade=1000000, preco_unitario='99.99')])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Orcamento.objects.get().valor_total, Decimal('99990000.00'))
        Orcamento.objects.all().delete()
        # desconto igual ao subtotal e acrescimo que fecha exatamente no limite
        r = self._post([self._item(preco_unitario='99999999.98')], desconto='99999999.98', valor_adicional='99999999.99')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Orcamento.objects.get().valor_total, self.LIMITE)
        Orcamento.objects.all().delete()
        # quantidade com virgula e notacao decimal inteira continuam valendo
        r = self._post([self._item(quantidade='3,0', preco_unitario='2,50')])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Orcamento.objects.get().valor_total, Decimal('7.50'))


# ===========================================================================
# ORÇAMENTOS: REGRAS DE NEGÓCIO (reabrir ao cancelar venda, permissões, renovar)
# ===========================================================================
from django.contrib.messages import get_messages as _get_messages_regras


class OrcamentoRegrasNegocioTests(TestCase):
    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp A')
        self.dono = User.objects.create_user('a.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.dono, empresa=self.emp, e_dono=True)
        self.func = User.objects.create_user('a.func', password='SenhaForte123!')
        UserProfile.objects.create(user=self.func, empresa=self.emp, e_dono=False)
        self.func2 = User.objects.create_user('a.func2', password='SenhaForte123!')
        UserProfile.objects.create(user=self.func2, empresa=self.emp, e_dono=False)
        self.super = User.objects.create_user('a.super', password='SenhaForte123!', is_superuser=True)
        UserProfile.objects.create(user=self.super, empresa=self.emp, e_dono=False)
        self.p1 = Produto.objects.create(empresa=self.emp, nome='Parafuso', disponivel_venda=True, preco_venda=Decimal('2.50'))
        self.p2 = Produto.objects.create(empresa=self.emp, nome='Tinta', disponivel_venda=True, preco_venda=Decimal('30.00'))
        self.l1 = Lote.objects.create(produto=self.p1, numero_lote='L1', preco_compra=1, quantidade_inicial=10, quantidade_atual=10)
        self.l2 = Lote.objects.create(produto=self.p2, numero_lote='L2', preco_compra=10, quantidade_inicial=5, quantidade_atual=5)
        self.cli = Cliente.objects.create(empresa=self.emp, nome='Maria Cliente')
        self.emp_b = Empresa.objects.create(nome='Emp B')
        self.user_b = User.objects.create_user('b.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user_b, empresa=self.emp_b, e_dono=True)
        self.client.force_login(self.dono)

    # -------- helpers
    def _orc(self, usuario=None, status='ABERTO', validade=None):
        extra = {}
        if validade is not None:
            extra['validade_ate'] = validade
        o = Orcamento.objects.create(empresa=self.emp, usuario=usuario or self.dono, cliente=self.cli,
                                     desconto=Decimal('5.00'), valor_adicional=Decimal('3.00'),
                                     descricao_adicional='Frete', status=status, **extra)
        ItemOrcamento.objects.create(orcamento=o, produto=self.p1, nome_produto='Parafuso', quantidade=4,
                                     preco_unitario=Decimal('2.50'), subtotal=Decimal('10.00'))
        ItemOrcamento.objects.create(orcamento=o, produto=self.p2, nome_produto='Tinta', quantidade=1,
                                     preco_unitario=Decimal('30.00'), subtotal=Decimal('30.00'))
        o.recalcular_totais()
        return o

    def _itens_ok(self):
        return [{'produto_id': self.p1.id, 'quantidade': 4, 'preco_unitario': 2.5, 'lote_id': None},
                {'produto_id': self.p2.id, 'quantidade': 1, 'preco_unitario': 30.0, 'lote_id': None}]

    def _post_venda(self, orc_id=None):
        data = {'itens_json': json.dumps(self._itens_ok()), 'forma_pagamento': 'DINHEIRO', 'desconto': '5.00',
                'valor_adicional': '3.00', 'descricao_adicional': 'Frete', 'cliente_id': str(self.cli.id),
                'observacoes': 'Origem'}
        if orc_id is not None:
            data['orcamento_id'] = str(orc_id)
        return self.client.post(reverse('registrar_venda'), data)

    def _converter(self, orc):
        r = self._post_venda(orc.pk)
        self.assertEqual(r.status_code, 302, getattr(r, 'context', None) and r.context.get('error_message'))
        orc.refresh_from_db()
        return orc.venda

    def _saldos(self):
        self.l1.refresh_from_db()
        self.l2.refresh_from_db()
        return self.l1.quantidade_atual, self.l2.quantidade_atual

    def _cancelar_venda(self, venda):
        return self.client.post(reverse('cancelar_venda', args=[venda.pk]))

    def _msgs(self, resp):
        return [str(m) for m in _get_messages_regras(resp.wsgi_request)]

    def _post_editar(self, orc, nome_avulso='Editado'):
        return self.client.post(reverse('editar_orcamento', args=[orc.pk]), {
            'itens_json': json.dumps([{'produto_id': self.p1.id, 'quantidade': 7, 'preco_unitario': '2.50'}]),
            'desconto': '0', 'valor_adicional': '0', 'cliente_id': '',
            'cliente_nome_avulso': nome_avulso, 'observacoes': '', 'validade_ate': ''})

    # ======================= (a) cancelar venda reabre o orçamento =======================
    def test_cancelar_venda_reabre_orcamento_e_permite_reconverter(self):
        o = self._orc()
        venda = self._converter(o)
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(self._saldos(), (6, 4))

        r = self._cancelar_venda(venda)
        self.assertEqual(r.status_code, 302)
        venda.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual(venda.status, 'CANCELADA')
        self.assertEqual(o.status, 'ABERTO')
        self.assertIsNone(o.venda)
        self.assertEqual(self._saldos(), (10, 5))
        self.assertTrue(any('reaberto' in m for m in self._msgs(r)))

        # Reconverte: baixa o estoque uma única vez e vincula a nova venda.
        venda2 = self._converter(o)
        self.assertNotEqual(venda2.pk, venda.pk)
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(self._saldos(), (6, 4))
        self.assertEqual(Venda.objects.filter(status='CONCLUIDA').count(), 1)

    def test_cancelar_de_novo_a_venda_antiga_nao_reabre_o_orcamento_reconvertido(self):
        o = self._orc()
        venda = self._converter(o)
        self._cancelar_venda(venda)
        venda2 = self._converter(o)
        self.assertEqual(self._saldos(), (6, 4))

        r = self._cancelar_venda(venda)   # já cancelada: não pode mexer em nada
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(o.venda_id, venda2.pk)
        self.assertEqual(self._saldos(), (6, 4))

    def test_venda_comum_cancelada_continua_igual_e_nao_afeta_outros_orcamentos(self):
        outro = self._orc()   # orçamento aberto sem relação com a venda
        r = self._post_venda()   # venda comum, sem orcamento_id
        self.assertEqual(r.status_code, 302)
        venda = Venda.objects.get()
        self.assertEqual(self._saldos(), (6, 4))

        r = self._cancelar_venda(venda)
        self.assertEqual(r.status_code, 302)
        venda.refresh_from_db()
        self.assertEqual(venda.status, 'CANCELADA')
        self.assertEqual(self._saldos(), (10, 5))
        outro.refresh_from_db()
        self.assertEqual(outro.status, 'ABERTO')
        self.assertFalse(any('reaberto' in m for m in self._msgs(r)))

    def test_cancelamento_bloqueado_por_adiantamento_nao_reabre(self):
        o = self._orc()
        venda = self._converter(o)
        PagamentoVenda.objects.create(empresa=self.emp, venda=venda, tipo='ADIANTAMENTO',
                                      forma_pagamento='PIX', valor=Decimal('10.00'), usuario=self.dono)
        r = self._cancelar_venda(venda)
        self.assertEqual(r.status_code, 302)
        venda.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual(venda.status, 'CONCLUIDA')
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(o.venda_id, venda.pk)
        self.assertEqual(self._saldos(), (6, 4))

    def test_cancelamento_por_nao_dono_nao_reabre(self):
        o = self._orc()
        venda = self._converter(o)
        self.client.force_login(self.func)
        r = self._cancelar_venda(venda)
        self.assertEqual(r.status_code, 302)
        venda.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual(venda.status, 'CONCLUIDA')
        self.assertEqual(o.status, 'CONVERTIDO')

    def test_cancelar_venda_de_outra_empresa_nao_afeta_orcamento(self):
        o = self._orc()
        venda = self._converter(o)
        self.client.force_login(self.user_b)
        r = self._cancelar_venda(venda)
        self.assertEqual(r.status_code, 404)
        venda.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual(venda.status, 'CONCLUIDA')
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(o.venda_id, venda.pk)
        self.assertEqual(self._saldos(), (6, 4))

    # ======================= (b) permissões de editar e converter =======================
    def test_funcionario_nao_criador_nao_edita(self):
        o = self._orc(usuario=self.dono)
        itens_antes = list(o.itens.values_list('quantidade', flat=True))
        self.client.force_login(self.func)

        r = self.client.get(reverse('editar_orcamento', args=[o.pk]))
        self.assertRedirects(r, reverse('detalhe_orcamento', args=[o.pk]), fetch_redirect_response=False)
        self.assertTrue(any('administrador' in m for m in self._msgs(r)))

        r = self._post_editar(o)
        self.assertRedirects(r, reverse('detalhe_orcamento', args=[o.pk]), fetch_redirect_response=False)
        o.refresh_from_db()
        self.assertEqual(list(o.itens.values_list('quantidade', flat=True)), itens_antes)
        self.assertEqual(o.cliente_id, self.cli.id)

    def test_funcionario_nao_criador_nao_converte(self):
        o = self._orc(usuario=self.dono)
        self.client.force_login(self.func)

        # GET do PDV: não pré-carrega e avisa.
        r = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}')
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context['preload_orcamento'])
        self.assertTrue(any('permissão' in m for m in self._msgs(r)))

        # POST direto com orcamento_id: nada é gravado nem baixado.
        r = self._post_venda(o.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Venda.objects.count(), 0)
        self.assertEqual(SaidaEstoque.objects.count(), 0)
        self.assertEqual(self._saldos(), (10, 5))
        o.refresh_from_db()
        self.assertEqual(o.status, 'ABERTO')
        self.assertIsNone(o.venda)

    def test_criador_funcionario_edita_e_converte_o_proprio(self):
        o = self._orc(usuario=self.func)
        self.client.force_login(self.func)

        r = self._post_editar(o, nome_avulso='Feito pelo criador')
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.cliente_nome_avulso, 'Feito pelo criador')
        self.assertEqual(o.itens.count(), 1)

        r = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}')
        self.assertIsNotNone(r.context['preload_orcamento'])

        o2 = self._orc(usuario=self.func)
        venda = self._converter(o2)
        self.assertEqual(o2.status, 'CONVERTIDO')
        self.assertEqual(venda.empresa_id, self.emp.id)

    def test_dono_edita_e_converte_orcamento_de_funcionario(self):
        o = self._orc(usuario=self.func)
        r = self._post_editar(o, nome_avulso='Ajustado pelo dono')
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.cliente_nome_avulso, 'Ajustado pelo dono')

        o2 = self._orc(usuario=self.func)
        self._converter(o2)
        self.assertEqual(o2.status, 'CONVERTIDO')

    def test_superusuario_edita_e_converte_orcamento_de_outro(self):
        o = self._orc(usuario=self.func)
        self.client.force_login(self.super)
        r = self._post_editar(o, nome_avulso='Suporte')
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.cliente_nome_avulso, 'Suporte')

        o2 = self._orc(usuario=self.func)
        self._converter(o2)
        self.assertEqual(o2.status, 'CONVERTIDO')

    def test_detalhe_esconde_acoes_de_quem_nao_pode_gerir(self):
        o = self._orc(usuario=self.dono, validade=timezone.localdate() - timedelta(days=2))
        url_editar = reverse('editar_orcamento', args=[o.pk])
        url_converter = reverse('registrar_venda') + f'?orcamento={o.pk}'
        url_renovar = reverse('renovar_orcamento', args=[o.pk])

        self.client.force_login(self.func)
        r = self.client.get(reverse('detalhe_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, url_converter)
        self.assertNotContains(r, url_renovar)
        self.assertNotContains(r, url_editar)

        self.client.force_login(self.dono)
        r = self.client.get(reverse('detalhe_orcamento', args=[o.pk]))
        self.assertContains(r, url_converter)
        self.assertContains(r, url_renovar)

        # Orçamento válido: o dono vê Editar e não vê o formulário de renovação.
        valido = self._orc(usuario=self.dono)
        r = self.client.get(reverse('detalhe_orcamento', args=[valido.pk]))
        self.assertContains(r, reverse('editar_orcamento', args=[valido.pk]))
        self.assertNotContains(r, reverse('renovar_orcamento', args=[valido.pk]))

    # ======================= (c) renovar validade =======================
    def _renovar(self, orc, validade=None):
        data = {} if validade is None else {'validade_ate': validade}
        return self.client.post(reverse('renovar_orcamento', args=[orc.pk]), data)

    def test_renovar_com_data_valida_libera_edicao(self):
        hoje = timezone.localdate()
        o = self._orc(validade=hoje - timedelta(days=3))
        self.assertTrue(o.esta_expirado)
        self.assertFalse(o.pode_editar)

        nova = hoje + timedelta(days=10)
        r = self._renovar(o, nova.isoformat())
        self.assertRedirects(r, reverse('detalhe_orcamento', args=[o.pk]), fetch_redirect_response=False)
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, nova)
        self.assertEqual(o.status, 'ABERTO')
        self.assertFalse(o.esta_expirado)
        self.assertTrue(o.pode_editar)

        r = self._post_editar(o, nome_avulso='Depois de renovar')
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.cliente_nome_avulso, 'Depois de renovar')

    def test_renovar_vazio_define_sete_dias(self):
        hoje = timezone.localdate()
        o = self._orc(validade=hoje - timedelta(days=1))
        self._renovar(o, '')
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, hoje + timedelta(days=7))
        o2 = self._orc(validade=hoje - timedelta(days=1))
        self._renovar(o2)   # sem o campo
        o2.refresh_from_db()
        self.assertEqual(o2.validade_ate, hoje + timedelta(days=7))

    def test_renovar_rejeita_data_passada_invalida_e_longe_demais(self):
        hoje = timezone.localdate()
        antiga = hoje - timedelta(days=5)
        o = self._orc(validade=antiga)
        casos = [(hoje - timedelta(days=1)).isoformat(),
                 (hoje + timedelta(days=366)).isoformat(),
                 'abc', '31/12/2030', '2026-13-45', '9' * 40]
        for valor in casos:
            r = self._renovar(o, valor)
            self.assertEqual(r.status_code, 302, valor)
            o.refresh_from_db()
            self.assertEqual(o.validade_ate, antiga, valor)
            self.assertTrue(any(m for m in self._msgs(r)), valor)

    def test_renovar_aceita_hoje_e_o_limite_de_365_dias(self):
        hoje = timezone.localdate()
        o = self._orc(validade=hoje - timedelta(days=2))
        self._renovar(o, hoje.isoformat())
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, hoje)
        self._renovar(o, (hoje + timedelta(days=365)).isoformat())
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, hoje + timedelta(days=365))

    def test_renovar_get_retorna_405(self):
        o = self._orc(validade=timezone.localdate() - timedelta(days=2))
        r = self.client.get(reverse('renovar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 405)

    def test_renovar_outra_empresa_retorna_404(self):
        antiga = timezone.localdate() - timedelta(days=2)
        o = self._orc(validade=antiga)
        self.client.force_login(self.user_b)
        r = self._renovar(o, (timezone.localdate() + timedelta(days=5)).isoformat())
        self.assertEqual(r.status_code, 404)
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, antiga)

    def test_renovar_sem_permissao_nao_tem_efeito(self):
        antiga = timezone.localdate() - timedelta(days=2)
        o = self._orc(usuario=self.dono, validade=antiga)
        self.client.force_login(self.func)
        r = self._renovar(o, (timezone.localdate() + timedelta(days=5)).isoformat())
        self.assertRedirects(r, reverse('detalhe_orcamento', args=[o.pk]), fetch_redirect_response=False)
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, antiga)

    def test_renovar_criador_funcionario_consegue(self):
        hoje = timezone.localdate()
        o = self._orc(usuario=self.func, validade=hoje - timedelta(days=2))
        self.client.force_login(self.func)
        self._renovar(o, (hoje + timedelta(days=5)).isoformat())
        o.refresh_from_db()
        self.assertEqual(o.validade_ate, hoje + timedelta(days=5))

    def test_renovar_convertido_ou_cancelado_nao_tem_efeito(self):
        antiga = timezone.localdate() - timedelta(days=2)
        for status in ['CONVERTIDO', 'CANCELADO']:
            o = self._orc(status=status, validade=antiga)
            r = self._renovar(o, (timezone.localdate() + timedelta(days=5)).isoformat())
            self.assertEqual(r.status_code, 302, status)
            o.refresh_from_db()
            self.assertEqual(o.validade_ate, antiga, status)
            self.assertEqual(o.status, status)

    def test_renovar_anonimo_vai_para_login(self):
        o = self._orc(validade=timezone.localdate() - timedelta(days=2))
        self.client.logout()
        r = self._renovar(o, '')
        self.assertEqual(r.status_code, 302)
        self.assertIn('login', r['Location'])
        o.refresh_from_db()
        self.assertLess(o.validade_ate, timezone.localdate())

class OrcamentoPrecoQuebradoETodosProdutosTests(TestCase):
    """Fase 7A: o orçamento oferece todos os produtos ativos e aceita preço unitário com 4 casas."""

    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp A')
        self.dono = User.objects.create_user('a.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=self.dono, empresa=self.emp, e_dono=True)
        # Caso real: produto de estoque ativo, NÃO marcado para venda e sem preço de tabela.
        self.insumo = Produto.objects.create(empresa=self.emp, nome='Placa de Video', disponivel_venda=False)
        self.vendavel = Produto.objects.create(empresa=self.emp, nome='Camiseta', disponivel_venda=True,
                                               preco_venda=Decimal('12.50'))
        self.inativo = Produto.objects.create(empresa=self.emp, nome='Antigo', ativo=False)
        self.lote = Lote.objects.create(produto=self.insumo, numero_lote='L1', preco_compra=1,
                                        quantidade_inicial=200, quantidade_atual=200)
        self.emp_b = Empresa.objects.create(nome='Emp B')
        self.prod_b = Produto.objects.create(empresa=self.emp_b, nome='Alheio B')
        self.client.force_login(self.dono)

    # -------- helpers
    def _post(self, itens, url=None, **extra):
        data = {'itens_json': json.dumps(itens), 'desconto': '0', 'valor_adicional': '0',
                'cliente_id': '', 'cliente_nome_avulso': 'Joao', 'observacoes': '', 'validade_ate': ''}
        data.update(extra)
        return self.client.post(url or reverse('criar_orcamento'), data)

    def _item(self, preco, qtd=120, produto=None):
        return {'produto_id': (produto or self.insumo).id, 'quantidade': qtd, 'preco_unitario': preco}

    def _criar_41(self):
        r = self._post([self._item('41.3333')])
        self.assertEqual(r.status_code, 302, getattr(r, 'context', None) and r.context.get('erro'))
        return Orcamento.objects.latest('pk')

    # -------- item 1: todos os produtos ativos
    def test_formulario_lista_todos_os_produtos_ativos(self):
        r = self.client.get(reverse('criar_orcamento'))
        self.assertEqual(r.status_code, 200)
        lista = r.context['produtos_json']
        ids = [p['id'] for p in lista]
        self.assertIn(self.insumo.id, ids)           # não marcado para venda: aparece
        self.assertIn(self.vendavel.id, ids)
        self.assertNotIn(self.inativo.id, ids)       # inativo: não
        self.assertNotIn(self.prod_b.id, ids)        # outra empresa: não
        self.assertEqual(ids[0], self.vendavel.id)   # marcados para venda vêm primeiro
        por_id = {p['id']: p for p in lista}
        self.assertTrue(por_id[self.vendavel.id]['para_venda'])
        self.assertFalse(por_id[self.insumo.id]['para_venda'])
        self.assertEqual(por_id[self.insumo.id]['preco_venda'], '0.00')

    def test_criar_com_produto_nao_marcado_para_venda_e_preco_zero(self):
        r = self._post([self._item('0', qtd=2)])
        self.assertEqual(r.status_code, 302)
        o = Orcamento.objects.latest('pk')
        it = o.itens.get()
        self.assertEqual(it.produto_id, self.insumo.id)
        self.assertEqual(it.preco_unitario, Decimal('0'))
        self.assertEqual(o.valor_total, Decimal('0.00'))

    def test_produto_inativo_continua_rejeitado_no_servidor(self):
        antes = Orcamento.objects.count()
        r = self._post([self._item('5', produto=self.inativo)])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Orcamento.objects.count(), antes)

    def test_produto_de_outra_empresa_continua_rejeitado(self):
        antes = Orcamento.objects.count()
        r = self._post([self._item('5', produto=self.prod_b)])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Orcamento.objects.count(), antes)

    # -------- item 2: preço com 4 casas
    def test_preco_quebrado_41_3333_vezes_120_da_4960(self):
        o = self._criar_41()
        it = o.itens.get()
        self.assertEqual(it.preco_unitario, Decimal('41.3333'))
        self.assertEqual(it.subtotal, Decimal('4960.00'))
        self.assertEqual(o.valor_subtotal, Decimal('4960.00'))
        self.assertEqual(o.valor_total, Decimal('4960.00'))

    def test_preco_com_virgula_e_arredondamento_a_4_casas(self):
        casos = {'41,33335': Decimal('41.3334'), '41.33334999': Decimal('41.3333'),
                 '41,3333': Decimal('41.3333'), '2.5': Decimal('2.5000')}
        for texto, esperado in casos.items():
            r = self._post([self._item(texto, qtd=1)])
            self.assertEqual(r.status_code, 302, texto)
            self.assertEqual(Orcamento.objects.latest('pk').itens.get().preco_unitario, esperado, texto)

    def test_editar_mantem_preco_quebrado_e_recalcula(self):
        o = self._criar_41()
        r = self._post([self._item('41.3333', qtd=60)], url=reverse('editar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        it = o.itens.get()
        self.assertEqual(it.preco_unitario, Decimal('41.3333'))
        self.assertEqual(it.subtotal, Decimal('2480.00'))    # 60 x 41,3333 = 2479,998
        self.assertEqual(o.valor_total, Decimal('2480.00'))

    def test_formulario_de_edicao_recebe_preco_com_4_casas(self):
        o = self._criar_41()
        r = self.client.get(reverse('editar_orcamento', args=[o.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context['estado_json']['itens'][0]['preco_unitario'], '41.3333')
        self.assertIn('step="0.0001"', r.content.decode())

    def test_detalhe_e_impressao_mostram_4_casas_e_total(self):
        o = self._criar_41()
        for nome in ('detalhe_orcamento', 'imprimir_orcamento'):
            html = self.client.get(reverse(nome, args=[o.pk])).content.decode()
            self.assertIn('41,3333', html, nome)
            self.assertIn('4.960,00', html, nome)

    def test_preco_com_2_casas_continua_exibido_com_2(self):
        r = self._post([self._item('2.50', qtd=4, produto=self.vendavel)])
        o = Orcamento.objects.latest('pk')
        html = self.client.get(reverse('detalhe_orcamento', args=[o.pk])).content.decode()
        self.assertIn('R$ 2,50', html)
        self.assertNotIn('2,5000', html)

    def test_filtro_preco4(self):
        from estoque.templatetags.orcamento_extras import preco4
        self.assertEqual(preco4(Decimal('2.5000')), '2,50')
        self.assertEqual(preco4(Decimal('41.3333')), '41,3333')
        self.assertEqual(preco4(Decimal('41.3300')), '41,33')
        self.assertEqual(preco4(Decimal('41.3330')), '41,333')
        self.assertEqual(preco4(Decimal('1234.5')), '1.234,50')
        self.assertEqual(preco4(None), '')

    def test_precos_absurdos_e_demais_protecoes_continuam_rejeitando(self):
        import time
        antes = Orcamento.objects.count()
        ruins = ['1e30', '1e999999999', 'NaN', 'Infinity', '-1', '9' * 60, '99999999.9999', 'abc']
        for preco in ruins:
            t0 = time.monotonic()
            r = self._post([self._item(preco, qtd=1)])
            self.assertLess(time.monotonic() - t0, 5, preco)
            self.assertEqual(r.status_code, 200, preco)
            self.assertEqual(Orcamento.objects.count(), antes, preco)
        # quantidade com expoente gigante segue rejeitada sem travar
        t0 = time.monotonic()
        r = self._post([self._item('1', qtd='1e1000000')])
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Orcamento.objects.count(), antes)

    def test_limite_exato_de_preco_continua_aceito(self):
        r = self._post([self._item('99999999.99', qtd=1)])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Orcamento.objects.latest('pk').valor_total, Decimal('99999999.99'))

    def test_modelo_preserva_dado_antigo_de_2_casas(self):
        o = Orcamento.objects.create(empresa=self.emp, usuario=self.dono)
        ItemOrcamento.objects.create(orcamento=o, produto=self.vendavel, quantidade=4,
                                     preco_unitario=Decimal('2.50'), subtotal=Decimal('10.00'))
        it = ItemOrcamento.objects.get(orcamento=o)
        self.assertEqual(it.preco_unitario, Decimal('2.5000'))
        self.assertEqual(o.recalcular_totais(), Decimal('10.00'))

    # -------- conversão no PDV
    def _orc_41(self, **extra):
        o = Orcamento.objects.create(empresa=self.emp, usuario=self.dono, **extra)
        ItemOrcamento.objects.create(orcamento=o, produto=self.insumo, nome_produto='Placa de Video',
                                     quantidade=120, preco_unitario=Decimal('41.3333'),
                                     subtotal=Decimal('4960.00'))
        o.recalcular_totais()
        return o

    def test_preload_carrega_produto_nao_marcado_para_venda_com_4_casas(self):
        o = self._orc_41()
        r = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}')
        self.assertEqual(r.status_code, 200)
        pre = r.context['preload_orcamento']
        self.assertEqual(len(pre['itens']), 1)
        self.assertEqual(pre['itens'][0]['produto_id'], self.insumo.id)
        self.assertEqual(pre['itens'][0]['preco_unitario'], 41.3333)
        html = r.content.decode()
        self.assertNotIn('não disponível para venda', html)
        self.assertIn('preco_exibicao', html)

    def test_preload_produto_inativo_continua_descartado(self):
        o = self._orc_41()
        self.insumo.ativo = False
        self.insumo.save()
        r = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}')
        self.assertIsNone(r.context['preload_orcamento'])
        self.assertIn('produto inativo', r.content.decode())

    def test_preload_nao_avisa_divergencia_quando_tabela_igual_a_2_casas(self):
        self.insumo.preco_venda = Decimal('41.33')
        self.insumo.save()
        o = self._orc_41()
        html = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}').content.decode()
        self.assertNotIn('o preço de tabela mudou', html)

    def test_conversao_gera_venda_de_4960_e_baixa_estoque_uma_vez(self):
        from estoque.models import Venda, ItemVenda
        o = self._orc_41()
        r = self.client.post(reverse('registrar_venda'), {
            'itens_json': json.dumps([{'produto_id': self.insumo.id, 'quantidade': 120,
                                       'preco_unitario': 41.3333, 'lote_id': None}]),
            'forma_pagamento': 'DINHEIRO', 'desconto': '0', 'valor_adicional': '0',
            'cliente_id': '', 'observacoes': 'Origem', 'orcamento_id': str(o.pk)})
        self.assertEqual(r.status_code, 302, getattr(r, 'context', None) and r.context.get('error_message'))
        venda = Venda.objects.latest('pk')
        self.assertEqual(venda.valor_total, Decimal('4960.00'))
        self.assertEqual(ItemVenda.objects.get(venda=venda).subtotal, Decimal('4960.00'))
        o.refresh_from_db()
        self.assertEqual(o.status, 'CONVERTIDO')
        self.assertEqual(o.venda_id, venda.pk)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 80)


class VendaArredondamentoPrecoQuebradoTests(TestCase):
    """Fase 10: PDV usa Decimal/ROUND_HALF_UP (igual ao orçamento) e guarda o preço unitário com 4 casas."""

    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp PDV10', status_assinatura='ATIVA',
                                          assinatura_fim=timezone.now() + timedelta(days=30))
        self.user = User.objects.create_user('pdv10', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user, empresa=self.emp, e_dono=True)
        self.prod = Produto.objects.create(empresa=self.emp, nome='Caixa', disponivel_venda=True,
                                           preco_venda=Decimal('1.00'))
        self.lote = Lote.objects.create(produto=self.prod, numero_lote='L1', preco_compra=Decimal('0.01'),
                                        quantidade_inicial=2000000, quantidade_atual=2000000, status='ATIVO')
        self.cliente = Cliente.objects.create(empresa=self.emp, nome='Cli', cpf_cnpj='1', telefone='1',
                                              limite_credito=Decimal('100000.00'))
        self.client.force_login(self.user)

    def _vender(self, itens, **extra):
        data = {'itens_json': json.dumps(itens), 'forma_pagamento': 'PIX', 'cliente_id': '',
                'desconto': '0', 'valor_adicional': '0'}
        data.update(extra)
        return self.client.post(reverse('registrar_venda'), data=data, HTTP_HOST='localhost')

    def _item(self, preco, qtd=1, **kw):
        d = {'produto_id': self.prod.id, 'quantidade': qtd, 'preco_unitario': preco}
        d.update(kw)
        return d

    def _saldo(self):
        self.lote.refresh_from_db()
        return self.lote.quantidade_atual

    def test_casos_de_meio_centavo_iguais_ao_orcamento(self):
        from .models import Orcamento
        casos = [('1.0050', 1, '1.01'), ('1.0050', 3, '3.02'), ('0.0125', 10, '0.13'), ('2.6750', 1, '2.68')]
        for preco, qtd, esperado in casos:
            r = self.client.post(reverse('criar_orcamento'), {
                'itens_json': json.dumps([self._item(preco, qtd)]), 'desconto': '0', 'valor_adicional': '0',
                'cliente_id': '', 'cliente_nome_avulso': 'J', 'observacoes': '', 'validade_ate': ''})
            self.assertEqual(r.status_code, 302, (preco, qtd))
            total_orc = Orcamento.objects.latest('pk').valor_total
            r = self._vender([self._item(preco, qtd)])
            self.assertEqual(r.status_code, 302, (preco, qtd))
            venda = Venda.objects.latest('pk')
            self.assertEqual(venda.valor_total, Decimal(esperado), (preco, qtd))
            self.assertEqual(venda.valor_total, total_orc, (preco, qtd))
            self.assertEqual(venda.itens.get().subtotal, Decimal(esperado))

    def test_preco_quebrado_41_3333_x120(self):
        r = self._vender([self._item('41.3333', 120)])
        self.assertEqual(r.status_code, 302)
        venda = Venda.objects.latest('pk')
        it = venda.itens.get()
        self.assertEqual(venda.valor_total, Decimal('4960.00'))
        self.assertEqual(venda.valor_subtotal, Decimal('4960.00'))
        self.assertEqual(it.subtotal, Decimal('4960.00'))
        it.refresh_from_db()
        self.assertEqual(it.preco_unitario, Decimal('41.3333'))
        self.assertEqual(SaidaEstoque.objects.get(codigo_grupo=venda.codigo_venda).valor_venda, Decimal('41.3333'))
        self.assertEqual(self._saldo(), 2000000 - 120)

    def test_preco_minusculo_vezes_um_milhao(self):
        r = self._vender([self._item('0.0001', 1000000)])
        self.assertEqual(r.status_code, 302)
        it = Venda.objects.latest('pk').itens.get()
        self.assertEqual(it.preco_unitario, Decimal('0.0001'))
        self.assertEqual(it.subtotal, Decimal('100.00'))

    def test_dois_lotes_somam_exatamente_o_subtotal_do_item(self):
        Lote.objects.filter(pk=self.lote.pk).update(quantidade_atual=1, quantidade_inicial=1)
        Lote.objects.create(produto=self.prod, numero_lote='L2', preco_compra=Decimal('0.01'),
                            quantidade_inicial=10, quantidade_atual=10, status='ATIVO')
        # 3 x 1,0050 = 3,015 -> 3,02 no item; partes: 1 x 1,0050 = 1,01 (half up) + resto 2,01
        r = self._vender([self._item('1.0050', 3)])
        self.assertEqual(r.status_code, 302)
        venda = Venda.objects.latest('pk')
        itens = list(venda.itens.order_by('pk'))
        self.assertEqual(len(itens), 2)
        self.assertEqual(sum(i.subtotal for i in itens), Decimal('3.02'))
        self.assertEqual(venda.valor_total, Decimal('3.02'))
        self.assertEqual(itens[-1].subtotal, Decimal('3.02') - itens[0].subtotal)
        for i in itens:
            self.assertEqual(i.preco_unitario, Decimal('1.0050'))

    def test_desconto_e_acrescimo_com_centavos(self):
        r = self._vender([self._item('10.00', 3)], desconto='5,55', valor_adicional='2.25')
        self.assertEqual(r.status_code, 302)
        v = Venda.objects.latest('pk')
        self.assertEqual(v.valor_subtotal, Decimal('30.00'))
        self.assertEqual(v.desconto, Decimal('5.55'))
        self.assertEqual(v.valor_adicional, Decimal('2.25'))
        self.assertEqual(v.valor_total, Decimal('26.70'))

    def test_desconto_maior_que_subtotal_zera_total(self):
        r = self._vender([self._item('10.00', 1)], desconto='50')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Venda.objects.latest('pk').valor_total, Decimal('0.00'))

    def test_precos_invalidos_nao_criam_venda_nem_mexem_no_estoque(self):
        for ruim in ['NaN', 'Infinity', '-Infinity', '-1', '-0.01', 'abc', '', None, '1e999999', 'sNaN']:
            r = self._vender([self._item(ruim, 1)])
            self.assertEqual(r.status_code, 200, repr(ruim))
            self.assertEqual(Venda.objects.count(), 0, repr(ruim))
            self.assertEqual(self._saldo(), 2000000, repr(ruim))
            self.assertEqual(SaidaEstoque.objects.count(), 0, repr(ruim))

    def test_venda_simples_2_casas_e_crediario_inalterados(self):
        r = self._vender([self._item('33.33', 3)], forma_pagamento='CREDIARIO', cliente_id=self.cliente.id,
                         num_parcelas='3', intervalo_dias='30')
        self.assertEqual(r.status_code, 302)
        v = Venda.objects.latest('pk')
        self.assertEqual(v.valor_total, Decimal('99.99'))
        parcelas = list(ContaReceber.objects.filter(venda=v).order_by('numero_parcela'))
        self.assertEqual(len(parcelas), 3)
        self.assertEqual(sum(Decimal(str(p.valor_parcela)) for p in parcelas), Decimal('99.99'))
        self.assertEqual(v.itens.get().preco_unitario, Decimal('33.3300'))
        self.assertEqual(self._saldo(), 2000000 - 3)

    def test_crediario_acima_do_limite_continua_bloqueado(self):
        self.cliente.limite_credito = Decimal('10.00')
        self.cliente.save()
        r = self._vender([self._item('20.00', 1)], forma_pagamento='CREDIARIO', cliente_id=self.cliente.id)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Venda.objects.count(), 0)

    def test_template_pdv_escapa_texto_do_carrinho(self):
        import os
        p = os.path.join(os.path.dirname(__file__), 'templates', 'estoque', 'form_venda.html')
        with open(p, encoding='utf-8') as f:
            html = f.read()
        self.assertIn('function escHtml', html)
        for campo in ('produto_nome', 'lote_texto'):
            self.assertIn('${escHtml(it.%s)}' % campo, html)
            self.assertNotIn('${it.%s}' % campo, html)
        self.assertNotIn('produto_nome: escHtml(', html)   # evita escape duplo no preload
        self.assertIn('calcSubtotal', html)

    def test_migration_0024_amplia_para_4_casas(self):
        for modelo, campo in ((ItemVenda, 'preco_unitario'), (SaidaEstoque, 'valor_venda')):
            f = modelo._meta.get_field(campo)
            self.assertEqual((f.max_digits, f.decimal_places), (14, 4))
