"""
Testes do desconto de negociação no crediário (adiantamento da venda e baixa de parcela).
Regras: só dono/superusuário concede; motivo obrigatório; vale também em pagamento parcial;
o desconto abate a dívida mas NÃO é dinheiro recebido (PagamentoCrediario só registra o recebido).
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Cliente, ConfiguracaoEmpresa, ContaReceber, Empresa, PagamentoCrediario,
    PagamentoVenda, UserProfile, Venda,
)

HOST = 'localhost'


def _cenario(testcase, valores_parcelas=(Decimal('1200.00'),)):
    testcase.empresa = Empresa.objects.create(
        nome='Loja Desconto', cnpj='11.222.333/0001-44', status_assinatura='ATIVA',
        assinatura_fim=timezone.now() + timedelta(days=60),
    )
    config, _ = ConfiguracaoEmpresa.objects.get_or_create(empresa=testcase.empresa)
    config.modulo_vendas_pdv = True
    config.modulo_clientes_crediario = True
    config.save()

    testcase.dono = User.objects.create_user(username='dono.desc', password='SenhaForte123!')
    UserProfile.objects.create(user=testcase.dono, empresa=testcase.empresa, e_dono=True)
    testcase.cobrador = User.objects.create_user(username='cobrador.desc', password='SenhaForte123!')
    UserProfile.objects.create(user=testcase.cobrador, empresa=testcase.empresa, e_dono=False)

    testcase.cliente = Cliente.objects.create(
        empresa=testcase.empresa, nome='Cliente Devedor', cpf_cnpj='123.456.789-00',
        limite_credito=Decimal('50000.00'), ativo=True,
    )
    total = sum(valores_parcelas, Decimal('0.00'))
    testcase.venda = Venda.objects.create(
        empresa=testcase.empresa, codigo_venda='VD-DESC-01', cliente=testcase.cliente,
        usuario=testcase.dono, valor_subtotal=total, valor_total=total,
        forma_pagamento='CREDIARIO', status='CONCLUIDA', status_pagamento='PENDENTE',
    )
    # Como o PDV: a venda a prazo nasce com um PagamentoVenda CREDIARIO (não conta como pago).
    PagamentoVenda.objects.create(
        empresa=testcase.empresa, venda=testcase.venda, tipo='ENTRADA',
        forma_pagamento='CREDIARIO', valor=total, usuario=testcase.dono,
    )
    hoje = timezone.now().date()
    testcase.parcelas = []
    for i, v in enumerate(valores_parcelas, start=1):
        testcase.parcelas.append(ContaReceber.objects.create(
            empresa=testcase.empresa, venda=testcase.venda, cliente=testcase.cliente,
            numero_parcela=i, total_parcelas=len(valores_parcelas), valor_parcela=v,
            valor_pago=Decimal('0.00'), data_vencimento=hoje + timedelta(days=30 * i),
            status='PENDENTE',
        ))


def _msgs(resp):
    return [str(m) for m in get_messages(resp.wsgi_request)]


class DescontoAdiantamentoTests(TestCase):
    def setUp(self):
        _cenario(self)
        self.url = reverse('registrar_adiantamento_venda', args=[self.venda.pk])

    def _post(self, user, **dados):
        self.client.force_login(user)
        base = {'modo_pagamento': 'SIMPLES', 'forma_pagamento': 'PIX'}
        base.update(dados)
        return self.client.post(self.url, base, HTTP_HOST=HOST)

    def test_quitar_1200_com_desconto_de_100_recebendo_1100(self):
        resp = self._post(self.dono, valor='1100.00', desconto_negociacao='100.00',
                          motivo_desconto='Quitação negociada')
        self.assertEqual(resp.status_code, 302)

        p = self.parcelas[0]
        p.refresh_from_db()
        self.assertEqual(p.status, 'PAGO')
        self.assertEqual(p.valor_pago, Decimal('1100.00'))
        self.assertEqual(p.valor_parcela, Decimal('1100.00'))
        self.assertEqual(p.desconto_concedido, Decimal('100.00'))
        self.assertEqual(p.saldo_restante, 0)

        self.venda.refresh_from_db()
        self.assertEqual(self.venda.status_pagamento, 'PAGO')
        self.assertEqual(self.venda.saldo_restante, Decimal('0.00'))
        self.assertEqual(self.venda.total_desconto_negociacao, Decimal('100.00'))

        # Só os 1100 entram como dinheiro recebido
        recebido = sum(x.valor_recebido for x in PagamentoCrediario.objects.filter(empresa=self.empresa))
        self.assertEqual(recebido, Decimal('1100.00'))
        desc = PagamentoVenda.objects.get(venda=self.venda, tipo='DESCONTO')
        self.assertEqual(desc.valor, Decimal('100.00'))
        self.assertIn('Quitação negociada', desc.observacoes)
        self.assertEqual(desc.usuario, self.dono)

    def test_desconto_parcial_sem_quitar(self):
        # Desconto de 200 + recebe 300 de uma dívida de 1200: sobram 700.
        resp = self._post(self.dono, valor='300.00', desconto_negociacao='200.00',
                          motivo_desconto='Cliente pagou adiantado')
        self.assertEqual(resp.status_code, 302)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.saldo_restante, Decimal('700.00'))
        self.assertEqual(self.venda.status_pagamento, 'PARCIAL')
        p = self.parcelas[0]
        p.refresh_from_db()
        self.assertEqual(p.status, 'PENDENTE')
        self.assertEqual(p.valor_parcela, Decimal('1000.00'))
        self.assertEqual(p.valor_pago, Decimal('300.00'))
        self.assertEqual(p.saldo_restante, 700)

    def test_so_desconto_sem_dinheiro(self):
        resp = self._post(self.dono, valor='0', desconto_negociacao='1200.00', motivo_desconto='Perdão da dívida')
        self.assertEqual(resp.status_code, 302)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.saldo_restante, Decimal('0.00'))
        self.assertEqual(self.venda.status_pagamento, 'PAGO')
        self.assertFalse(PagamentoCrediario.objects.filter(empresa=self.empresa).exists())
        self.assertFalse(PagamentoVenda.objects.filter(venda=self.venda, tipo='ADIANTAMENTO').exists())

    def test_cobrador_nao_dono_nao_concede_desconto(self):
        resp = self._post(self.cobrador, valor='1100.00', desconto_negociacao='100.00', motivo_desconto='x')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(any('proprietário' in m for m in _msgs(resp)))
        self.assertFalse(PagamentoVenda.objects.filter(venda=self.venda).exclude(tipo='ENTRADA').exists())
        self.parcelas[0].refresh_from_db()
        self.assertEqual(self.parcelas[0].valor_pago, Decimal('0.00'))
        self.assertEqual(self.parcelas[0].valor_parcela, Decimal('1200.00'))

    def test_cobrador_sem_desconto_continua_recebendo_normalmente(self):
        resp = self._post(self.cobrador, valor='400.00')
        self.assertEqual(resp.status_code, 302)
        self.parcelas[0].refresh_from_db()
        self.assertEqual(self.parcelas[0].valor_pago, Decimal('400.00'))
        self.assertEqual(self.parcelas[0].desconto_concedido, Decimal('0.00'))

    def test_superusuario_pode_conceder(self):
        admin = User.objects.create_superuser(username='root.desc', password='SenhaForte123!', email='r@x.com')
        UserProfile.objects.create(user=admin, empresa=self.empresa, e_dono=False)
        resp = self._post(admin, valor='1100.00', desconto_negociacao='100.00', motivo_desconto='ok')
        self.assertEqual(resp.status_code, 302)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.saldo_restante, Decimal('0.00'))

    def test_motivo_obrigatorio(self):
        resp = self._post(self.dono, valor='1100.00', desconto_negociacao='100.00', motivo_desconto='   ')
        self.assertTrue(any('motivo' in m.lower() for m in _msgs(resp)))
        self.parcelas[0].refresh_from_db()
        self.assertEqual(self.parcelas[0].valor_pago, Decimal('0.00'))
        self.assertFalse(PagamentoVenda.objects.filter(venda=self.venda, tipo='DESCONTO').exists())

    def test_recebido_mais_desconto_nao_pode_exceder_o_saldo(self):
        resp = self._post(self.dono, valor='1200.00', desconto_negociacao='100.00', motivo_desconto='x')
        self.assertTrue(any('excede' in m for m in _msgs(resp)))
        self.parcelas[0].refresh_from_db()
        self.assertEqual(self.parcelas[0].valor_pago, Decimal('0.00'))

    def test_desconto_maior_que_o_saldo_e_recusado(self):
        resp = self._post(self.dono, valor='0', desconto_negociacao='5000', motivo_desconto='x')
        self.assertTrue(any('excede' in m for m in _msgs(resp)))
        self.assertFalse(PagamentoVenda.objects.filter(venda=self.venda, tipo='DESCONTO').exists())

    def test_desconto_negativo_ou_invalido_e_recusado(self):
        for ruim in ('-10', 'abc', 'NaN', 'Infinity', '1e999999999', '9' * 40):
            resp = self._post(self.dono, valor='100.00', desconto_negociacao=ruim, motivo_desconto='x')
            self.assertEqual(resp.status_code, 302, ruim)
            self.assertFalse(PagamentoVenda.objects.filter(venda=self.venda, tipo='DESCONTO').exists(), ruim)
            self.assertFalse(PagamentoVenda.objects.filter(venda=self.venda, tipo='ADIANTAMENTO').exists(), ruim)

    def test_sem_valor_e_sem_desconto_continua_invalido(self):
        resp = self._post(self.dono, valor='0')
        self.assertTrue(any('maior que zero' in m for m in _msgs(resp)))

    def test_modo_multiplo_com_desconto(self):
        resp = self._post(
            self.dono, modo_pagamento='MULTIPLO', desconto_negociacao='100.00', motivo_desconto='combo',
            pagamentos_adiantamento_json='[{"forma":"PIX","valor":600},{"forma":"DINHEIRO","valor":500}]',
        )
        self.assertEqual(resp.status_code, 302)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.saldo_restante, Decimal('0.00'))
        self.assertEqual(self.venda.status_pagamento, 'PAGO')

    def test_cancelar_venda_com_desconto_e_bloqueado(self):
        self._post(self.dono, valor='300.00', desconto_negociacao='100.00', motivo_desconto='x')
        self.client.force_login(self.dono)
        resp = self.client.post(reverse('cancelar_venda', args=[self.venda.pk]), HTTP_HOST=HOST)
        self.assertEqual(resp.status_code, 302)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.status, 'CONCLUIDA')

    def test_so_desconto_tambem_bloqueia_cancelamento(self):
        self._post(self.dono, valor='0', desconto_negociacao='50.00', motivo_desconto='x')
        self.client.force_login(self.dono)
        self.client.post(reverse('cancelar_venda', args=[self.venda.pk]), HTTP_HOST=HOST)
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.status, 'CONCLUIDA')

    def test_campo_de_desconto_so_aparece_para_dono(self):
        self.client.force_login(self.dono)
        html = self.client.get(reverse('detalhe_venda', args=[self.venda.pk]), HTTP_HOST=HOST).content.decode()
        self.assertIn('name="desconto_negociacao"', html)
        self.client.force_login(self.cobrador)
        html = self.client.get(reverse('detalhe_venda', args=[self.venda.pk]), HTTP_HOST=HOST).content.decode()
        self.assertNotIn('name="desconto_negociacao"', html)


class DescontoVariasParcelasTests(TestCase):
    def setUp(self):
        _cenario(self, (Decimal('500.00'), Decimal('500.00'), Decimal('200.00')))
        self.url = reverse('registrar_adiantamento_venda', args=[self.venda.pk])

    def test_desconto_abate_primeiro_as_parcelas_mais_antigas(self):
        self.client.force_login(self.dono)
        # Dívida 1200: desconto 100 + recebido 1000 => 1100 abatidos; sobram 100 na última.
        self.client.post(self.url, {
            'modo_pagamento': 'SIMPLES', 'valor': '1000.00', 'forma_pagamento': 'PIX',
            'desconto_negociacao': '100.00', 'motivo_desconto': 'negociado',
        }, HTTP_HOST=HOST)
        p1, p2, p3 = self.parcelas
        for p in self.parcelas:
            p.refresh_from_db()
        self.assertEqual((p1.valor_parcela, p1.desconto_concedido, p1.valor_pago, p1.status),
                         (Decimal('400.00'), Decimal('100.00'), Decimal('400.00'), 'PAGO'))
        self.assertEqual((p2.valor_parcela, p2.valor_pago, p2.status),
                         (Decimal('500.00'), Decimal('500.00'), 'PAGO'))
        self.assertEqual((p3.valor_parcela, p3.valor_pago, p3.status),
                         (Decimal('200.00'), Decimal('100.00'), 'PENDENTE'))
        recebido = sum(x.valor_recebido for x in PagamentoCrediario.objects.filter(empresa=self.empresa))
        self.assertEqual(recebido, Decimal('1000.00'))
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.saldo_restante, Decimal('100.00'))
        self.assertEqual(self.venda.status_pagamento, 'PARCIAL')

    def test_desconto_maior_que_a_primeira_parcela_passa_para_a_seguinte(self):
        self.client.force_login(self.dono)
        self.client.post(self.url, {
            'modo_pagamento': 'SIMPLES', 'valor': '0', 'forma_pagamento': 'PIX',
            'desconto_negociacao': '600.00', 'motivo_desconto': 'abatimento',
        }, HTTP_HOST=HOST)
        p1, p2, _ = self.parcelas
        p1.refresh_from_db()
        p2.refresh_from_db()
        self.assertEqual((p1.valor_parcela, p1.status), (Decimal('0.00'), 'PAGO'))
        self.assertEqual(p1.desconto_concedido, Decimal('500.00'))
        self.assertEqual((p2.valor_parcela, p2.desconto_concedido, p2.status),
                         (Decimal('400.00'), Decimal('100.00'), 'PENDENTE'))


class DescontoBaixaParcelaTests(TestCase):
    def setUp(self):
        _cenario(self)
        self.parcela = self.parcelas[0]
        self.url = reverse('baixar_parcela', args=[self.parcela.pk])

    def _post(self, user, **dados):
        self.client.force_login(user)
        base = {'forma_pagamento': 'PIX', 'data_recebimento': timezone.now().date().isoformat(),
                'next': reverse('painel_crediario')}
        base.update(dados)
        return self.client.post(self.url, base, HTTP_HOST=HOST)

    def test_baixa_1200_por_1100_quita_a_parcela(self):
        resp = self._post(self.dono, valor_recebido='1100.00', desconto_negociacao='100.00',
                          motivo_desconto='Negociação do cobrador')
        self.assertEqual(resp.status_code, 302)
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.status, 'PAGO')
        self.assertEqual(self.parcela.valor_parcela, Decimal('1100.00'))
        self.assertEqual(self.parcela.valor_pago, Decimal('1100.00'))
        self.assertEqual(self.parcela.desconto_concedido, Decimal('100.00'))
        pc = PagamentoCrediario.objects.get(conta=self.parcela)
        self.assertEqual(pc.valor_recebido, Decimal('1100.00'))
        self.venda.refresh_from_db()
        self.assertEqual(self.venda.status_pagamento, 'PAGO')
        self.assertEqual(self.venda.saldo_restante, Decimal('0.00'))

    def test_painel_abre_depois_do_desconto(self):
        self._post(self.dono, valor_recebido='1100.00', desconto_negociacao='100.00', motivo_desconto='x')
        resp = self.client.get(reverse('painel_crediario'), HTTP_HOST=HOST)
        self.assertEqual(resp.status_code, 200)

    def test_baixa_normal_sem_desconto_continua_igual(self):
        resp = self._post(self.cobrador, valor_recebido='200.00')
        self.assertEqual(resp.status_code, 302)
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.valor_pago, Decimal('200.00'))
        self.assertEqual(self.parcela.valor_parcela, Decimal('1200.00'))
        self.assertEqual(self.parcela.status, 'PENDENTE')

    def test_cobrador_nao_dono_nao_concede_desconto(self):
        resp = self._post(self.cobrador, valor_recebido='1100.00', desconto_negociacao='100.00', motivo_desconto='x')
        self.assertTrue(any('proprietário' in m for m in _msgs(resp)))
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.valor_pago, Decimal('0.00'))
        self.assertEqual(self.parcela.valor_parcela, Decimal('1200.00'))
        self.assertFalse(PagamentoCrediario.objects.filter(conta=self.parcela).exists())

    def test_motivo_obrigatorio_na_baixa(self):
        resp = self._post(self.dono, valor_recebido='1100.00', desconto_negociacao='100.00')
        self.assertTrue(any('motivo' in m.lower() for m in _msgs(resp)))
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.valor_pago, Decimal('0.00'))
        self.assertEqual(self.parcela.desconto_concedido, Decimal('0.00'))

    def test_baixa_so_com_desconto(self):
        self._post(self.dono, desconto_negociacao='1200.00', motivo_desconto='Perdão')
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.status, 'PAGO')
        self.assertFalse(PagamentoCrediario.objects.filter(conta=self.parcela).exists())

    def test_sem_valor_e_sem_desconto_e_recusado(self):
        resp = self._post(self.dono)
        self.assertTrue(any('Informe o valor' in m for m in _msgs(resp)))
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.valor_pago, Decimal('0.00'))

    def test_recebido_mais_desconto_acima_do_saldo_e_recusado(self):
        resp = self._post(self.dono, valor_recebido='1150.00', desconto_negociacao='100.00', motivo_desconto='x')
        self.assertTrue(any('excede' in m for m in _msgs(resp)))
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.valor_pago, Decimal('0.00'))

    def test_empresa_nao_baixa_parcela_de_outra(self):
        outra = Empresa.objects.create(nome='Outra', cnpj='99.888.777/0001-66')
        u = User.objects.create_user(username='outro.dono', password='SenhaForte123!')
        UserProfile.objects.create(user=u, empresa=outra, e_dono=True)
        self._post(u, valor_recebido='1100.00', desconto_negociacao='100.00', motivo_desconto='x')
        self.parcela.refresh_from_db()
        self.assertEqual(self.parcela.valor_pago, Decimal('0.00'))
