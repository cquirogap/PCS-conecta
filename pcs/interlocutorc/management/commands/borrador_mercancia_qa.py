# -*- coding: utf-8 -*-
from __future__ import print_function

import json
import re

import requests
from django.core.management.base import BaseCommand, CommandError

from interlocutorc.borrador_mercancia import ErrorBorrador, leer_factura
from interlocutorc.servicio_borrador_qa import configuracion_qa, procesar, sesion_qa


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
        if options['entrada'] <= 0 or any(v < 0 for v in options['linea_base']):
            raise CommandError('Indique un DocEntry positivo y líneas base desde cero.')
        if not re.match(r'^[A-Za-z0-9_-]+\Z', options['proveedor']):
            raise CommandError('Indique un código SAP de proveedor válido para el piloto.')
        try:
            conexion = configuracion_qa(options['sociedad_qa'])
            with open(options['xml'], 'rb') as archivo:
                xml = archivo.read(5 * 1024 * 1024 + 1)
            if len(xml) > 5 * 1024 * 1024:
                raise CommandError('El XML supera el tamaño admitido por el piloto.')
            factura = leer_factura(xml)
            with sesion_qa() as sesion:
                resultado = procesar(sesion, *(conexion + (factura, options)))
            self.stdout.write(json.dumps(resultado, indent=2))
        except ErrorBorrador as error:
            raise CommandError(str(error))
        except (IOError, requests.RequestException):
            raise CommandError('No se pudo leer el XML o conectar con SAP Calidad.')
