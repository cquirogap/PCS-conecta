# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import re
from decimal import Decimal, InvalidOperation

from interlocutorc.borrador_mercancia import ErrorBorrador, verificar_proveedor


def filas_sap(leer, recurso, params):
    respuesta = leer(recurso, params)
    datos = respuesta.get('value')
    if (not isinstance(datos, list) or not all(isinstance(fila, dict) for fila in datos) or
            respuesta.get('odata.nextLink') or respuesta.get('@odata.nextLink')):
        raise ErrorBorrador('SAP devolvió una lista incompleta. Revise el pedido antes de continuar.')
    return datos


def socio_sap(leer, factura, proveedor):
    if not re.match(r'^[A-Za-z0-9_-]+\Z', proveedor):
        raise ErrorBorrador('El pedido no devolvió un código de proveedor válido.')
    socio = leer("BusinessPartners('{}')".format(proveedor), {
        '$select': 'CardCode,CardType,Valid,Frozen,FederalTaxID'})
    verificar_proveedor(factura[5], factura[6], socio, proveedor)
    return socio


def cantidad_sap(valor):
    try:
        numero = Decimal(str(valor))
        return numero if numero.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def identificar_entrada(leer, factura):
    pedido, eanes, precios = factura[7:10]
    if not re.match(r'^[0-9]{1,15}\Z', pedido):
        raise ErrorBorrador('El pedido del XML debe ser un número válido de SAP.')
    if any(not re.match(r'^[0-9]{8,14}\Z', ean) for ean in eanes):
        raise ErrorBorrador('Cada línea del XML debe tener un EAN válido para buscar su entrada.')
    if len(set(eanes)) != len(eanes):
        raise ErrorBorrador('El XML repite un EAN. La prueba necesita una correspondencia única por línea.')
    if any(precio is None for precio in precios):
        raise ErrorBorrador('El XML debe informar el precio unitario o el importe neto de cada línea.')

    pedidos = filas_sap(leer, "SQLQueries('ApiConsultaPedido')/List", {'pedido': str(int(pedido))})
    proveedores = {fila.get('CodigoProveedor') for fila in pedidos}
    if len(proveedores) != 1 or not all(proveedores):
        raise ErrorBorrador('SAP no encontró un proveedor único para el pedido {}.'.format(pedido))
    proveedor = next(iter(proveedores))
    socio_sap(leer, factura, proveedor)
    recibidas = filas_sap(leer, "SQLQueries('ApiValidarEntMercancia')/List",
                         {'pedido': str(int(pedido)), 'code_proveedor': "'{}'".format(proveedor)})

    referencias = []
    for ean, cantidad, precio in zip(eanes, factura[3], precios):
        candidatas = [fila for fila in recibidas
                      if (fila.get('CodigoEAN') or '').strip() == ean
                      and cantidad_sap(fila.get('CantRecibida')) == cantidad]
        precios_sap = [(fila, cantidad_sap(fila.get('PrecioRecibida'))) for fila in candidatas]
        candidatas = [fila for fila, precio_sap in precios_sap if precio_sap is not None
                      and abs(precio_sap - Decimal(precio)) < Decimal('0.000000001')]
        if len(candidatas) != 1:
            raise ErrorBorrador(
                'EAN {}. SAP devolvió {} coincidencias para la cantidad {} y el precio {} del XML. '
                'Se necesita una coincidencia por línea.'.format(ean, len(candidatas), cantidad, precio))
        referencias.append(candidatas[0])
    if len(referencias) != len(recibidas):
        raise ErrorBorrador('La consulta de entrada trae productos adicionales a los del XML.')

    numeros = {str(fila.get('EntradaMercancia')) for fila in referencias}
    if len(numeros) != 1:
        raise ErrorBorrador('El XML corresponde a varias entradas. Esta prueba admite una sola entrada.')
    numero = next(iter(numeros))
    if not re.match(r'^[0-9]{1,15}\Z', numero):
        raise ErrorBorrador('SAP no informó el número de entrada de mercancía.')
    entradas = filas_sap(leer, 'PurchaseDeliveryNotes', {
        '$select': 'DocEntry,DocNum', '$filter': "DocNum eq {} and CardCode eq '{}'".format(
            int(numero), proveedor), '$top': 2})
    if len(entradas) != 1 or not entradas[0].get('DocEntry'):
        raise ErrorBorrador('SAP no devolvió una entrada única para el número {}.'.format(numero))
    doc_entry = entradas[0]['DocEntry']
    entrada = leer('PurchaseDeliveryNotes({})'.format(doc_entry))
    if entrada.get('DocEntry') != doc_entry or entrada.get('CardCode') != proveedor:
        raise ErrorBorrador('La entrada de SAP no coincide con el proveedor o la referencia consultada.')
    lineas_sap = entrada.get('DocumentLines')
    if not isinstance(lineas_sap, list):
        raise ErrorBorrador('SAP no devolvió las líneas de la entrada {}.'.format(numero))
    lineas_base = []
    vinculos = []
    for ean, cantidad, referencia in zip(eanes, factura[3], referencias):
        articulo = referencia.get('ItemCode')
        numero_linea = referencia.get('LineaEntrada')
        coincidencias = [linea for linea in lineas_sap if articulo and linea.get('ItemCode') == articulo
                         and cantidad_sap(linea.get('Quantity')) == cantidad]
        if numero_linea is not None:
            coincidencias = [linea for linea in coincidencias
                             if str(linea.get('LineNum')) == str(numero_linea)]
        if len(coincidencias) != 1 or coincidencias[0].get('LineNum') is None:
            raise ErrorBorrador('No se pudo identificar una sola línea de entrada para el EAN {}.'.format(ean))
        linea = coincidencias[0]
        lineas_base.append(linea['LineNum'])
        vinculos.append({'ean': ean, 'articulo': articulo,
                         'descripcion': (linea.get('ItemDescription') or '').strip(),
                         'linea': linea['LineNum'],
                         'cantidad': format(cantidad, 'f'), 'saldo': linea.get('RemainingOpenQuantity'),
                         'estado': 'Abierta' if linea.get('LineStatus') == 'bost_Open' else 'Cerrada'})
    hallazgo = {'factura': factura[0], 'moneda': factura[2], 'pedido': pedido,
                'proveedor': proveedor, 'numero_entrada': numero, 'doc_entry': doc_entry,
                'lineas': vinculos}
    return proveedor, entrada, lineas_base, hallazgo
