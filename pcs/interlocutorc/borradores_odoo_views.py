# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import json
import re
import uuid
from datetime import datetime, timedelta

import requests
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator, InvalidPage
from django.db import transaction
from django.db.models import Case, Count, Max, Q, When
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.encoding import force_text
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from interlocutorc.borrador_mercancia import AGGREGATE_NS, BASIC_NS, ErrorBorrador, raiz_factura
from interlocutorc.cola_borrador_qa import (
    ESTADOS, conexion_estado, contrato_solicitud, evento, json_datos, preparar_odoo, procesar_turno,
)
from interlocutorc.models import ConexionBorradorQA, Permisos, SolicitudBorradorQA, Usuarios_datos
from interlocutorc.piloto_borrador_views import FormularioBorrador, consultar_sap
from interlocutorc.servicio_borrador_qa import LecturaSAP, configuracion_qa

HOST_QA = 'pruebanv.pcsocial.org'
GRUPO_API = 'Integracion Odoo Borradores QA'
ESTADOS_UI = dict(zip(ESTADOS, (
    'Pendiente', 'Comprobando duplicados', 'Creando borrador', 'Verificando resultado',
    'Borrador creado', 'Borrador creado · Revisar impuestos', 'Documento existente en SAP',
    'Borrador no creado', 'Resultado por verificar',
)))
ESTADOS_UI.update(revision='Vista previa', bloqueado='Por clasificar o corregir')


def es_calidad(request):
    return request.get_host().split(':')[0].lower() == HOST_QA


