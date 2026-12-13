# -*- coding: utf-8 -*-
import os
import time

import requests
from requests.compat import urlparse

from interlocutorc.borrador_mercancia import ErrorBorrador, preparar_borrador
from interlocutorc.borrador_servicios_qa import preparar_servicio
from interlocutorc.impuestos_borrador_qa import comparar_impuestos
from interlocutorc.resolver_entrada_qa import identificar_entrada, socio_sap


class RechazoSAP(ErrorBorrador):
    def __init__(self, respuesta):
        self.http = respuesta.status_code
        self.codigo = ''
        self.detalle = ''
        try:
            cuerpo = respuesta.json()
        except ValueError:
            cuerpo = {}
        error = cuerpo.get('error') if isinstance(cuerpo, dict) else None
        if isinstance(error, dict):
            codigo = error.get('code')
            if isinstance(codigo, (int, type(u''), str)):
                self.codigo = str(codigo)[:40] if isinstance(codigo, int) else codigo[:40]
            detalle = error.get('message')
            if isinstance(detalle, dict):
                detalle = detalle.get('value')
            if isinstance(detalle, (type(u''), str)):
                self.detalle = detalle.strip()[:2000]
        mensaje = self.detalle or u'SAP no devolvió un motivo detallado.'
        super(RechazoSAP, self).__init__(
            u'SAP rechazó la creación del borrador (HTTP {}). {}'.format(self.http, mensaje))


class LecturaSAP(ErrorBorrador):
    pass


class DocumentoExistente(ErrorBorrador):
    def __init__(self, recurso, documento):
        self.recurso = recurso
        self.documento = documento
        super(DocumentoExistente, self).__init__(
            'SAP ya tiene un documento con el proveedor y numero indicados. '
            'Revise {} (DocEntry {}).'.format(recurso, documento.get('DocEntry')))


def configuracion_qa(sociedad_esperada=None):
    base = os.environ.get('CONECTA_PILOTO_SAP_URL', '').rstrip('/')
    sociedad = os.environ.get('CONECTA_PILOTO_SAP_COMPANY', '')
    usuario = os.environ.get('CONECTA_PILOTO_SAP_USER', '')
    clave = os.environ.get('CONECTA_PILOTO_SAP_PASSWORD', '')
    if not any((base, sociedad, usuario, clave)):
        from configuracion.views import IP_SAP, SAP_CRED
        base = IP_SAP.rstrip('/')
        sociedad = SAP_CRED.get('CompanyDB', '')
        usuario = SAP_CRED.get('UserName', '')
        clave = SAP_CRED.get('Password', '')
    url = urlparse(base)
    if not (url.scheme == 'https' and url.hostname and not url.username and
            not url.password and not url.query and not url.fragment and
            url.path in ('/b1s/v1', '/b1s/v2')):
        raise ErrorBorrador('Configure la URL HTTPS de Service Layer de Calidad.')
    if sociedad != 'PCS261202' or not all((usuario, clave)) or (
            sociedad_esperada and sociedad != sociedad_esperada):
        raise ErrorBorrador('La sociedad indicada debe coincidir con la configuración del piloto de Calidad.')
    return base, sociedad, usuario, clave


def sesion_qa():
    sesion = requests.Session()
    certificado = os.environ.get('CONECTA_PILOTO_SAP_CA')
    if certificado:
        sesion.verify = certificado
    elif os.path.isfile('/etc/conecta-qa/sap-service-layer.pem'):
        sesion.verify = '/etc/conecta-qa/sap-service-layer.pem'
    return sesion


