# -*- coding: utf-8 -*-
from decimal import Decimal, InvalidOperation

from interlocutorc.borrador_mercancia import AGGREGATE_NS as A, BASIC_NS as B


def leer_impuestos(raiz, solo_declarados=False):
    moneda = raiz.findtext(B + 'DocumentCurrencyCode', '').strip()

    def extraer(nodo):
        impuestos = []
        tipos = ('TaxTotal', 'WithholdingTaxTotal') if solo_declarados else ('TaxTotal',)
        for tipo in tipos:
            for total in nodo.findall(A + tipo):
                subtotales = total.findall(A + 'TaxSubtotal')
                if not subtotales and solo_declarados:
                    subtotales = [total]
                for subtotal in subtotales:
                    categoria = subtotal.find(A + 'TaxCategory')
                    if categoria is None and not solo_declarados:
                        continue
                    esquema = categoria.find(A + 'TaxScheme') if categoria is not None else None
                    if esquema is None and not solo_declarados:
                        continue
                    importe = subtotal.find(B + 'TaxAmount')
                    impuestos.append({
                        'codigo': esquema.findtext(B + 'ID', '').strip() if esquema is not None else '',
                        'nombre': esquema.findtext(B + 'Name', '').strip() if esquema is not None else '',
                        'base': subtotal.findtext(B + 'TaxableAmount', '').strip(),
                        'tasa': categoria.findtext(B + 'Percent', '').strip() if categoria is not None else '',
                        'por_unidad': subtotal.findtext(B + 'PerUnitAmount', '').strip(),
                        'importe': (importe.text or '').strip() if importe is not None else '',
                        'moneda': importe.get('currencyID', moneda) if importe is not None else moneda,
                        'retencion': tipo == 'WithholdingTaxTotal',
                    })
        return impuestos

    return {'moneda': moneda, 'documento': extraer(raiz),
            'lineas': [extraer(linea) for linea in raiz.findall(A + 'InvoiceLine')]}


def impuestos_servicio(raiz):
    declarados = leer_impuestos(raiz, solo_declarados=True)
    filas = [dict(impuesto, nivel='Documento') for impuesto in declarados['documento']]
    for indice, linea in enumerate(declarados['lineas'], 1):
        filas.extend(dict(impuesto, nivel=indice) for impuesto in linea)
    return {'tipo': 'servicio', 'filas': filas, 'moneda': declarados['moneda']}


def numero(valor):
    try:
        importe = Decimal(str(valor))
        if importe.is_finite():
            return importe
    except (ValueError, InvalidOperation):
        pass
    return None


