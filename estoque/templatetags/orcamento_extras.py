from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django import template
from django.utils.formats import number_format

register = template.Library()


@register.filter
def preco4(valor):
    """
    Preço unitário com 2 a 4 casas decimais, sem zeros desnecessários, no formato local.
    Ex.: 2.5000 -> 2,50 | 41.3333 -> 41,3333 | 1234.5 -> 1.234,50
    """
    if valor is None or valor == '':
        return ''
    try:
        numero = Decimal(str(valor))
        # NaN/sNaN/Infinity nao sao precos: quantize(NaN) nao levanta e quebraria no split abaixo.
        if not numero.is_finite():
            return ''
        q = numero.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return ''
    fracao = f"{q:f}".split('.')[1].rstrip('0')
    casas = max(2, len(fracao))
    return number_format(q, decimal_pos=casas, use_l10n=True, force_grouping=True)
