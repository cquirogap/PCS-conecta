# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import InvalidOperation

import requests
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.encoding import force_text

from interlocutorc.borrador_mercancia import ErrorBorrador, decimal_xml
from interlocutorc.models import ConexionBorradorQA, IntentoBorradorQA, SolicitudBorradorQA
from interlocutorc.servicio_borrador_qa import (
    DocumentoExistente, LecturaSAP, RechazoSAP, configuracion_qa, procesar, sesion_qa,
)

ACTIVOS = ('pendiente', 'verificando', 'enviado', 'conciliar')
TERMINALES = ('creado', 'impuestos', 'existente', 'fallido', 'incierto')
ESTADOS = ACTIVOS + TERMINALES


def json_datos(datos):
    return json.dumps(datos, cls=DjangoJSONEncoder, sort_keys=True)


def clave_documento(sociedad, documento):
    datos = [sociedad, documento['CardCode'].upper(), documento['NumAtCard'].upper()]
    return hashlib.sha256(json.dumps(datos).encode('utf-8')).hexdigest()


@contextmanager
def turno_sap():
    # Apache y el trabajo programado de Calidad usan el mismo archivo de bloqueo.
    ruta = os.environ.get('CONECTA_BORRADOR_LOCK', '/var/lock/conecta-borradores/pcs261202.lock')
    fd = os.open(ruta, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o660)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError) as error:
            if error.errno not in (11, 13, 35):
                raise
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def texto(dato, maximo):
    if not isinstance(dato, (str, type(u''))):
        raise ValueError()
    valor = dato.strip()
    if not valor or len(valor) > maximo or any(ord(c) < 32 for c in valor):
        raise ValueError()
    return valor


def entero(dato, minimo):
    if isinstance(dato, bool) or not isinstance(dato, (int, type(u''), str)):
        raise ValueError()
    valor = int(dato)
    if not minimo <= valor <= 2147483647:
        raise ValueError()
    return valor


def fecha(dato):
    dato = texto(dato, 10)
    if datetime.strptime(dato, '%Y-%m-%d').strftime('%Y-%m-%d') != dato:
        raise ValueError()
    return dato


def preparar_odoo(carga):
    try:
        if carga['version'] != 1 or carga['sociedad'] != 'PCS261202':
            raise ValueError()
        tipo = carga['tipo']
        proveedor = texto(carga['proveedor'], 32)
        moneda = texto(carga['moneda'], 3)
        if not re.match(r'^[A-Za-z0-9_.-]+\Z', proveedor) or not re.match(r'^[A-Z]{3}\Z', moneda):
            raise ValueError()
        doc = {'DocObjectCode': '18', 'CardCode': proveedor,
               'NumAtCard': texto(carga['referencia'], 100), 'TaxDate': fecha(carga['fecha']),
               'DocDate': fecha(carga['fecha']), 'DocumentLines': []}
        if carga.get('vencimiento'):
            doc['DocDueDate'] = fecha(carga['vencimiento'])
        lineas = carga['lineas']
        if not isinstance(lineas, list) or not 1 <= len(lineas) <= 500:
            raise ValueError()
        if tipo == 'servicio' and proveedor.startswith('A'):
            doc.update(DocType='dDocument_Service', DocCurrency={'COP': '$'}.get(moneda, moneda))
            for linea in lineas:
                importe = decimal_xml(texto(linea['importe'], 33))
                if importe <= 0:
                    raise ValueError()
                doc['DocumentLines'].append({'ItemDescription': texto(linea['descripcion'], 200),
                                             'LineTotal': format(importe, 'f')})
        elif tipo == 'mercancia':
            moneda_sap = texto(carga['moneda_sap'], 3)
            if moneda_sap not in (moneda, {'COP': '$'}.get(moneda)):
                raise ValueError()
            doc['DocCurrency'] = moneda_sap
            bases = set()
            for linea in lineas:
                base = (entero(linea['entrada'], 1), entero(linea['linea'], 0))
                cantidad = decimal_xml(texto(linea['cantidad'], 33))
                if base in bases or cantidad <= 0:
                    raise ValueError()
                bases.add(base)
                doc['DocumentLines'].append({'BaseType': 20, 'BaseEntry': base[0], 'BaseLine': base[1],
                                             'Quantity': format(cantidad, 'f')})
        else:
            raise ValueError()
        impuestos = carga['impuestos']
        if tipo == 'mercancia':
            if not isinstance(impuestos['lineas'], list) or len(impuestos['lineas']) != len(lineas):
                raise ValueError()
            grupos = impuestos['lineas'] + [impuestos['documento']]
        else:
            grupos = [impuestos['filas']]
        if any(not isinstance(grupo, list) or any(
            not isinstance(fila, dict) or not {'codigo', 'nombre', 'importe', 'base', 'tasa'}.issubset(fila)
            for fila in grupo) for grupo in grupos):
            raise ValueError()
        if not re.match(r'^[a-f0-9]{64}\Z', texto(carga['huella_xml'], 64)):
            raise ValueError()
        entero(carga['factura_odoo'], 1)
        entero(carga['compania_odoo'], 1)
        return doc
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise ErrorBorrador('La factura no tiene datos validados suficientes para solicitar el borrador.')