def comparar_impuestos(xml, borrador, documento, incluir_coincidencias=False):
    extranjera = xml.get('moneda', 'COP') != 'COP'
    recibidas = borrador.get('DocumentLines')
    enviadas = documento['DocumentLines']
    if not isinstance(recibidas, list) or len(recibidas) != len(enviadas):
        return {'incompleto': True}
    por_base = {(l.get('BaseEntry'), l.get('BaseLine')): l for l in recibidas
                if isinstance(l, dict)}
    filas = []
    totales = {}

    def agregar(linea, declarado, sap):
        codigo = (declarado or sap)['codigo']
        if linea != 'Documento':
            suma = totales.setdefault(codigo, [None, None, (declarado or sap)['nombre']])
            for indice, dato in enumerate((declarado, sap)):
                importe = numero(dato['importe']) if dato else None
                if importe is not None:
                    suma[indice] = importe if suma[indice] is None else suma[indice] + importe
        valor_xml = numero(declarado['importe']) if declarado else None
        valor_sap = numero(sap['importe']) if sap else None
        delta = valor_sap - valor_xml if valor_xml is not None and valor_sap is not None else None
        tasa_xml = numero(declarado['tasa']) if declarado else None
        tasa_sap = numero(sap['tasa']) if sap else None
        base_xml = numero(declarado['base']) if declarado else None
        base_sap = numero(sap['base']) if sap else None
        diferencia = (delta is None or abs(delta) >= Decimal('0.01') or
                      (tasa_xml is not None and tasa_sap is not None and tasa_xml != tasa_sap) or
                      (base_xml is not None and base_sap is not None and
                       abs(base_xml - base_sap) >= Decimal('0.01')))
        filas.append({'codigo': codigo, 'linea': linea, 'xml': declarado, 'sap': sap, 'delta': delta,
                      'diferencia': diferencia})

    for indice, base in enumerate(enviadas):
        origen = (base['BaseEntry'], base['BaseLine'])
        linea = por_base.get(origen)
        if linea is None:
            return {'incompleto': True}
        codigo_sap = linea.get('TaxCode') or linea.get('VatGroup') or ''
        iva = codigo_sap.startswith(('IVA', 'ISACM')) or linea.get('VatGroup') == 'IVA'
        importe = linea.get('TaxTotal')
        base_sap = linea.get('LineTotal')
        if extranjera:
            neto = numero(linea.get('NetTaxAmountFC'))
            ajuste = numero(linea.get('TotalEqualizationTaxFC'))
            importe = neto + (ajuste or Decimal('0')) if neto is not None else None
            base_sap = linea.get('RowTotalFC')
        aplicados = []
        if codigo_sap or numero(importe) not in (None, 0):
            aplicados.append({
                'codigo': '01' if iva else codigo_sap,
                'nombre': 'IVA' if iva else 'Impuesto SAP',
                'codigo_sap': codigo_sap, 'base': base_sap,
                'tasa': linea.get('TaxPercentagePerRow'), 'importe': importe,
            })
        declarados = xml['lineas'][indice] if indice < len(xml['lineas']) else []
        for declarado in declarados:
            sap = next((i for i in aplicados if i['codigo'] == declarado['codigo']), None)
            if sap:
                aplicados.remove(sap)
            agregar(indice + 1, declarado, sap)
        for sap in aplicados:
            agregar(indice + 1, None, sap)

    # Un tributo sin desglose por linea solo se compara a nivel de documento.
    codigos_lineas = {i['codigo'] for linea in xml['lineas'] for i in linea}
    for tributo in xml['documento']:
        if tributo['codigo'] in codigos_lineas:
            continue
        codigo = tributo['codigo']
        suma = totales.get(codigo)
        aplicado = suma[1] if suma else None
        filas = [fila for fila in filas if not (fila['xml'] is None and
                                                fila['sap']['codigo'] == codigo)]
        sap = {'codigo': codigo, 'nombre': tributo['nombre'], 'importe': aplicado,
               'codigo_sap': '', 'base': None, 'tasa': None} if aplicado is not None else None
        agregar('Documento', tributo, sap)
        totales[codigo] = [numero(tributo['importe']), aplicado, tributo['nombre']]
    for tributo in xml['documento']:
        codigo = tributo['codigo']
        if codigo in codigos_lineas:
            suma = totales[codigo]
            valor = numero(tributo['importe'])
            if valor is not None and suma[1] is not None and abs(valor - suma[1]) >= Decimal('0.01'):
                agregar('Documento', tributo, {'codigo': codigo, 'nombre': tributo['nombre'],
                        'importe': suma[1], 'codigo_sap': '', 'base': None, 'tasa': None})
            suma[0] = valor
    diferencias = {fila['codigo'] for fila in filas if fila['diferencia']}
    if not diferencias and not incluir_coincidencias:
        return None
    orden = sorted(totales, key=lambda codigo: (codigo not in diferencias, codigo))
    resumen = [{'codigo': codigo, 'nombre': totales[codigo][2],
                'xml': totales[codigo][0], 'sap': totales[codigo][1],
                'diferencia': codigo in diferencias} for codigo in orden]
    return {'filas': filas, 'totales': resumen, 'hay_diferencias': bool(diferencias),
            'moneda': xml.get('moneda') or documento['DocCurrency'], 'factura': documento['NumAtCard'],
            'entradas': sorted({l['BaseEntry'] for l in enviadas})}
