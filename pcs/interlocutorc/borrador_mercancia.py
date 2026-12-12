# -*- coding: utf-8 -*-
"""Piloto de factura de proveedor vinculada a una entrada de compras."""
from decimal import Decimal, InvalidOperation
import re
from xml.etree import ElementTree

INVOICE_NS = '{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}'
BASIC_NS = '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}'
AGGREGATE_NS = '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}'


class ErrorBorrador(ValueError):
    pass


def decimal_xml(valor):
    valor = (valor or '').strip()
    if not re.match(r'^[+-]?(?:[0-9]{1,20}(?:\.[0-9]{0,12})?|\.[0-9]{1,12})\Z', valor):
        raise InvalidOperation()
    return Decimal(valor)


def raiz_factura(xml):
    if b'<!DOCTYPE' in xml.upper() or b'<!ENTITY' in xml.upper() or b'\x00' in xml:
        raise ErrorBorrador('Se requiere un XML UBL sin declaraciones de entidades.')
    try:
        factura = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        raise ErrorBorrador('El XML no es válido.')
    if factura.tag != INVOICE_NS + 'Invoice':
        raise ErrorBorrador('El piloto acepta únicamente una factura UBL directa.')
    return factura


def leer_factura(xml):
    factura = raiz_factura(xml)
    basic, aggregate = BASIC_NS, AGGREGATE_NS
    numero = factura.findtext(basic + 'ID', '').strip()
    fecha = factura.findtext(basic + 'IssueDate', '').strip()
    moneda = factura.findtext(basic + 'DocumentCurrencyCode', '').strip()
    pedido = factura.findtext(aggregate + 'OrderReference/' + basic + 'ID', '').strip()
    identificacion = factura.find(aggregate + 'AccountingSupplierParty/' + aggregate +
                                  'Party/' + aggregate + 'PartyTaxScheme/' + basic + 'CompanyID')
    if identificacion is None or not identificacion.text or not identificacion.text.strip():
        raise ErrorBorrador('Falta el NIT del proveedor en el XML.')
    if not all((numero, fecha, moneda, pedido)):
        raise ErrorBorrador('La factura debe incluir número, fecha, moneda y pedido.')
    cantidades = []
    eanes = []
    precios = []
    for linea in factura.findall(aggregate + 'InvoiceLine'):
        try:
            cantidad = decimal_xml(linea.findtext(basic + 'InvoicedQuantity', ''))
        except InvalidOperation:
            raise ErrorBorrador('El XML contiene una cantidad inválida.')
        if not cantidad.is_finite() or cantidad <= 0:
            raise ErrorBorrador('Todas las cantidades deben ser positivas y finitas.')
        cantidades.append(cantidad)
        eanes.append(linea.findtext(aggregate + 'Item/' + aggregate +
                                    'StandardItemIdentification/' + basic + 'ID', '').strip())
        precio = linea.findtext(aggregate + 'Price/' + basic + 'PriceAmount', '').strip()
        try:
            valor = decimal_xml(precio) if precio else decimal_xml(
                linea.findtext(basic + 'LineExtensionAmount', '')) / cantidad
            precios.append(format(valor, 'f') if valor.is_finite() else None)
        except InvalidOperation:
            precios.append(None)
    if not cantidades:
        raise ErrorBorrador('La factura no contiene líneas.')
    vencimiento = factura.findtext(basic + 'DueDate', '').strip()
    if not vencimiento:
        vencimiento = factura.findtext(aggregate + 'PaymentMeans/' + basic + 'PaymentDueDate', '').strip()
    return (numero, fecha, moneda, cantidades, vencimiento, identificacion.text,
            identificacion.get('schemeID'), pedido, eanes, precios)


def normalizar_nit(nit):
    return ''.join(c for c in nit if c in '0123456789')


def verificar_proveedor(nit, dv, socio, proveedor):
    nit = normalizar_nit(nit)
    identificaciones = {nit}
    if dv and len(dv) == 1 and dv in '0123456789':
        identificaciones.add(nit + dv)
    if (not nit or socio.get('CardCode') != proveedor or socio.get('CardType') != 'cSupplier' or
            socio.get('Valid') != 'tYES' or socio.get('Frozen') != 'tNO' or
            normalizar_nit(socio.get('FederalTaxID') or '') not in identificaciones):
        raise ErrorBorrador('El código SAP no identifica un proveedor activo con el NIT del XML.')


def preparar_borrador(factura, entrada, proveedor, lineas_base, moneda_entrada_iso=None):
    numero, fecha, moneda, cantidades, vencimiento = factura[:5]
    if entrada.get('CardCode') != proveedor:
        raise ErrorBorrador('El proveedor de la entrada no coincide con el proveedor verificado.')
    if entrada.get('Cancelled') != 'tNO' or entrada.get('DocumentStatus') != 'bost_Open':
        raise ErrorBorrador('La entrada debe estar abierta y vigente.')
    moneda_sap = entrada.get('DocCurrency')
    if not moneda_sap or moneda not in (moneda_sap, moneda_entrada_iso):
        raise ErrorBorrador('La moneda del XML no coincide con la entrada.')
    if len(cantidades) != len(lineas_base) or len(set(lineas_base)) != len(lineas_base):
        raise ErrorBorrador('Indique una línea base distinta por cada línea del XML.')
    disponibles = {linea.get('LineNum'): linea for linea in entrada.get('DocumentLines', [])}
    lineas = []
    for numero_linea, cantidad in zip(lineas_base, cantidades):
        linea = disponibles.get(numero_linea)
        if not linea or linea.get('LineStatus') != 'bost_Open':
            raise ErrorBorrador('La línea base {} no existe o está cerrada.'.format(numero_linea))
        try:
            saldo = Decimal(str(linea.get('RemainingOpenQuantity')))
        except InvalidOperation:
            raise ErrorBorrador('SAP no informó el saldo abierto de la línea {}.'.format(numero_linea))
        if not saldo.is_finite() or saldo < cantidad:
            raise ErrorBorrador('Saldo insuficiente en la línea {}.'.format(numero_linea))
        lineas.append({'BaseType': 20, 'BaseEntry': entrada['DocEntry'],
                       'BaseLine': numero_linea, 'Quantity': format(cantidad, 'f')})
    documento = {'DocObjectCode': '18', 'CardCode': proveedor, 'NumAtCard': numero,
                 'TaxDate': fecha, 'DocCurrency': moneda_sap, 'DocumentLines': lineas}
    if vencimiento:
        documento['DocDueDate'] = vencimiento
    return documento
