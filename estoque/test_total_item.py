"""
"Total do item": quando o preço unitário é uma dízima (dúzia de 496 -> 41,3333...), o vendedor
informa o total do item e o subtotal fica exato (ex.: 240 un = 9.920,00, e não 9.919,99).
"""
import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Cliente, Empresa, Lote, Orcamento, Produto, SaidaEstoque, UserProfile, Venda,
)

HOST = 'localhost'


class _Base(TestCase):
    def setUp(self):
        self.emp = Empresa.objects.create(nome='Emp Total', status_assinatura='ATIVA',
                                          assinatura_fim=timezone.now() + timedelta(days=30))
        self.user = User.objects.create_user('total.user', password='SenhaForte123!')
        UserProfile.objects.create(user=self.user, empresa=self.emp, e_dono=True)
        self.prod = Produto.objects.create(empresa=self.emp, nome='Barra 1,20m', disponivel_venda=True,
                                           preco_venda=Decimal('41.33'))
        self.lote = Lote.objects.create(produto=self.prod, numero_lote='L1', preco_compra=Decimal('10.00'),
                                        quantidade_inicial=1000, quantidade_atual=1000, status='ATIVO')
        self.client.force_login(self.user)

    def _item(self, preco, qtd, **kw):
        d = {'produto_id': self.prod.id, 'quantidade': qtd, 'preco_unitario': preco, 'nome': 'Barra'}
        d.update(kw)
        return d


class PDVTotalDoItemTests(_Base):
    def _vender(self, itens, **extra):
        data = {'itens_json': json.dumps(itens), 'forma_pagamento': 'PIX', 'cliente_id': '',
                'desconto': '0', 'valor_adicional': '0'}
        data.update(extra)
        return self.client.post(reverse('registrar_venda'), data=data, HTTP_HOST=HOST)

    def test_sem_total_o_problema_original_continua_documentado(self):
        # Regressão do relato: 240 x 41,3333 dá 9919,99 (o unitário só tem 4 casas).
        self._vender([self._item('41.3333', 240)])
        self.assertEqual(Venda.objects.latest('pk').valor_total, Decimal('9919.99'))

    def test_total_do_item_deixa_240_un_em_9920(self):
        r = self._vender([self._item('41.3333', 240, total_item='9920.00')])
        self.assertEqual(r.status_code, 302)
        v = Venda.objects.latest('pk')
        it = v.itens.get()
        self.assertEqual(v.valor_total, Decimal('9920.00'))
        self.assertEqual(v.valor_subtotal, Decimal('9920.00'))
        self.assertEqual(it.subtotal, Decimal('9920.00'))
        self.assertEqual(it.preco_unitario, Decimal('41.3333'))
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 1000 - 240)

    def test_total_do_item_com_virgula_e_lote_especifico(self):
        r = self._vender([self._item('41.3333', 120, total_item='4960,00', lote_id=self.lote.id)])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Venda.objects.latest('pk').valor_total, Decimal('4960.00'))

    def test_varios_lotes_somam_exatamente_o_total_do_item(self):
        Lote.objects.filter(pk=self.lote.pk).update(quantidade_atual=100, quantidade_inicial=100)
        Lote.objects.create(produto=self.prod, numero_lote='L2', preco_compra=Decimal('10.00'),
                            quantidade_inicial=500, quantidade_atual=500, status='ATIVO')
        r = self._vender([self._item('41.3333', 240, total_item='9920.00')])
        self.assertEqual(r.status_code, 302)
        v = Venda.objects.latest('pk')
        itens = list(v.itens.order_by('pk'))
        self.assertEqual(len(itens), 2)
        self.assertEqual(sum(i.subtotal for i in itens), Decimal('9920.00'))
        self.assertEqual(v.valor_total, Decimal('9920.00'))

    def test_total_invalido_e_recusado_sem_baixar_estoque(self):
        for ruim in ('-5', 'abc', 'NaN', 'Infinity', '1e999999999', '99999999999999'):
            r = self._vender([self._item('41.3333', 10, total_item=ruim)])
            self.assertNotEqual(r.status_code, 500, ruim)
            self.assertFalse(Venda.objects.exists(), ruim)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.quantidade_atual, 1000)

    def test_total_vazio_equivale_a_sem_total(self):
        self._vender([self._item('10.00', 3, total_item='')])
        self.assertEqual(Venda.objects.latest('pk').valor_total, Decimal('30.00'))

    def test_total_zero_vende_de_graca_o_item(self):
        r = self._vender([self._item('10.00', 3, total_item='0')])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Venda.objects.latest('pk').valor_total, Decimal('0.00'))

    def test_desconto_e_acrescimo_sobre_o_total(self):
        self._vender([self._item('41.3333', 240, total_item='9920.00')], desconto='20.00', valor_adicional='5.50')
        self.assertEqual(Venda.objects.latest('pk').valor_total, Decimal('9905.50'))