def contrato_solicitud(fila):
    datos = json.loads(fila.resultado or '{}')
    datos.pop('respuesta_sap', None)
    return dict(datos, clave=fila.clave, estado=fila.estado, intentos=json.loads(fila.intentos))


def evento(fila, etapa, resultado, origen='automatico', detalle=''):
    historial = json.loads(fila.intentos)
    historial.append({'fecha': timezone.now().isoformat(), 'origen': origen, 'etapa': etapa,
                      'resultado': resultado, 'detalle': detalle})
    fila.intentos = json_datos(historial)


def finalizar(fila, estado, resultado, etapa, origen='automatico'):
    fila.estado = estado
    fila.resultado = json_datos(resultado)
    fila.doc_num = resultado.get('DocNum')
    evento(fila, etapa, estado, origen, resultado.get('mensaje', ''))
    fila.save()


def _sonda(conexion):
    base, sociedad, usuario, clave = conexion
    with sesion_qa() as sesion:
        r = sesion.post(base + '/Login', json={'CompanyDB': sociedad, 'UserName': usuario,
                                               'Password': clave}, timeout=(5, 20),
                        allow_redirects=False)
        if r.status_code != 200 or not sesion.cookies.get('B1SESSION'):
            raise LecturaSAP('SAP no aceptó la comprobación de conexión.')
        try:
            sesion.post(base + '/Logout', timeout=(5, 10), allow_redirects=False)
        except requests.RequestException:
            pass


def conexion_estado(puerta):
    return {'tramo': 'Conecta–SAP', 'intentos': json.loads(puerta.historial),
            'pausada': bool(puerta.proximo or puerta.fallos >= 12), 'sociedad': puerta.sociedad}


def sondear(conexion, puerta, manual=False):
    eventos = json.loads(puerta.historial)
    intento = puerta.fallos + 1
    detalle = ''
    try:
        _sonda(conexion)
    except (requests.RequestException, LecturaSAP):
        detalle = 'SAP no respondió a la comprobación de conexión.'
        puerta.fallos = min(12, intento)
        puerta.proximo = timezone.now() + timedelta(minutes=10) if puerta.fallos < 12 else None
    else:
        puerta.fallos = 0
        puerta.proximo = None
    eventos.append({'fecha': timezone.now().isoformat(), 'origen': 'manual' if manual else 'automatico',
                    'numero': intento, 'resultado': 'sin conexión' if detalle else 'restablecida',
                    'detalle': detalle})
    puerta.historial = json_datos(eventos)
    puerta.save()
    return not detalle


def pausar(puerta):
    if not puerta.proximo and puerta.fallos < 12:
        puerta.proximo = timezone.now() + timedelta(minutes=10)
        puerta.save(update_fields=['proximo'])