class BorradoresOdoo(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super(BorradoresOdoo, self).initial(request, *args, **kwargs)
        if not es_calidad(request) or not request.user.groups.filter(name=GRUPO_API).exists():
            raise PermissionDenied()

    def get(self, request, clave=None):
        if not clave:
            return Response(conexion_estado(ConexionBorradorQA.objects.get_or_create(sociedad='PCS261202')[0]))
        fila = get_object_or_404(SolicitudBorradorQA, origen='odoo', usuario_id=request.user.pk, clave=clave)
        return Response(contrato_solicitud(fila))

    def post(self, request, clave=None):
        if int(request.META.get('CONTENT_LENGTH') or 0) > 512 * 1024:
            return Response({'mensaje': 'La solicitud supera 512 KiB.'}, status=413)
        datos = request.data
        if not isinstance(datos, dict):
            return Response({'mensaje': 'Se requiere un objeto JSON.'}, status=400)
        if datos.get('accion') == 'verificar':
            fila = None if not clave else get_object_or_404(
                SolicitudBorradorQA, origen='odoo', usuario_id=request.user.pk, clave=clave)
            return Response(procesar_turno(manual=True, objetivo=fila))
        if clave:
            with transaction.atomic():
                fila = get_object_or_404(SolicitudBorradorQA, origen='odoo', usuario_id=request.user.pk, clave=clave)
                resultado = contrato_solicitud(fila)
                nonce = datos.get('nonce')
                if not isinstance(nonce, (str, type(u''))) or not re.match(r'^[a-f0-9]{32}\Z', nonce):
                    return Response({'mensaje': 'Identificador de reintento inválido.'}, status=400)
                if any(i.get('detalle') == nonce and i['etapa'] == 'solicitud'
                       for i in resultado['intentos']):
                    return Response(resultado)
                if datos.get('accion') != 'reintentar' or fila.estado != 'fallido' or not resultado.get('reintento'):
                    return Response(resultado, status=409)
                evento(fila, 'solicitud', 'reintento', 'manual', nonce)
                cambiadas = SolicitudBorradorQA.objects.filter(pk=fila.pk, estado='fallido').update(
                    estado='pendiente', resultado='', enviado='', proximo=timezone.now(),
                    errores_lectura=0, verificaciones=0, intentos=fila.intentos)
                fila.refresh_from_db()
            return Response(contrato_solicitud(fila), status=202 if cambiadas else 409)
        clave = datos.get('clave')
        if not isinstance(clave, (str, type(u''))) or not re.match(r'^[a-f0-9]{64}\Z', clave):
            return Response({'mensaje': 'La clave de solicitud es inválida.'}, status=400)
        try:
            documento = preparar_odoo(datos)
        except ErrorBorrador as error:
            return Response({'codigo': 'SAP_DATOS_INCOMPLETOS', 'mensaje': force_text(error.args[0])}, status=400)
        datos = dict(datos, documento=documento)
        solicitud = json_datos(datos)
        fila, creada = SolicitudBorradorQA.objects.get_or_create(clave=clave, defaults={
            'usuario_id': request.user.pk, 'origen': 'odoo', 'referencia': documento['NumAtCard'],
            'proveedor': documento['CardCode'], 'tipo': datos['tipo'], 'solicitud': solicitud,
        })
        if fila.usuario_id != request.user.pk or fila.origen != 'odoo' or fila.solicitud != solicitud:
            return Response({'codigo': 'SAP_CLAVE_EN_USO', 'mensaje': 'La clave corresponde a otra solicitud.'}, status=409)
        return Response(contrato_solicitud(fila), status=202 if creada else 200)


def contexto_menu(request):
    return {'permisos': Permisos.objects.filter(usuario_id=request.user.pk).first(),
            'permiso_usuario': Usuarios_datos.objects.filter(usuario_id=request.user.pk).first()}


@login_required
@never_cache
@require_safe
def seguimiento_odoo(request, pk=None):
    if not es_calidad(request) or not request.user.is_staff:
        return HttpResponseForbidden()
    filas = SolicitudBorradorQA.objects.filter(origen='odoo').order_by('-pk')
    contexto = contexto_menu(request)
    filtros = request.GET.copy()
    filtros.pop('pagina', None)
    contexto.update(filtros=filtros.urlencode(), consulta=request.GET.urlencode(),
                    estados=[(codigo, ESTADOS_UI[codigo]) for codigo in ESTADOS])
    if pk:
        fila = get_object_or_404(filas, pk=pk)
        payload = json.loads(fila.solicitud)
        payload.pop('documento', None)
        resultado = contrato_solicitud(fila)
        contexto.update(fila=fila, estado_actual=ESTADOS_UI[fila.estado], resultado=resultado,
                        recibido=json.dumps(payload, ensure_ascii=False, indent=2),
                        enviado=json.dumps(json.loads(fila.enviado or '{}'), ensure_ascii=False, indent=2),
                        respuesta=json.dumps(json.loads(fila.resultado or '{}'), ensure_ascii=False, indent=2))
    else:
        buscar = filtros.get('buscar', '').strip()[:100]
        tipo = filtros.get('tipo')
        estado = filtros.get('estado')
        desde = filtros.get('desde')
        if buscar:
            predicado = Q(referencia__icontains=buscar) | Q(proveedor__icontains=buscar)
            if re.match(r'^[0-9]{1,9}\Z', buscar):
                predicado |= Q(doc_num=int(buscar))
            filas = filas.filter(predicado)
        if tipo in ('mercancia', 'servicio'):
            filas = filas.filter(tipo=tipo)
        if estado in ESTADOS_UI:
            filas = filas.filter(estado=estado)
        if desde:
            try:
                fecha_desde = datetime.strptime(desde, '%Y-%m-%d').date()
            except ValueError:
                fecha_desde = None
            if fecha_desde:
                filas = filas.filter(creado__date__gte=fecha_desde)
        paginador = Paginator(filas, 25)
        try:
            pagina = paginador.page(request.GET.get('pagina', 1))
        except InvalidPage:
            pagina = paginador.page(1)
        contexto.update(pagina=pagina, buscar=buscar, tipo=tipo, estado=estado, desde=desde,
                        filas=[(f, ESTADOS_UI[f.estado]) for f in pagina])
    return render(request, 'borradores_odoo_qa.html', contexto)


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def lote_manual_sap(request, lote=None):
    if not es_calidad(request) or not request.user.is_staff:
        return HttpResponseForbidden()
    contexto = contexto_menu(request)
    if request.method == 'POST' and lote:
        if request.POST.get('accion') == 'verificar':
            procesar_turno(manual=True)
        elif request.POST.get('accion') == 'confirmar':
            SolicitudBorradorQA.objects.filter(origen='lote', lote=lote, usuario_id=request.user.pk,
                estado='revision', creado__gte=timezone.now() - timedelta(hours=1)).update(estado='pendiente')
        return redirect('borradores-lote-qa', lote=lote)
    if request.method == 'POST':
        archivos = request.FILES.getlist('xml')
        if not 1 <= len(archivos) <= 10 or sum(a.size for a in archivos) > 10 * 1024 * 1024:
            contexto['error'] = 'Selecciona de uno a diez XML, hasta 10 MiB en total.'
        else:
            lote = uuid.uuid4().hex
            conexion = configuracion_qa()
            for archivo in archivos:
                preparar_archivo(archivo, lote, conexion, request.user.pk)
            return redirect('borradores-lote-qa', lote=lote)
    lotes = SolicitudBorradorQA.objects.filter(origen='lote', usuario_id=request.user.pk)
    if lote:
        filas = list(lotes.filter(lote=lote).order_by('pk'))
        if not filas:
            raise Http404()
        for f in filas:
            f.nombre_xml = json.loads(f.solicitud).get('archivo')
        contexto.update(lote=lote, filas=[(f, ESTADOS_UI[f.estado], contrato_solicitud(f)) for f in filas],
                        confirmar=any(f.estado == 'revision' for f in filas),
                        activa=any(f.estado in ESTADOS[:4] for f in filas))
    elif request.method == 'GET' and request.GET.get('vista') == 'seguimiento':
        lotes = lotes.order_by().values('lote').annotate(
            fecha=Max('creado'),
            archivos=Count('pk'),
            en_cola=Count(Case(When(estado__in=ESTADOS[:4], then=1))),
            creados=Count(Case(When(estado__in=('creado', 'impuestos'), then=1))),
        ).order_by('-fecha', '-lote')
        paginador = Paginator(lotes, 20)
        try:
            pagina = paginador.page(request.GET.get('pagina', 1))
        except InvalidPage:
            pagina = paginador.page(1)
        contexto.update(seguimiento=True, pagina=pagina)
    return render(request, 'borradores_lote_qa.html', contexto)


def preparar_archivo(archivo, lote, conexion, usuario_id):
    tipo = ''
    origen = {'archivo': archivo.name}
    doc = {}
    try:
        if archivo.size > 5 * 1024 * 1024:
            raise ErrorBorrador('El XML supera 5 MiB.')
        raiz = raiz_factura(archivo.read())
        archivo.seek(0)
        tipo = 'mercancia' if raiz.findtext(AGGREGATE_NS + 'OrderReference/' + BASIC_NS + 'ID', '').strip() else 'servicio'
        formulario = FormularioBorrador({'tipo': tipo}, {'xml': archivo})
        if not formulario.is_valid():
            raise ErrorBorrador('No se pudo validar el archivo XML.')
        factura = formulario.leer()
        vista = consultar_sap(conexion, factura, tipo, crear=False)
        if vista.get('bloqueo'):
            raise ErrorBorrador(vista['bloqueo'])
        doc = vista['documento']
        origen.update(documento=doc, impuestos=factura['impuestos_xml'] if tipo == 'servicio' else factura[10])
        estado, resultado = 'revision', {}
    except (requests.RequestException, LecturaSAP):
        estado, resultado = 'bloqueado', {'mensaje': 'SAP no respondió. Vuelva a revisar este XML cuando se restablezca la conexión.'}
    except ErrorBorrador as e:
        estado, resultado = 'bloqueado', {'mensaje': force_text(e.args[0])}
    SolicitudBorradorQA.objects.create(clave=uuid.uuid4().hex, lote=lote, usuario_id=usuario_id,
        origen='lote', referencia=doc.get('NumAtCard') or archivo.name[:100], tipo=tipo if doc else '',
        proveedor=doc.get('CardCode', ''), solicitud=json_datos(origen), estado=estado,
        resultado=json_datos(resultado))