class OrcamentoTotalDoItemTests(_Base):
    def _dados(self, itens, **extra):
        d = {'itens_json': json.dumps(itens), 'desconto': '0', 'valor_adicional': '0',
             'cliente_id': '', 'cliente_nome_avulso': 'João', 'observacoes': '', 'validade_ate': ''}
        d.update(extra)
        return d

    def test_orcamento_com_total_do_item(self):
        r = self.client.post(reverse('criar_orcamento'), self._dados([self._item('41.3333', 240, total_item='9920.00')]))
        self.assertEqual(r.status_code, 302)
        o = Orcamento.objects.latest('pk')
        it = o.itens.get()
        self.assertEqual(it.subtotal, Decimal('9920.00'))
        self.assertEqual(it.preco_unitario, Decimal('41.3333'))
        self.assertEqual(o.valor_total, Decimal('9920.00'))

    def test_sem_total_continua_igual(self):
        self.client.post(reverse('criar_orcamento'), self._dados([self._item('41.3333', 120)]))
        self.assertEqual(Orcamento.objects.latest('pk').valor_total, Decimal('4960.00'))

    def test_total_invalido_e_recusado(self):
        for ruim in ('-1', 'abc', '1e999999999'):
            r = self.client.post(reverse('criar_orcamento'), self._dados([self._item('41.3333', 5, total_item=ruim)]))
            self.assertNotEqual(r.status_code, 500, ruim)
        self.assertFalse(Orcamento.objects.exists())

    def test_editar_orcamento_mantem_o_total_exato(self):
        self.client.post(reverse('criar_orcamento'), self._dados([self._item('41.3333', 240, total_item='9920.00')]))
        o = Orcamento.objects.latest('pk')
        # a tela de edição recebe o subtotal para saber que o item foi orçado por total
        r = self.client.get(reverse('editar_orcamento', args=[o.pk]), HTTP_HOST=HOST)
        self.assertEqual(r.status_code, 200)
        estado = r.context['estado_json']
        self.assertEqual(estado['itens'][0]['subtotal'], '9920.00')
        # reenviando o total, o valor segue exato
        r = self.client.post(reverse('editar_orcamento', args=[o.pk]),
                             self._dados([self._item('41.3333', 240, total_item='9920.00')]), HTTP_HOST=HOST)
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.valor_total, Decimal('9920.00'))

    def test_conversao_no_pdv_leva_o_total_exato(self):
        self.client.post(reverse('criar_orcamento'), self._dados([self._item('41.3333', 240, total_item='9920.00')]))
        o = Orcamento.objects.latest('pk')
        r = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}', HTTP_HOST=HOST)
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('"total_item": 9920.0', html)

    def test_orcamento_sem_total_nao_envia_total_ao_pdv(self):
        self.client.post(reverse('criar_orcamento'), self._dados([self._item('41.3333', 120)]))
        o = Orcamento.objects.latest('pk')
        r = self.client.get(reverse('registrar_venda') + f'?orcamento={o.pk}', HTTP_HOST=HOST)
        self.assertNotIn('"total_item"', r.content.decode())