def procesar_turno(manual=False, objetivo=None, sesion=None):
    conexion = configuracion_qa()
    with turno_sap() as libre:
        puerta, _ = ConexionBorradorQA.objects.get_or_create(sociedad=conexion[1])
        if not libre:
            return conexion_estado(puerta)
        ahora = timezone.now()
        pendientes = SolicitudBorradorQA.objects.filter(estado__in=ACTIVOS)
        if manual or (puerta.proximo and puerta.proximo <= ahora and pendientes.exists()):
            sondear(conexion, puerta, manual)
        if puerta.proximo or puerta.fallos >= 12:
            return conexion_estado(puerta)
        if manual:
            if objetivo:
                objetivo.refresh_from_db()
            if objetivo and objetivo.estado in ('enviado', 'conciliar', 'incierto'):
                tramitar(objetivo, conexion, puerta, conciliando=True, manual=True)
            return conexion_estado(puerta)
        # Un corte del proceso después de reservar obliga a conciliar.
        fila = pendientes.filter(Q(estado='enviado') | Q(proximo__lte=ahora, estado='conciliar')).order_by('pk').first()
        if fila:
            tramitar(fila, conexion, puerta, conciliando=True, sesion=sesion)
        else:
            fila = pendientes.filter(proximo__lte=ahora, estado__in=('pendiente', 'verificando')).order_by('pk').first()
            if fila:
                tramitar(fila, conexion, puerta, sesion=sesion)
        return dict(conexion_estado(puerta), procesada=bool(fila))