def procesar(sesion, base, sociedad, usuario, clave, factura, options, antes_de_crear=None):
    def solicitar(metodo, recurso, **kwargs):
        inicio = time.time()
        estado = None
        try:
            respuesta = sesion.request(metodo, base + '/' + recurso, timeout=(5, 25),
                                        allow_redirects=False, **kwargs)
            estado = respuesta.status_code
            return respuesta
        finally:
            if 'metricas' in options:
                options['metricas'].append({'metodo': metodo, 'recurso': recurso,
                    'http': estado, 'duracion_ms': int((time.time() - inicio) * 1000)})

    def leer(recurso, params=None):
        respuesta = solicitar('GET', recurso, params=params)
        if respuesta.status_code != 200:
            if respuesta.status_code in (401, 403):
                sesion.cookies.clear()
            raise LecturaSAP('No fue posible consultar {} en SAP (HTTP {}).'.format(
                recurso, respuesta.status_code))
        try:
            resultado = respuesta.json()
        except ValueError:
            raise LecturaSAP('SAP devolvió una respuesta de lectura inválida.')
        if not isinstance(resultado, dict):
            raise LecturaSAP('SAP devolvió una respuesta de lectura inesperada.')
        return resultado

    reutilizar = options.get('reutilizar_sesion', False)
    if not (reutilizar and sesion.cookies.get('B1SESSION')):
        auth = solicitar('POST', 'Login', json={
            'CompanyDB': sociedad, 'UserName': usuario, 'Password': clave})
        if auth.status_code != 200 or not sesion.cookies.get('B1SESSION'):
            raise LecturaSAP('Falló el inicio de sesión en SAP Calidad.')
    try:
        automatico = 'entrada' not in options
        if 'preparado' in options:
            documento = options['preparado']
        elif options.get('tipo') == 'servicio':
            documento, hallazgo = preparar_servicio(leer, factura)
        else:
            if automatico:
                proveedor, entrada, lineas_base, hallazgo = identificar_entrada(leer, factura)
            else:
                proveedor = options['proveedor']
                socio_sap(leer, factura, proveedor)
                entrada = leer('PurchaseDeliveryNotes({})'.format(options['entrada']))
                if entrada.get('DocEntry') != options['entrada']:
                    raise ErrorBorrador('SAP devolvió una referencia de entrada diferente a la solicitada.')
                lineas_base = options['linea_base']
            try:
                documento = preparar_mercancia(leer, factura, entrada, proveedor, lineas_base)
            except ErrorBorrador as error:
                if automatico and not options['crear']:
                    return {'hallazgo': hallazgo, 'bloqueo': error.args[0]}
                raise
        filtro = "CardCode eq '{}' and NumAtCard eq '{}'".format(
            documento['CardCode'].replace("'", "''"), documento['NumAtCard'].replace("'", "''"))
        if options.get('correlacion'):
            filtro_borradores = filtro + " and DocObjectCode eq '18'"
        else:
            filtro_borradores = filtro
        for recurso, condicion in (('Drafts', filtro_borradores), ('PurchaseInvoices', filtro)):
            resultados = leer(recurso, {
                '$select': 'DocEntry,DocNum,Comments', '$filter': condicion, '$top': 2}).get('value')
            if not isinstance(resultados, list):
                raise LecturaSAP('No se pudo comprobar si existe un documento duplicado.')
            if resultados:
                propio = next((fila for fila in resultados
                               if options.get('reconciliar') and recurso == 'Drafts'
                               and fila.get('Comments') == options['correlacion']), None)
                if propio:
                    id_sap = int(propio['DocEntry'])
                    resultado = leer('Drafts({})'.format(id_sap))
                    return confirmar(factura, resultado, documento, options, conservar_respuesta=True)
                raise DocumentoExistente(recurso, resultados[0])
        if options.get('reconciliar'):
            return None
        if not options['crear']:
            if automatico:
                return {'hallazgo': hallazgo, 'documento': documento}
            return documento
        if antes_de_crear is not None:
            antes_de_crear(documento)
        try:
            respuesta = solicitar('POST', 'Drafts', json=documento)
        except requests.RequestException:
            raise ErrorBorrador('Resultado incierto. Busque el documento en SAP antes de repetir.')
        if respuesta.status_code != 201:
            raise RechazoSAP(respuesta)
        try:
            resultado = respuesta.json()
        except ValueError:
            resultado = {}
        if not isinstance(resultado, dict) or not resultado.get('DocEntry'):
            raise ErrorBorrador('SAP respondió sin DocEntry. Busque el borrador antes de repetir.')
        return confirmar(factura, resultado, documento, options,
                         conservar_respuesta='preparado' in options)
    finally:
        if not reutilizar:
            try:
                solicitar('POST', 'Logout')
            except requests.RequestException:
                pass


def confirmar(factura, resultado, documento, options, conservar_respuesta=False):
    confirmado = {k: resultado.get(k) for k in ('DocEntry', 'DocNum', 'DocTotal')}
    if options.get('tipo') == 'servicio':
        if 'impuestos_xml' in factura:
            confirmado['comparacion_impuestos'] = factura['impuestos_xml']
    elif len(factura) > 10:
        comparacion = comparar_impuestos(factura[10], resultado, documento,
                                        incluir_coincidencias=True)
        confirmado['comparacion_impuestos'] = comparacion
        if comparacion.get('incompleto') or comparacion.get('hay_diferencias'):
            confirmado['aviso_impuestos'] = comparacion
    if conservar_respuesta:
        confirmado['respuesta_sap'] = resultado
    return confirmado


def preparar_mercancia(leer, factura, entrada, proveedor, lineas_base):
    moneda_sap = entrada.get('DocCurrency')
    moneda_iso = None
    if entrada.get('DocumentStatus') == 'bost_Open' and moneda_sap and moneda_sap != factura[2]:
        moneda = leer("Currencies('{}')".format(moneda_sap.replace("'", "''")),
                      {'$select': 'Code,DocumentsCode'})
        if moneda.get('Code') == moneda_sap:
            moneda_iso = moneda.get('DocumentsCode')
    return preparar_borrador(factura, entrada, proveedor, lineas_base, moneda_iso)
