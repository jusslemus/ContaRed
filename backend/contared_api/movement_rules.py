"""Document-level rules; never offset cash movements across different accounts."""
import re
import unicodedata


def text(value):
    return ''.join(c for c in unicodedata.normalize('NFKD', str(value or '').casefold()) if not unicodedata.combining(c))


def reference(value):
    value = str(value or '').strip().upper()
    if re.fullmatch(r'\d+(?:\.0+)?', value):
        return value.split('.')[0].lstrip('0')
    return value


def reversal_references(movement):
    original = {text(key).strip(): value for key, value in (movement.get('datos_originales') or {}).items()}
    # SAP cancellation and reissue share a bank reference (Referencia 3), but
    # only the original and its reversal share the SAP payment/receipt number.
    for key in ('numero de origen', 'referencia 1'):
        if reference(original.get(key)):
            return {reference(original[key])}
    for value in (movement.get('numero_cheque'), movement.get('referencia'), original.get('referencia 2')):
        if reference(value):
            return {reference(value)}
    match = re.search(r'\b(?:cheque|chq|pago(?: recibido)?)\s*(?:no[.°º]?\s*)?(\d+)\b', text(movement.get('descripcion')))
    return {reference(match[1])} if match and reference(match[1]) else set()


def same_cash_scope(left, right):
    def identity(movement):
        original = {text(key).strip(): value for key, value in (movement.get('datos_originales') or {}).items()}
        account = movement.get('cuenta_bancaria') or movement.get('cuenta_id')
        for key in ('cuenta bancaria', 'cuenta contable', 'sn/codigo de cuenta', 'sn codigo de cuenta', 'codigo de cuenta'):
            account = account or original.get(key)
        currency = movement.get('moneda_codigo') or original.get('saldo acumulado (ml) (moneda)') or original.get('moneda')
        return reference(account), reference(currency), original.get('archivo')
    a, b = identity(left), identity(right)
    if a[0] != b[0] and (a[0] or b[0]):
        return False
    if a[1] and b[1] and a[1] != b[1]:
        return False
    return not (a[2] and b[2] and a[2] != b[2])


def cheque_reference(movement, side):
    explicit = reference(movement.get('numero_cheque'))
    if explicit:
        return explicit
    match = re.search(r'\b(?:cheque|chq|chk)\s*(?:no[.°º]?\s*)?(\d+)\b', text(movement.get('descripcion')))
    if match:
        return reference(match[1])
    if side == 'banco' and str(movement.get('codigo_tt') or '').upper() in ('CQ', 'CK', 'CH'):
        return reference(movement.get('referencia'))
    if side == 'contabilidad':
        original = movement.get('datos_originales') or {}
        return reference(original.get('Referencia 2') or original.get('Referencia 3'))
    return ''


def is_bank_cheque(movement):
    if str(movement.get('codigo_tt') or '').upper() in ('CQ', 'CK', 'CH'):
        return True
    description = text(movement.get('descripcion'))
    # A fee for a rejected deposited cheque is not payment of that cheque.
    if re.search(r'\b(?:cargo|comision|iva|rechaz\w*|devuelt\w*)\b', description):
        return False
    return bool(movement.get('numero_cheque') or re.search(r'\bpago\s+(?:de\s+)?(?:cheque|chq|chk)\s*(?:no[.°º]?\s*)?\d+\b', description))


def is_internal_transfer(movement):
    description = text(movement.get('descripcion'))
    if re.search(r'\b(comision|iva|impuesto|cargo por)\b', description):
        return False
    explicit = re.search(r'\b(?:traslado|taslado|transferencia)\s+(?:de\s+)?fondos\b|\btransferencia\s+entre\s+cuentas\b', description)
    if explicit:
        return True
    original = movement.get('datos_originales') or {}
    counterpart = str(original.get('Cuenta de contrapartida') or '')
    return bool(re.search(r'\btransferencia bancaria\b', description) and re.fullmatch(r'110103\d{4}', counterpart))


def is_transfer_exception(result, movement):
    context = result.get('contexto_resultado') or {}
    bank = ((result.get('banco') or {}).get('reconocimiento') or {}).get('contexto') or {}
    return is_internal_transfer(movement) and (context.get('pais_codigo') or bank.get('pais_codigo')) == 'SV' and 'promerica' in text(context.get('banco') or bank.get('banco'))
