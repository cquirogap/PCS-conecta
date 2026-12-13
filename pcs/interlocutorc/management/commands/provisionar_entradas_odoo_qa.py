# -*- coding: utf-8 -*-
from django.core.management.base import BaseCommand, CommandError
from interlocutorc.servicio_borrador_qa import configuracion_qa, sesion_qa

CODIGO = 'ApiValidarEntMercanciaOdooV2'


class Command(BaseCommand):
    help = 'Crea la consulta versionada de entradas para Odoo en SAP Calidad.'

    def handle(self, *args, **options):
        base, sociedad, usuario, clave = configuracion_qa()
        recurso = "SQLQueries('{}')".format(CODIGO)

        def llamar(metodo, ruta, **kwargs):
            return sesion.request(metodo, base + '/' + ruta, timeout=(5, 25),
                                  allow_redirects=False, **kwargs)

        with sesion_qa() as sesion:
            login = llamar('POST', 'Login', json={
                'CompanyDB': sociedad, 'UserName': usuario, 'Password': clave})
            if login.status_code != 200:
                raise CommandError('SAP Calidad no aceptó el inicio de sesión.')
            try:
                origen = llamar('GET', "SQLQueries('ApiValidarEntMercancia')")
                if origen.status_code != 200:
                    raise CommandError('No se pudo leer la consulta actual.')
                datos = origen.json()
                ancla = 'GR."DocNum" AS "EntradaMercancia"'
                sql = datos['SqlText']
                if sql.count(ancla) != 1:
                    raise CommandError('La definición de la consulta requiere revisión.')
                sql = sql.replace(ancla, ancla + ', GR."DocEntry" AS "EntradaDocEntry", '
                                  'GR."DocCur" AS "EntradaMoneda"', 1)
                actual = llamar('GET', recurso)
                if actual.status_code == 200 and actual.json().get('SqlText', '').strip() == sql.strip():
                    return
                if actual.status_code != 404:
                    raise CommandError('La consulta V2 ya existe o SAP no permitió verificarla.')
                creada = llamar('POST', 'SQLQueries', json={
                    'SqlCode': CODIGO, 'SqlName': 'Entradas de mercancia para Odoo V2',
                    'SqlText': sql})
                if creada.status_code != 201:
                    raise CommandError('SAP no registró la consulta V2 (HTTP {}).'.format(creada.status_code))
            finally:
                llamar('POST', 'Logout')