def tramitar(fila, conexion, puerta, conciliando=False, manual=False, sesion=None):
    origen = 'manual' if manual else 'automatico'
    carga = json.loads(fila.solicitud)
    doc = json.loads(fila.enviado) if conciliando else carga['documento']
    correlacion = 'Conecta QA ' + fila.clave
    doc['Comments'] = correlacion
    tipo = fila.tipo
    factura = {'impuestos_xml': carga['impuestos']} if tipo == 'servicio' else [None] * 10 + [carga['impuestos']]
    clave = clave_documento(conexion[1], doc)

    if not conciliando:
        existente = IntentoBorradorQA.objects.filter(clave=clave, doc_entry__isnull=False).first()
        if existente:
            previo = SolicitudBorradorQA.objects.filter(proveedor__iexact=fila.proveedor,
                referencia__iexact=fila.referencia, estado__in=('creado', 'impuestos')).order_by('-pk').first()
            finalizar(fila, 'existente', {'DocEntry': existente.doc_entry,
                'DocNum': previo.doc_num if previo else None, 'recurso': 'Drafts',
                'codigo': 'SAP_DOCUMENTO_EXISTENTE', 'mensaje': 'Conecta ya registró el borrador SAP.'}, 'duplicados')
            return

    def antes(documento):
        with transaction.atomic():
            reserva, nueva = IntentoBorradorQA.objects.get_or_create(clave=clave,
                                       defaults={'usuario_id': fila.usuario_id})
            if not nueva:
                if reserva.doc_entry:
                    raise DocumentoExistente('Drafts', {'DocEntry': reserva.doc_entry})
                raise ErrorBorrador('Existe una reserva previa para esta referencia. Revise en SAP.')
            fila.enviado = json_datos(documento)
            fila.ejecutado = timezone.now()
            fila.estado = 'enviado'
            evento(fila, 'creacion', 'enviado')
            fila.save()

    metricas = []

    def solicitar_borrador(sesion_activa):
        return procesar(sesion_activa, *(conexion + (
            factura, {'preparado': doc, 'tipo': tipo, 'crear': not conciliando,
                      'correlacion': correlacion, 'reconciliar': conciliando,
                      'reutilizar_sesion': sesion is not None, 'metricas': metricas})),
            **{'antes_de_crear': antes})

    try:
        if sesion is not None:
            resultado = solicitar_borrador(sesion)
        else:
            with sesion_qa() as sesion_individual:
                resultado = solicitar_borrador(sesion_individual)
    except DocumentoExistente as e:
        finalizar(fila, 'existente', dict(e.documento, recurso=e.recurso,
                  codigo='SAP_DOCUMENTO_EXISTENTE', mensaje=force_text(e.args[0])),
                  'conciliacion' if conciliando else 'duplicados', origen)
    except RechazoSAP as e:
        if e.http != 400 or not (e.codigo and e.detalle):
            diferir_conciliacion(fila, e.detalle or force_text(e.args[0]))
            return
        with transaction.atomic():
            IntentoBorradorQA.objects.filter(clave=clave, doc_entry__isnull=True).delete()
            corregible = e.codigo == '-4006' or 'tipo de cambio' in e.detalle.lower()
            finalizar(fila, 'fallido', {'codigo': 'SAP_TIPO_CAMBIO' if corregible else 'SAP_RECHAZO',
                'codigo_sap': e.codigo, 'http': e.http, 'mensaje': e.detalle, 'reintento': corregible},
                'creacion', origen)
    except (requests.RequestException, LecturaSAP):
        if conciliando:
            diferir_conciliacion(fila, 'No fue posible conciliar con SAP.', origen, realizada=True)
            if fila.verificaciones >= 2:
                # Tras una caída se vuelve a conciliar una vez recuperada la sociedad.
                fila.estado = 'conciliar'
                fila.save(update_fields=['estado'])
                pausar(puerta)
        else:
            fila.errores_lectura += 1
            mensaje = ('Se perdió la conexión con SAP y no pudimos comprobar si ya existe '
                       'una factura o un borrador con esta referencia. No se envió ninguna solicitud de creación.')
            if fila.errores_lectura >= 2:
                finalizar(fila, 'fallido', {'codigo': 'SAP_SIN_CONEXION', 'mensaje': mensaje,
                                           'reintento': True}, 'duplicados')
                pausar(puerta)
            else:
                fila.proximo = timezone.now() + timedelta(seconds=20)
                finalizar(fila, 'verificando', {'mensaje': mensaje}, 'duplicados')
    except ErrorBorrador as e:
        if fila.estado == 'enviado' or conciliando:
            diferir_conciliacion(fila, force_text(e.args[0]), origen, realizada=conciliando)
        else:
            finalizar(fila, 'fallido', {'codigo': 'SAP_REVISION', 'mensaje': force_text(e.args[0])}, 'duplicados')
    else:
        if resultado:
            with transaction.atomic():
                IntentoBorradorQA.objects.filter(clave=clave).update(doc_entry=resultado['DocEntry'])
                revisar = resultado.get('aviso_impuestos') or (
                    tipo == 'servicio' and resultado['comparacion_impuestos'].get('filas'))
                finalizar(fila, 'impuestos' if revisar else 'creado', resultado,
                          'conciliacion' if conciliando else 'creacion', origen)
        else:
            diferir_conciliacion(fila, 'SAP aún no muestra un borrador con esta referencia.', origen, realizada=True)

    finally:
        if metricas:
            historial = json.loads(fila.intentos)
            historial[-1]['llamadas_sap'] = metricas
            fila.intentos = json_datos(historial)
            fila.save(update_fields=['intentos'])


def diferir_conciliacion(fila, mensaje, origen='automatico', realizada=False):
    if realizada:
        fila.verificaciones += 1
    fila.proximo = timezone.now() + timedelta(seconds=60 if fila.verificaciones else 30)
    finalizar(fila, 'incierto' if fila.verificaciones >= 2 else 'conciliar', {
        'codigo': 'SAP_RESULTADO_INCIERTO',
        'mensaje': (mensaje + (' Verifique manualmente en SAP antes de repetir.' if fila.verificaciones >= 2
                                else ' Conecta comprobará el resultado automáticamente.'))},
        'conciliacion', origen)
