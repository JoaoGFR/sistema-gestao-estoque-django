"""
Testes do anexo de nota fiscal da entrada (Lote): rota protegida de download,
validação de upload e links das telas. O MEDIA_ROOT é sempre um diretório temporário.
"""
import os
import shutil
import tempfile
from decimal import Decimal

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .forms import LoteForm
from .models import Empresa, Lote, Produto, UserProfile

PDF_OK = b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n'
PNG_OK = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
JPG_OK = b'\xff\xd8\xff\xe0' + b'\x00' * 32


class _MediaTemporariaMixin:
    """Redireciona o MEDIA_ROOT para um diretório temporário durante a classe."""

    @classmethod
    def setUpClass(cls):
        cls._tmp_media = tempfile.mkdtemp(prefix='nf_test_media_')
        cls._override_media = override_settings(MEDIA_ROOT=cls._tmp_media)
        cls._override_media.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._override_media.disable()
        shutil.rmtree(cls._tmp_media, ignore_errors=True)


def _criar_cenario(testcase):
    testcase.empresa = Empresa.objects.create(nome='Empresa NF A')
    testcase.user = User.objects.create_user(username='nf.a', password='SenhaForte123!')
    UserProfile.objects.create(user=testcase.user, empresa=testcase.empresa, e_dono=True)
    testcase.produto = Produto.objects.create(
        empresa=testcase.empresa, nome='Placa NF', sku='NF-1', controla_lote=False,
    )
    testcase.lote = Lote.objects.create(
        produto=testcase.produto, numero_lote='L-NF-1', quantidade_inicial=2, quantidade_atual=2,
        preco_compra=Decimal('10.00'), numero_nota_fiscal='123',
    )

    testcase.empresa_b = Empresa.objects.create(nome='Empresa NF B')
    testcase.user_b = User.objects.create_user(username='nf.b', password='SenhaForte123!')
    UserProfile.objects.create(user=testcase.user_b, empresa=testcase.empresa_b, e_dono=True)


def _anexar(lote, nome, conteudo):
    lote.nota_fiscal.save(nome, ContentFile(conteudo), save=True)
    lote.refresh_from_db()
    return lote


def _corpo(resp):
    return b''.join(resp.streaming_content)


class NotaFiscalViewTests(_MediaTemporariaMixin, TestCase):
    def setUp(self):
        _criar_cenario(self)
        self.url = reverse('ver_nota_fiscal', args=[self.lote.pk])

    def _mensagens(self, resp):
        return [str(m) for m in get_messages(resp.wsgi_request)]

    def test_rota_tem_o_formato_esperado(self):
        self.assertEqual(self.url, f'/estoque/nota-fiscal/{self.lote.pk}/')

    def test_anonimo_vai_para_o_login(self):
        _anexar(self.lote, 'nota.pdf', PDF_OK)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/accounts/login/', resp['Location'])

    def test_outra_empresa_recebe_404(self):
        _anexar(self.lote, 'nota.pdf', PDF_OK)
        self.client.force_login(self.user_b)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_lote_sem_arquivo_redireciona_com_mensagem(self):
        self.client.force_login(self.user)
        resp = self.client.get(self.url)
        self.assertRedirects(resp, reverse('lista_lotes'), fetch_redirect_response=False)
        self.assertTrue(any('não foi encontrado' in m for m in self._mensagens(resp)))

    def test_arquivo_registrado_mas_ausente_no_disco_nao_gera_500(self):
        Lote.objects.filter(pk=self.lote.pk).update(nota_fiscal='notas_fiscais/fantasma.pdf')
        self.client.force_login(self.user)
        resp = self.client.get(self.url)
        self.assertRedirects(resp, reverse('lista_lotes'), fetch_redirect_response=False)
        self.assertTrue(any('Editar entrada' in m for m in self._mensagens(resp)))

    def test_pdf_valido_abre_inline(self):
        _anexar(self.lote, 'nota.pdf', PDF_OK)
        self.client.force_login(self.user)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertTrue(resp['Content-Disposition'].startswith('inline'))
        self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')
        self.assertIn('private', resp['Cache-Control'])
        self.assertEqual(_corpo(resp), PDF_OK)

    def test_png_e_jpg_tem_o_content_type_correto(self):
        self.client.force_login(self.user)
        _anexar(self.lote, 'foto.png', PNG_OK)
        self.assertEqual(self.client.get(self.url)['Content-Type'], 'image/png')
        _anexar(self.lote, 'foto.jpg', JPG_OK)
        self.assertEqual(self.client.get(self.url)['Content-Type'], 'image/jpeg')

    def test_extensao_fora_da_lista_so_baixa(self):
        _anexar(self.lote, 'pagina.html', b'<script>alert(1)</script>')
        self.client.force_login(self.user)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/octet-stream')
        self.assertTrue(resp['Content-Disposition'].startswith('attachment'))
        self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')

    def test_nome_malicioso_nao_vaza_no_cabecalho(self):
        nome_ruim = 'ev"il\r\nX-Evil: 1.pdf'
        pasta = os.path.join(self._tmp_media, 'notas_fiscais')
        os.makedirs(pasta, exist_ok=True)
        with open(os.path.join(pasta, nome_ruim), 'wb') as f:
            f.write(PDF_OK)
        Lote.objects.filter(pk=self.lote.pk).update(nota_fiscal='notas_fiscais/' + nome_ruim)
        self.client.force_login(self.user)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.has_header('X-Evil'))
        disposicao = resp['Content-Disposition']
        self.assertNotIn('\r', disposicao)
        self.assertNotIn('\n', disposicao)
        self.assertEqual(_corpo(resp), PDF_OK)

    def test_post_nao_e_permitido(self):
        _anexar(self.lote, 'nota.pdf', PDF_OK)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(self.url).status_code, 405)


