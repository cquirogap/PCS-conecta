# -*- coding: utf-8 -*-
from __future__ import print_function

import json
import os
import re

import requests
from django.core.management.base import BaseCommand, CommandError
from requests.compat import urlparse

from interlocutorc.borrador_mercancia import (
    ErrorBorrador, leer_factura, preparar_borrador, verificar_proveedor,
)


class Command(BaseCommand):
    help = 'Prepara un borrador de mercancía de una entrada en SAP Calidad.'

    def add_arguments(self, parser):
        parser.add_argument('xml')
        parser.add_argument('--sociedad-qa', required=True)
        parser.add_argument('--proveedor', required=True)
        parser.add_argument('--entrada', required=True, type=int)
        parser.add_argument('--linea-base', required=True, type=int, action='append')
        parser.add_argument('--crear', action='store_true')

    def handle(self, *args, **options):
        base = os.environ.get('CONECTA_PILOTO_SAP_URL', '').rstrip('/')
        sociedad = os.environ.get('CONECTA_PILOTO_SAP_COMPANY', '')
        usuario = os.environ.get('CONECTA_PILOTO_SAP_USER', '')
        clave = os.environ.get('CONECTA_PILOTO_SAP_PASSWORD', '')
        url = urlparse(base)
        if not (url.scheme == 'https' and url.hostname and not url.username and
                not url.password and not url.query and not url.fragment and
                url.path in ('/b1s/v1', '/b1s/v2')):
            raise CommandError('Configure la URL HTTPS de Service Layer de Calidad.')
        if not all((sociedad, usuario, clave)) or sociedad != options['sociedad_qa']:
            raise CommandError('La sociedad indicada debe coincidir con la configuración del piloto de Calidad.')
        if options['entrada'] <= 0 or any(v < 0 for v in options['linea_base']):
            raise CommandError('Indique un DocEntry positivo y líneas base desde cero.')
        if not re.match(r'^[A-Za-z0-9_-]+\Z', options['proveedor']):
            raise CommandError('Indique un código SAP de proveedor válido para el piloto.')
        try:
            with open(options['xml'], 'rb') as archivo:
                xml = archivo.read(5 * 1024 * 1024 + 1)
            if len(xml) > 5 * 1024 * 1024:
                raise CommandError('El XML supera el tamaño admitido por el piloto.')
            factura = leer_factura(xml)
            with requests.Session() as sesion:
                self.procesar(sesion, base, sociedad, usuario, clave, factura, options)
        except ErrorBorrador as error:
            raise CommandError(str(error))
        except (IOError, requests.RequestException):
            raise CommandError('No se pudo leer el XML o conectar con SAP Calidad.')

    def procesar(self, sesion, base, sociedad, usuario, clave, factura, options):
        def solicitar(metodo, recurso, **kwargs):
            return sesion.request(metodo, base + '/' + recurso, timeout=(5, 25),
                                  allow_redirects=False, **kwargs)

        def leer(recurso, params=None):
            respuesta = solicitar('GET', recurso, params=params)
            if respuesta.status_code != 200:
                raise CommandError('No fue posible consultar {} en SAP (HTTP {}).'.format(
                    recurso, respuesta.status_code))
            try:
                resultado = respuesta.json()
            except ValueError:
                raise CommandError('SAP devolvió una respuesta de lectura inválida.')
            if not isinstance(resultado, dict):
                raise CommandError('SAP devolvió una respuesta de lectura inesperada.')
            return resultado

        auth = solicitar('POST', 'Login', json={
            'CompanyDB': sociedad, 'UserName': usuario, 'Password': clave})
        if auth.status_code != 200 or not sesion.cookies.get('B1SESSION'):
            raise CommandError('Falló el inicio de sesión en SAP Calidad.')
        try:
            proveedor = options['proveedor']
            socio = leer("BusinessPartners('{}')".format(proveedor), {
                '$select': 'CardCode,CardType,Valid,Frozen,FederalTaxID'})
            verificar_proveedor(factura, socio, proveedor)
            entrada = leer('PurchaseDeliveryNotes({})'.format(options['entrada']))
            if entrada.get('DocEntry') != options['entrada']:
                raise CommandError('SAP devolvió una referencia de entrada diferente a la solicitada.')
            documento = preparar_borrador(factura, entrada, proveedor, options['linea_base'])
            filtro = "CardCode eq '{}' and NumAtCard eq '{}'".format(
                documento['CardCode'].replace("'", "''"), documento['NumAtCard'].replace("'", "''"))
            for recurso in ('Drafts', 'PurchaseInvoices'):
                resultados = leer(recurso, {
                    '$select': 'DocEntry,DocNum', '$filter': filtro, '$top': 1}).get('value')
                if not isinstance(resultados, list):
                    raise CommandError('No se pudo comprobar si existe un documento duplicado.')
                if resultados:
                    raise CommandError('SAP ya tiene un documento con el proveedor y número indicados. '
                                       'Revise {} (DocEntry {}).'.format(
                                           recurso, resultados[0].get('DocEntry')))
            if not options['crear']:
                self.stdout.write(json.dumps(documento, indent=2))
                return
            try:
                respuesta = solicitar('POST', 'Drafts', json=documento)
            except requests.RequestException:
                raise CommandError('Resultado incierto. Busque el documento en SAP antes de repetir.')
            if respuesta.status_code != 201:
                raise CommandError('SAP no confirmó el borrador (HTTP {}). Revise SAP antes de repetir.'
                                   .format(respuesta.status_code))
            try:
                resultado = respuesta.json()
            except ValueError:
                resultado = {}
            if not isinstance(resultado, dict) or not resultado.get('DocEntry'):
                raise CommandError('SAP respondió sin DocEntry. Busque el borrador antes de repetir.')
            self.stdout.write(json.dumps({k: resultado.get(k) for k in ('DocEntry', 'DocNum', 'DocTotal')}))
        finally:
            try:
                solicitar('POST', 'Logout')
            except requests.RequestException:
                pass
