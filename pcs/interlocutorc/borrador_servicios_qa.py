# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import re
from datetime import datetime
from decimal import InvalidOperation

from interlocutorc.borrador_mercancia import (
    AGGREGATE_NS as CAC, BASIC_NS as CBC, ErrorBorrador, decimal_xml,
    normalizar_nit, raiz_factura, verificar_proveedor,
)
from interlocutorc.resolver_entrada_qa import filas_sap
from interlocutorc.impuestos_borrador_qa import impuestos_servicio


def leer_factura_servicio(xml):
    raiz = raiz_factura(xml)
    for etiqueta in ('OrderReference', 'AdditionalDocumentReference'):
        if (raiz.findtext(CAC + etiqueta + '/' + CBC + 'ID', '') or '').strip():
            raise ErrorBorrador('El XML trae una referencia de pedido. Revise el tipo de factura.')
    numero = raiz.findtext(CBC + 'ID', '').strip()
    fecha = raiz.findtext(CBC + 'IssueDate', '').strip()
    moneda = raiz.findtext(CBC + 'DocumentCurrencyCode', '').strip()
    identificacion = raiz.find(CAC + 'AccountingSupplierParty/' + CAC + 'Party/' +
                               CAC + 'PartyTaxScheme/' + CBC + 'CompanyID')
    nit = (identificacion.text or '').strip() if identificacion is not None else ''
    if not numero or not fecha or not re.match(r'^[A-Z]{3}\Z', moneda) or not normalizar_nit(nit):
        raise ErrorBorrador('El servicio requiere número de factura, fecha, moneda y NIT.')
    try:
        if datetime.strptime(fecha, '%Y-%m-%d').strftime('%Y-%m-%d') != fecha:
            raise ValueError()
    except ValueError:
        raise ErrorBorrador('La fecha de emisión del XML es inválida.')
    vencimiento = (raiz.findtext(CBC + 'DueDate', '').strip() or
                   raiz.findtext(CAC + 'PaymentMeans/' + CBC + 'PaymentDueDate', '').strip())
    if vencimiento:
        try:
            if datetime.strptime(vencimiento, '%Y-%m-%d').strftime('%Y-%m-%d') != vencimiento:
                raise ValueError()
        except ValueError:
            raise ErrorBorrador('La fecha de vencimiento del XML es inválida.')
    lineas = []
    for i, linea in enumerate(raiz.findall(CAC + 'InvoiceLine'), 1):
        descripciones = linea.findall(CAC + 'Item/' + CBC + 'Description')
        descripcion = ' '.join((d.text or '').strip() for d in descripciones).strip()
        if not descripcion:
            descripcion = linea.findtext(CAC + 'Item/' + CBC + 'Name', '').strip()
        if not descripcion:
            raise ErrorBorrador('La línea {} del XML no tiene descripción de servicio.'.format(i))
        try:
            importe = decimal_xml(linea.findtext(CBC + 'LineExtensionAmount', ''))
        except InvalidOperation:
            raise ErrorBorrador('La línea {} del XML no tiene un importe neto válido.'.format(i))
        if importe <= 0:
            raise ErrorBorrador('El importe neto de la línea {} debe ser positivo.'.format(i))
        lineas.append({'descripcion': descripcion, 'importe': format(importe, 'f')})
    if not lineas:
        raise ErrorBorrador('El XML no contiene líneas de servicio.')
    return {'numero': numero, 'fecha': fecha, 'vencimiento': vencimiento, 'moneda': moneda,
            'nit': nit, 'dv': identificacion.get('schemeID'), 'lineas': lineas,
            'impuestos_xml': impuestos_servicio(raiz)}


def literal_odata(texto):
    return "'{}'".format(texto.replace("'", "''"))


def preparar_servicio(leer, factura):
    nit = normalizar_nit(factura['nit'])
    variantes = {factura['nit'], nit}
    dv = factura['dv']
    if dv and len(dv) == 1 and dv in '0123456789':
        variantes.update((nit + dv, nit + '-' + dv))
    filtro_nit = ' or '.join('FederalTaxID eq ' + literal_odata(v) for v in sorted(variantes))
    socios = filas_sap(leer, 'BusinessPartners', {
        '$select': 'CardCode,CardType,Valid,Frozen,FederalTaxID',
        '$filter': ("CardType eq 'cSupplier' and startswith(CardCode,'A') "
                    "and Valid eq 'tYES' and Frozen eq 'tNO' and ({})").format(filtro_nit),
        '$top': 2})
    if len(socios) != 1 or not socios[0].get('CardCode'):
        raise ErrorBorrador('SAP no encontró un proveedor activo de código A único para el NIT del XML.')
    socio = socios[0]
    proveedor = socio['CardCode']
    verificar_proveedor(factura['nit'], dv, socio, proveedor)
    if not proveedor.upper().startswith('A'):
        raise ErrorBorrador('El código SAP del proveedor no empieza por A. Revise el tipo de factura.')
    cod = literal_odata(factura['moneda'])
    monedas = filas_sap(leer, 'Currencies', {
        '$select': 'Code,DocumentsCode',
        '$filter': 'Code eq {} or DocumentsCode eq {}'.format(cod, cod), '$top': 2})
    if len(monedas) != 1 or not monedas[0].get('Code'):
        raise ErrorBorrador('La moneda del XML no corresponde a una única moneda SAP.')
    documento = {
        'DocObjectCode': '18', 'DocType': 'dDocument_Service', 'CardCode': proveedor,
        'NumAtCard': factura['numero'], 'DocDate': factura['fecha'], 'TaxDate': factura['fecha'],
        'DocCurrency': monedas[0]['Code'],
        'DocumentLines': [{'ItemDescription': l['descripcion'], 'LineTotal': l['importe']}
                          for l in factura['lineas']],
    }
    if factura['vencimiento']:
        documento['DocDueDate'] = factura['vencimiento']
    hallazgo = {'tipo': 'servicio', 'factura': factura['numero'], 'proveedor': proveedor,
                'moneda': factura['moneda'], 'lineas': factura['lineas']}
    return documento, hallazgo