class NotaFiscalTelasTests(_MediaTemporariaMixin, TestCase):
    def setUp(self):
        _criar_cenario(self)
        _anexar(self.lote, 'nota.pdf', PDF_OK)
        self.link = f'/estoque/nota-fiscal/{self.lote.pk}/'
        self.client.force_login(self.user)

    def _confere(self, resp):
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.link)
        self.assertNotContains(resp, '/media/')

    def test_lista_de_entradas(self):
        self._confere(self.client.get(reverse('lista_lotes')))

    def test_editar_entrada(self):
        self._confere(self.client.get(reverse('editar_lote', args=[self.lote.pk])))

    def test_historico_do_produto(self):
        self._confere(self.client.get(reverse('historico_produto', args=[self.produto.pk])))


class NotaFiscalFormTests(_MediaTemporariaMixin, TestCase):
    def setUp(self):
        _criar_cenario(self)
        self.dados = {
            'produto': self.produto.pk, 'numero_lote': 'L-X', 'preco_compra': '5.00',
            'quantidade_inicial': 3, 'fornecedor': 'Forn', 'numero_nota_fiscal': '9',
        }

    def _form(self, nome=None, conteudo=b'', **extra):
        arquivos = {'nota_fiscal': SimpleUploadedFile(nome, conteudo)} if nome else None
        return LoteForm(self.user, dict(self.dados, **extra), arquivos)

    def test_widget_restringe_os_tipos_no_navegador(self):
        self.assertEqual(self._form()['nota_fiscal'].field.widget.attrs.get('accept'), '.pdf,.jpg,.jpeg,.png')

    def test_sem_arquivo_continua_valido(self):
        self.assertTrue(self._form().is_valid())

    def test_aceita_pdf_png_e_jpg_validos(self):
        for nome, conteudo in (('a.pdf', PDF_OK), ('b.PNG', PNG_OK), ('c.jpg', JPG_OK), ('d.jpeg', JPG_OK)):
            form = self._form(nome, conteudo)
            self.assertTrue(form.is_valid(), (nome, form.errors))

    def test_rejeita_html_e_exe(self):
        for nome in ('pagina.html', 'programa.exe', 'sem_extensao'):
            form = self._form(nome, PDF_OK)
            self.assertFalse(form.is_valid(), nome)
            self.assertIn('nota_fiscal', form.errors)

    def test_rejeita_arquivo_acima_de_5mb(self):
        form = self._form('grande.pdf', b'%PDF-' + b'0' * (5 * 1024 * 1024))
        self.assertFalse(form.is_valid())
        self.assertTrue(any('5 MB' in e for e in form.errors['nota_fiscal']))

    def test_aceita_arquivo_no_limite_de_5mb(self):
        conteudo = b'%PDF-' + b'0' * (5 * 1024 * 1024 - 5)
        self.assertEqual(len(conteudo), 5 * 1024 * 1024)
        self.assertTrue(self._form('limite.pdf', conteudo).is_valid())

    def test_rejeita_extensao_trocada(self):
        self.assertFalse(self._form('falso.pdf', PNG_OK).is_valid())
        self.assertFalse(self._form('falso.png', PDF_OK).is_valid())
        self.assertFalse(self._form('falso.jpg', b'<html>oi</html>').is_valid())

    def test_arquivo_apos_validacao_continua_legivel_do_inicio(self):
        form = self._form('a.pdf', PDF_OK)
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['nota_fiscal'].read(), PDF_OK)

    def test_entrada_com_pdf_valido_grava_e_abre(self):
        self.client.force_login(self.user)
        dados = dict(self.dados, nota_fiscal=SimpleUploadedFile('nova.pdf', PDF_OK))
        resp = self.client.post(reverse('entrada_estoque'), dados)
        self.assertEqual(resp.status_code, 302)
        lote = Lote.objects.get(numero_lote='L-X')
        self.assertTrue(lote.nota_fiscal.name.endswith('.pdf'))
        aberto = self.client.get(reverse('ver_nota_fiscal', args=[lote.pk]))
        self.assertEqual(_corpo(aberto), PDF_OK)

    def test_entrada_com_html_e_recusada_e_nao_cria_lote(self):
        self.client.force_login(self.user)
        dados = dict(self.dados, nota_fiscal=SimpleUploadedFile('x.html', b'<b>oi</b>'))
        resp = self.client.post(reverse('entrada_estoque'), dados)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Lote.objects.filter(numero_lote='L-X').exists())

    def test_editar_sem_novo_arquivo_mantem_o_anexo(self):
        _anexar(self.lote, 'original.pdf', PDF_OK)
        nome_antes = self.lote.nota_fiscal.name
        form = LoteForm(self.user, {
            'produto': self.produto.pk, 'numero_lote': 'L-NF-1', 'preco_compra': '10.00',
            'quantidade_inicial': 2, 'numero_nota_fiscal': '123',
        }, instance=self.lote)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.nota_fiscal.name, nome_antes)

    def test_editar_pela_tela_sem_novo_arquivo_mantem_o_anexo(self):
        _anexar(self.lote, 'original.pdf', PDF_OK)
        nome_antes = self.lote.nota_fiscal.name
        self.client.force_login(self.user)
        resp = self.client.post(reverse('editar_lote', args=[self.lote.pk]), {
            'produto': self.produto.pk, 'numero_lote': 'L-NF-1', 'preco_compra': '10.00',
            'quantidade_inicial': 2, 'numero_nota_fiscal': '123',
        })
        self.assertEqual(resp.status_code, 302)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.nota_fiscal.name, nome_antes)

    def test_editar_com_novo_pdf_substitui_o_anexo(self):
        _anexar(self.lote, 'original.pdf', PDF_OK)
        antigo = self.lote.nota_fiscal.name
        self.client.force_login(self.user)
        resp = self.client.post(reverse('editar_lote', args=[self.lote.pk]), {
            'produto': self.produto.pk, 'numero_lote': 'L-NF-1', 'preco_compra': '10.00',
            'quantidade_inicial': 2, 'numero_nota_fiscal': '123',
            'nota_fiscal': SimpleUploadedFile('novo.pdf', PDF_OK + b'\n%novo'),
        })
        self.assertEqual(resp.status_code, 302)
        self.lote.refresh_from_db()
        self.assertNotEqual(self.lote.nota_fiscal.name, antigo)
        self.assertTrue(self.lote.nota_fiscal.name.endswith('.pdf'))


