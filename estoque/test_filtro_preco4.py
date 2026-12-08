"""Testes do filtro de template preco4 (preco unitario com 2 a 4 casas)."""
from decimal import Decimal

from django.template import Context, Template
from django.test import SimpleTestCase
from django.utils import translation

from .templatetags.orcamento_extras import preco4


class FiltroPreco4Tests(SimpleTestCase):
    def setUp(self):
        self._lang = translation.override('pt-br')
        self._lang.__enter__()
        self.addCleanup(self._lang.__exit__, None, None, None)

    def test_valores_normais_de_2_a_4_casas(self):
        casos = (
            (Decimal('41.3333'), '41,3333'),
            (Decimal('2.5000'), '2,50'),
            (Decimal('41.3300'), '41,33'),
            (Decimal('1234.5'), '1.234,50'),
            (100, '100,00'),
            ('0.0001', '0,0001'),
            (Decimal('0'), '0,00'),
            (Decimal('1.23456'), '1,2346'),
            (Decimal('0.00005'), '0,0001'),
        )
        for valor, esperado in casos:
            self.assertEqual(preco4(valor), esperado, valor)

    def test_nao_finitos_devolvem_vazio_sem_erro(self):
        for valor in (Decimal('NaN'), Decimal('sNaN'), Decimal('Infinity'), Decimal('-Infinity'),
                      float('nan'), float('inf'), 'NaN', 'Infinity', '-inf'):
            self.assertEqual(preco4(valor), '', repr(valor))

    def test_entradas_invalidas_continuam_devolvendo_vazio(self):
        for valor in (None, '', 'abc', '2,5', True, False, [], {}, '1e30', Decimal('1e30'), '1' * 60):
            self.assertEqual(preco4(valor), '', repr(valor))

    def test_uso_no_template(self):
        tpl = Template('{% load orcamento_extras %}[{{ v|preco4 }}]')
        self.assertEqual(tpl.render(Context({'v': Decimal('41.3333')})), '[41,3333]')
        self.assertEqual(tpl.render(Context({'v': Decimal('NaN')})), '[]')
        self.assertEqual(tpl.render(Context({'v': None})), '[]')
