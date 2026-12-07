"""Evidence-backed observations. Suggestions never confirm payments or post entries."""
from decimal import Decimal, InvalidOperation
from itertools import combinations
import hashlib
import json
import re
import unicodedata
from contared_api.movement_rules import is_internal_transfer, is_transfer_exception


def amount(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def normalized(value):
    return ''.join(c for c in unicodedata.normalize('NFKD', str(value or '').lower()) if not unicodedata.combining(c))


def number(value):
    text = str(value or '').strip()
    return text.split('.')[0].lstrip('0') if re.fullmatch(r'\d+(?:\.0+)?', text) else ''


def references(movement):
    values = [movement.get(k) for k in ('referencia', 'numero_transaccion', 'numero_cheque')]
    values += [v for k, v in (movement.get('datos_originales') or {}).items() if 'referencia' in normalized(k)]
    return {number(v) or str(v).strip().upper() for v in values if v not in (None, '', 0, '0')}


def cheque_number(movement, side):
    original = movement.get('datos_originales') or {}
    if side == 'contabilidad':
        return number(movement.get('numero_cheque') or original.get('Referencia 2'))
    return number(movement.get('numero_cheque') or movement.get('referencia'))


def row(side, identifier, movement, evidence=None):
    source = movement.get('datos_originales') or {}
    return {'lado': side, 'id': identifier, 'movimiento': movement, 'evidencia': evidence or {
        'archivo': source.get('archivo'), 'hoja': source.get('hoja'),
        'fila': movement.get('fila_origen'), 'valor_original': source,
    }}


def build_findings(result):
    process = result.get('proceso_conciliacion') or {}
    pending = {side: list((process.get('movimientos_sin_contraparte') or {}).get(side, [])) for side in ('banco', 'contabilidad')}
    # The legacy engine removes ambiguous proposals from its raw pending arrays.
    # They remain unconfirmed: include their rows once, without losing half of
    # an income grouping or treating it as a one-sided deposit.
    for proposal in [*process.get('alternativas_ambiguas', []), *process.get('diferencias_importe', [])]:
        for side, prefix in (('banco', 'bank'), ('contabilidad', 'books')):
            existing = {item.get('movimiento_id') for item in pending[side]}
            for index, movement in zip(proposal.get(f'{side}_indices', []), proposal.get(side, [])):
                identifier = f'{prefix}:{index}'
                if identifier not in existing:
                    pending[side].append({'movimiento_id': identifier, 'movimiento': movement})
                    existing.add(identifier)
    observations = []

    def add(kind, rows, explanation, correction, effect=None, side=None):
        identifier = kind + ':' + ':'.join(sorted(str(r['id']) for r in rows))
        observations.append({'id': identifier, 'tipo': kind, 'filas': rows,
            'estado': 'por_revisar', 'explicacion': explanation, 'accion_sugerida': correction,
            'importe': str(effect) if effect is not None else None, 'lado_ajuste': side,
            'afecta_saldos': False})

    # Inspect every bank cheque, including those consumed by the comparison
    # engine. A number with conflicting amounts cannot be called outstanding.
    bank_checks = [(i, m) for i, m in enumerate(result.get('movimientos_banco', []))
                   if m.get('codigo_tt') == 'CQ' and (amount(m.get('monto')) or 0) < 0]
    confirmed_bank = [match.get('banco') for match in (result.get('proceso_conciliacion') or {}).get('coincidencias_confirmadas', [])]
    historical_paid_ids = {payment.get('movimiento_id') for cut in result.get('cheques', [])
                           for record in cut.get('registros', []) for payment in record.get('cobro_identificado', [])}
    for cut in result.get('cheques', []):
        for record in cut.get('registros', []):
            if number(record.get('numero_documento')) or record.get('cobro_identificado') or record.get('exclusion_revision'):
                continue
            value = amount(record.get('monto'))
            options = [(i, m) for i, m in bank_checks if value is not None and amount(m.get('monto')) == value]
            if options:
                evidence = {k: record.get(k) for k in ('archivo', 'hoja', 'fila', 'valor_original')}
                identifier = f"cheque:{record.get('archivo')}:{record.get('hoja')}:{record.get('fila')}"
                add('cheque_historico_por_revisar', [row('Corte histórico', identifier, record, evidence),
                    *(row('Banco', f'bank:{i}', m) for i, m in options)],
                    'El arrastre no tiene número y hay un cobro del mismo importe. No se confirma por importe solamente.',
                    'Identificar el cheque del corte anterior y verificar el comprobante bancario.')
    for item in pending.get('contabilidad', []):
        movement = item.get('movimiento') or {}
        value = amount(movement.get('monto'))
        if movement.get('codigo_tt') != 'PP' or value is None or value >= 0:
            continue
        check = cheque_number(movement, 'contabilidad')
        if not check or re.search(r'cancel|anul|revers', normalized(movement.get('descripcion'))):
            continue
        same_number = [(i, m) for i, m in bank_checks if cheque_number(m, 'banco') == check]
        if any(amount(m.get('monto')) == value for _, m in same_number):
            continue
        same_amount = [(i, m) for i, m in bank_checks if m not in confirmed_bank and f'bank:{i}' not in historical_paid_ids and amount(m.get('monto')) == value
                       and str(m.get('fecha') or '') >= str(movement.get('fecha') or '')]
        options = {i: m for i, m in same_number + same_amount}
        if not options:
            continue
        rows = [row('Contabilidad', item.get('movimiento_id'), movement, item.get('evidencia'))]
        rows += [row('Banco', f'bank:{i}', m) for i, m in options.items()]
        add('cheque_por_revisar', rows,
            'El número aparece con otro importe en Banco.' if same_number else
            'Hay un cobro del mismo importe con otro número. El importe por sí solo no confirma que sea el mismo cheque.',
            'Verificar el comprobante y el número del cheque. Confirmar el cruce o corregir el mayor antes de clasificar su cobro.')

    transfer_review_ids = set()
    for side, label in (('banco', 'Banco'), ('contabilidad', 'Contabilidad')):
        for item in pending[side]:
            movement = item.get('movimiento') or {}
            if not is_internal_transfer(movement) or item.get('movimiento_id') in transfer_review_ids:
                continue
            promerica_sv = is_transfer_exception(result, movement)
            # Preserve possible counterparts for review, including equal amounts
            # with different dates/references. They are not one-sided deposits,
            # and amount alone never turns them into a confirmed transfer.
            candidates = [row('Banco' if candidate_side == 'banco' else 'Contabilidad',
                candidate.get('movimiento_id'), candidate['movimiento'], candidate.get('evidencia'))
                for candidate_side in ('banco', 'contabilidad') for candidate in pending[candidate_side]
                if candidate.get('movimiento_id') not in transfer_review_ids
                and amount(candidate['movimiento'].get('monto')) == amount(movement.get('monto'))]
            transfer_review_ids.update(candidate['id'] for candidate in candidates)
            add('traslado_no_habilitado' if promerica_sv else 'traslado_fondos_por_revisar',
                candidates,
                'El documento indica un traslado en Promerica; la regla operativa de SV requiere revisar esta excepción.' if promerica_sv else
                'Traslado entre cuentas propias sin cruce confirmado en esta cuenta. Se incluyen las posibles contrapartes del mismo importe para revisar sus referencias y fechas; no se confirma por importe solo.',
                'Verificar la cuenta de origen y destino y el movimiento bancario de esta misma cuenta. No compensar saldos entre cuentas distintas.')
    incomes = {}
    for side in ('banco', 'contabilidad'):
        incomes[side] = [row('Banco' if side == 'banco' else 'Contabilidad', x.get('movimiento_id'), x['movimiento'], x.get('evidencia'))
                        for x in pending.get(side, []) if x.get('movimiento_id') and (amount(x['movimiento'].get('monto')) or 0) > 0
                        and not re.search(r'cancel|anul|revers', normalized(x['movimiento'].get('descripcion')))]
        incomes[side] = [entry for entry in incomes[side] if entry['id'] not in transfer_review_ids and not is_internal_transfer(entry['movimiento'])]
    banks, books = incomes['banco'], incomes['contabilidad']
    used = set()

    # A unique reference identifies an amount discrepancy without assuming that
    # it has been corrected in accounting. Use the actual signed difference.
    pairs = [(b, l) for b in banks for l in books if references(b['movimiento']) & references(l['movimiento'])]
    for b, l in pairs:
        if sum(x['id'] == b['id'] for x, _ in pairs) != 1 or sum(y['id'] == l['id'] for _, y in pairs) != 1:
            continue
        delta = amount(b['movimiento']['monto']) - amount(l['movimiento']['monto'])
        # Large differences may represent a split deposit. Leave them for the
        # group search instead of prematurely assigning a mal-operated amount.
        if abs(delta) >= 1:
            continue
        used.update((b['id'], l['id']))
        add('diferencia_por_centavos' if delta else 'deposito_fecha_distinta', [b, l],
            'La referencia coincide; revisar la diferencia de importe y las fechas.' if delta else
            'Referencia e importe coinciden, pero las fechas requieren revisión.',
            'Comprobar el comprobante y corregir el importe o la fecha del registro si corresponde.', delta, 'Contabilidad')

    # Unique exact sums with a shared reference, across the statement period.
    # A bounded search avoids exponential work and never claims a probable group.
    for b in banks:
        if b['id'] in used:
            continue
        options = [l for l in books if l['id'] not in used and amount(l['movimiento']['monto']) <= amount(b['movimiento']['monto'])]
        groups = []
        if len(options) <= 16:
            for size in (2, 3):
                for group in combinations(options, size):
                    if sum((amount(l['movimiento']['monto']) for l in group), Decimal(0)) == amount(b['movimiento']['monto']) and any(references(b['movimiento']) & references(l['movimiento']) for l in group):
                        groups.append(group)
        if len(groups) == 1:
            group = groups[0]
            used.update([b['id'], *(l['id'] for l in group)])
            add('deposito_agrupado', [b, *group], 'El abono bancario coincide con la suma de estos registros; al menos una referencia coincide. Las fechas o referencias requieren validación.',
                'Revisar los comprobantes antes de confirmar la agrupación.')

    for l in books:
        if l['id'] in used:
            continue
        options = [b for b in banks if b['id'] not in used and amount(b['movimiento']['monto']) <= amount(l['movimiento']['monto'])]
        groups = []
        if len(options) <= 16:
            for size in (2, 3):
                for group in combinations(options, size):
                    if sum((amount(b['movimiento']['monto']) for b in group), Decimal(0)) == amount(l['movimiento']['monto']) and any(references(l['movimiento']) & references(b['movimiento']) for b in group):
                        groups.append(group)
        if len(groups) == 1:
            group = groups[0]
            used.update([l['id'], *(b['id'] for b in group)])
            add('deposito_agrupado', [*group, l], 'Varios abonos bancarios suman el registro del mayor; al menos una referencia coincide. Requiere validación documental.',
                'Revisar los comprobantes antes de confirmar la agrupación.')

    # Equal amounts on different days are suggestions only, including transfers.
    for b in banks:
        if b['id'] in used:
            continue
        options = [l for l in books if l['id'] not in used and amount(l['movimiento']['monto']) == amount(b['movimiento']['monto'])]
        if not options:
            continue
        peer_banks = [x for x in banks if x['id'] not in used and amount(x['movimiento']['monto']) == amount(b['movimiento']['monto'])]
        rows = peer_banks + options
        used.update(r['id'] for r in rows)
        add('deposito_cruce_probable', rows,
            'Importes iguales con fechas o referencias distintas. Hay varias posibilidades.' if len(peer_banks) != 1 or len(options) != 1 else
            'Importes iguales con fecha o referencia distinta; no confirma el cruce.',
            'Comparar los comprobantes y confirmar la referencia y la fecha correctas.')

    for side, items in incomes.items():
        for entry in items:
            if entry['id'] in used:
                continue
            movement = entry['movimiento']
            value = amount(movement['monto'])
            other = books if side == 'banco' else banks
            shared = [x for x in other if references(x['movimiento']) & references(movement)]
            if shared:
                add('deposito_importe_por_revisar', [entry, *shared], 'La referencia aparece con importes distintos; no hay un cruce confirmado.',
                    'Verificar el importe, la referencia y posibles agrupaciones.')
                continue
            add('deposito_solo_banco' if side == 'banco' else 'deposito_solo_libros', [entry],
                'Ingreso bancario sin contraparte identificada en el mayor.' if side == 'banco' else
                'Ingreso en el mayor sin contraparte identificada en Banco. Verificar si está en tránsito o pertenece a otra cuenta.',
                'Comprobar la naturaleza del ingreso y registrar o corregir la partida que corresponda.',
                -value if side == 'banco' else value, 'Banco')
    observations = list({finding['id']: finding for finding in observations}.values())
    for finding in observations:
        finding['huella'] = hashlib.sha256(json.dumps(finding['filas'], sort_keys=True,
            default=lambda value: value.isoformat() if hasattr(value, 'isoformat') else str(value), ensure_ascii=False).encode()).hexdigest()
        review = next((x for x in result.get('revisiones_partidas', []) if x.get('hallazgo_id') == finding['id'] and x.get('huella') == finding['huella']), None)
        if review:
            finding['estado'] = review['resolucion']
            finding['revision'] = review
    return observations


def review_finding(result, identifier, fingerprint, resolution, bank_id, reason, actor, reviewed_at):
    """Validate against current evidence, never accept client-provided amounts."""
    finding = next((x for x in build_findings(result) if x['id'] == identifier), None)
    if not finding or finding['huella'] != fingerprint:
        raise ValueError('El hallazgo cambió. Actualizá el resultado antes de revisarlo.')
    if resolution not in ('confirmado', 'descartado') or not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 1000:
        raise ValueError('Elegí una resolución e indicá un motivo de hasta 1,000 caracteres.')
    selected_bank = None
    if resolution == 'confirmado' and finding['tipo'] in ('traslado_fondos_por_revisar', 'traslado_no_habilitado'):
        raise ValueError('Verificá la contraparte de este traslado en la misma cuenta y corregí o completá los documentos antes de confirmar el cruce.')
    if resolution == 'confirmado' and finding['tipo'] == 'deposito_importe_por_revisar':
        raise ValueError('Los importes no coinciden. Corregí el documento y recalculá antes de confirmar el cruce.')
    if resolution == 'confirmado' and finding['tipo'].startswith('cheque_'):
        selected_bank = next((r for r in finding['filas'] if r['lado'] == 'Banco' and r['id'] == bank_id), None)
        origin = next(r for r in finding['filas'] if r['lado'] != 'Banco')
        if not selected_bank or amount(selected_bank['movimiento'].get('monto')) != amount(origin['movimiento'].get('monto')):
            raise ValueError('Seleccioná un cobro del mismo importe. Las diferencias de importe requieren corregir el documento.')
        claimed = [m.get('banco') for m in (result.get('proceso_conciliacion') or {}).get('coincidencias_confirmadas', [])]
        claimed += [r for r in result.get('revisiones_partidas', []) if r.get('resolucion') == 'confirmado' and r.get('hallazgo_id') != identifier and r.get('banco_id') == bank_id]
        if selected_bank['movimiento'] in claimed or any(isinstance(x, dict) and x.get('banco_id') == bank_id for x in claimed):
            raise ValueError('Ese cobro ya está utilizado en otro cruce confirmado.')
    if resolution == 'confirmado' and finding['tipo'] == 'deposito_cruce_probable':
        if len([r for r in finding['filas'] if r['lado'] == 'Banco']) != 1 or len([r for r in finding['filas'] if r['lado'] == 'Contabilidad']) != 1:
            raise ValueError('Hay varias parejas posibles. Corregí las referencias en los documentos y recalculá.')
    review = {'hallazgo_id': identifier, 'huella': finding['huella'], 'resolucion': resolution,
              'banco_id': selected_bank['id'] if selected_bank else None, 'motivo': reason.strip(),
              'usuario_id': actor.get('user_id'), 'usuario_nombre': actor.get('user_name'), 'fecha': reviewed_at}
    # Append-only: subsequent decisions remain auditable; the latest applies.
    result.setdefault('revisiones_partidas', []).insert(0, review)
    return review