class NotaFiscalNomeDoArquivoTests(_MediaTemporariaMixin, TestCase):
    """Achados 4 e 5 do revisor: nome com caminho/barra invertida e arquivo sem nome base."""

    def setUp(self):
        _criar_cenario(self)
        self.dados = {
            'produto': self.produto.pk, 'numero_lote': 'L-N', 'preco_compra': '5.00',
            'quantidade_inicial': 3, 'fornecedor': 'Forn', 'numero_nota_fiscal': '9',
        }

    def _form(self, nome, conteudo=PDF_OK):
        return LoteForm(self.user, dict(self.dados), {'nota_fiscal': SimpleUploadedFile(nome, conteudo)})

    def test_barra_invertida_fica_so_com_o_ultimo_componente(self):
        for nome, esperado in (
            ('..\\..\\x.pdf', 'x.pdf'),
            ('C:\\fakepath\\nota.pdf', 'nota.pdf'),
            ('../../y.pdf', 'y.pdf'),
            ('a/b\\c/d.PNG', 'd.PNG'),
        ):
            conteudo = PNG_OK if nome.lower().endswith('.png') else PDF_OK
            form = self._form(nome, conteudo)
            self.assertTrue(form.is_valid(), (nome, form.errors))
            self.assertEqual(form.cleaned_data['nota_fiscal'].name, esperado, nome)

    def test_entrada_com_barra_invertida_no_nome_nao_gera_500_e_grava_nome_limpo(self):
        self.client.force_login(self.user)
        dados = dict(self.dados, nota_fiscal=SimpleUploadedFile('..\\..\\x.pdf', PDF_OK))
        resp = self.client.post(reverse('entrada_estoque'), dados)
        self.assertEqual(resp.status_code, 302)
        lote = Lote.objects.get(numero_lote='L-N')
        self.assertNotIn('\\', lote.nota_fiscal.name)
        self.assertNotIn('..', lote.nota_fiscal.name)
        self.assertTrue(lote.nota_fiscal.name.startswith('notas_fiscais/x'))
        self.assertTrue(lote.nota_fiscal.name.endswith('.pdf'))
        aberto = self.client.get(reverse('ver_nota_fiscal', args=[lote.pk]))
        self.assertEqual(aberto.status_code, 200)
        self.assertEqual(_corpo(aberto), PDF_OK)

    def test_editar_pela_tela_com_barra_invertida_no_nome_nao_gera_500(self):
        self.client.force_login(self.user)
        resp = self.client.post(reverse('editar_lote', args=[self.lote.pk]), {
            'produto': self.produto.pk, 'numero_lote': 'L-NF-1', 'preco_compra': '10.00',
            'quantidade_inicial': 2, 'numero_nota_fiscal': '123',
            'nota_fiscal': SimpleUploadedFile('..\\..\\novo.pdf', PDF_OK),
        })
        self.assertEqual(resp.status_code, 302)
        self.lote.refresh_from_db()
        self.assertNotIn('\\', self.lote.nota_fiscal.name)
        self.assertTrue(self.lote.nota_fiscal.name.startswith('notas_fiscais/novo'))

    def test_caracteres_de_controle_e_nul_sao_removidos(self):
        form = self._form('a\x00b\x07.pdf')
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['nota_fiscal'].name, 'ab.pdf')

    def test_nul_que_esconde_extensao_perigosa_continua_recusado(self):
        form = self._form('a.pdf\x00.html')
        self.assertFalse(form.is_valid())
        self.assertIn('nota_fiscal', form.errors)

    def test_nome_sem_base_e_recusado(self):
        for nome in ('.pdf', '.PNG', '/.pdf', '..\\.pdf', ' .pdf', 'a/..\\.jpg'):
            form = self._form(nome)
            self.assertFalse(form.is_valid(), nome)
            self.assertIn('nota_fiscal', form.errors, nome)
            self.assertTrue(any('nome' in e.lower() for e in form.errors['nota_fiscal']), (nome, form.errors))

    def test_nome_so_com_separadores_e_recusado(self):
        for nome in ('///', '\\\\', 'pasta/'):
            # O Django ja recusa esses nomes no construtor; forca o nome para exercitar o form.
            arq = SimpleUploadedFile('x.pdf', PDF_OK)
            arq._name = nome
            form = LoteForm(self.user, dict(self.dados), {'nota_fiscal': arq})
            self.assertFalse(form.is_valid(), nome)
            self.assertIn('nota_fiscal', form.errors, nome)

    def test_extensao_apos_ponto_final_ou_espaco_continua_recusada(self):
        for nome in ('a.pdf ', 'a.pdf.', 'sem_extensao'):
            self.assertFalse(self._form(nome).is_valid(), nome)

    def test_view_entrega_inline_anexo_legado_chamado_so_pdf(self):
        # Anexo legado cujo nome armazenado e exatamente ".pdf": deve ser entregue como PDF.
        _anexar(self.lote, '.pdf', PDF_OK)
        self.assertTrue(self.lote.nota_fiscal.name.endswith('.pdf'))
        self.client.force_login(self.user)
        resp = self.client.get(reverse('ver_nota_fiscal', args=[self.lote.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertTrue(resp['Content-Disposition'].startswith('inline'))
        self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')

    def test_view_nao_afrouxa_a_lista_de_tipos_para_nome_oculto(self):
        _anexar(self.lote, '.html', b'<b>oi</b>')
        self.client.force_login(self.user)
        resp = self.client.get(reverse('ver_nota_fiscal', args=[self.lote.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/octet-stream')
        self.assertTrue(resp['Content-Disposition'].startswith('attachment'))
