# -*- coding: utf-8 -*-
import hashlib
import json
import time
import uuid
from decimal import Decimal

import requests
from django import forms
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.utils.encoding import force_text
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from interlocutorc.borrador_mercancia import ErrorBorrador, leer_factura, raiz_factura
from interlocutorc.borrador_servicios_qa import leer_factura_servicio
from interlocutorc.impuestos_borrador_qa import leer_impuestos
from interlocutorc.models import HistorialBorradorQA, IntentoBorradorQA, Permisos, Usuarios_datos
from interlocutorc.servicio_borrador_qa import RechazoSAP, configuracion_qa, procesar, sesion_qa


TIPOS_FACTURA = (('mercancia', 'Con pedido'), ('servicio', 'De servicio'))
ESTADOS_HISTORIAL = ('En proceso', 'Borrador creado', 'Rechazado por SAP',
                     'No enviado', 'Por verificar', 'Sin detalle previo')


class FormularioBorrador(forms.Form):
    tipo = forms.ChoiceField(label='Tipo de factura', initial='mercancia',
                             choices=TIPOS_FACTURA)
    xml = forms.FileField(label='Factura XML')

    def leer(self):
        xml = self.cleaned_data['xml']
        if xml.size > 5 * 1024 * 1024:
            raise ErrorBorrador('El XML supera el tamaño admitido por el piloto.')
        contenido = xml.read()
        if self.cleaned_data['tipo'] == 'servicio':
            return leer_factura_servicio(contenido)
        factura = list(leer_factura(contenido))
        factura[3] = [format(cantidad, 'f') for cantidad in factura[3]]
        return factura + [leer_impuestos(raiz_factura(contenido))]


@transaction.non_atomic_requests
@login_required
@never_cache
@csrf_protect
@require_http_methods(['GET', 'POST'])
def piloto_borrador(request):
    if not request.user.is_staff:
        return HttpResponseForbidden('Acceso reservado a usuarios de administración de Conecta.')
    if request.get_host().split(':')[0].lower() != 'pruebanv.pcsocial.org':
        return HttpResponseForbidden('La prueba está habilitada únicamente en Conecta Calidad.')

    contexto = {
        'formulario': FormularioBorrador(),
        'permisos': Permisos.objects.filter(usuario_id=request.user.pk).first(),
        'permiso_usuario': Usuarios_datos.objects.filter(usuario_id=request.user.pk).first(),
    }
    if request.method == 'POST':
        try:
            ejecutar_prueba(request, contexto)
        except (ErrorBorrador, requests.RequestException) as error:
            contexto['error'] = (force_text(error.args[0]) if isinstance(error, ErrorBorrador) else
                                 'No fue posible conectar con SAP Calidad.')
    contexto['pestana'] = 'historial' if request.GET.get('pestana') == 'historial' else 'pruebas'
    if contexto['pestana'] == 'historial':
        cargar_historial(request, contexto)
    return render(request, 'piloto_borrador_mercancia.html', contexto)


def cargar_historial(request, contexto):
    consulta = request.GET.get('buscar', '').strip()[:100]
    tipo = request.GET.get('tipo', '')
    estado = request.GET.get('estado', '')
    intentos = HistorialBorradorQA.objects.filter(usuario_id=request.user.pk)
    if consulta:
        criterio = (Q(referencia__icontains=consulta) | Q(proveedor_sap__icontains=consulta) |
                    Q(entrada_sap__icontains=consulta))
        if len(consulta) <= 10 and all(c in '0123456789' for c in consulta):
            numero = int(consulta)
            if numero <= 2147483647:
                criterio |= Q(doc_entry=numero) | Q(numero_sap=numero)
        intentos = intentos.filter(criterio)
    if tipo in dict(TIPOS_FACTURA):
        intentos = intentos.filter(tipo=tipo)
    if estado in ESTADOS_HISTORIAL:
        intentos = intentos.filter(estado=estado)
    historial = Paginator(intentos.order_by('-creado', '-pk'), 20)
    try:
        pagina = historial.page(request.GET.get('pagina', 1))
    except (EmptyPage, PageNotAnInteger):
        pagina = historial.page(1)
    parametros = request.GET.copy()
    seleccion = parametros.pop('impuestos', [''])[-1]
    if seleccion and len(seleccion) <= 10 and all(c in '0123456789' for c in seleccion):
        intento = next((fila for fila in pagina if str(fila.pk) == seleccion), None)
        if intento and intento.comparacion_impuestos:
            contexto.update(comparacion_guardada=json.loads(intento.comparacion_impuestos),
                            intento_impuestos=intento)
    contexto['consulta_impuestos'] = parametros.urlencode()
    parametros.pop('pagina', None)
    contexto.update(historial=pagina, buscar=consulta, tipo_filtro=tipo, estado_filtro=estado,
                    tipos_historial=TIPOS_FACTURA, estados_historial=ESTADOS_HISTORIAL,
                    filtros_historial=parametros.urlencode())


def ejecutar_prueba(request, contexto):
    accion = request.POST.get('accion')
    if accion == 'vista_previa':
        request.session.pop('borrador_mercancia_qa', None)
        formulario = FormularioBorrador(request.POST, request.FILES)
        contexto['formulario'] = formulario
        if not formulario.is_valid():
            return
        factura = formulario.leer()
        tipo = formulario.cleaned_data['tipo']
        conexion = configuracion_qa()
        resultado = consultar_sap(conexion, factura, tipo, crear=False)
        contexto.update(hallazgo=resultado['hallazgo'], sociedad=conexion[1])
        if tipo == 'servicio':
            contexto['impuestos_servicio'] = factura.get('impuestos_xml')
        if resultado.get('bloqueo'):
            contexto['bloqueo'] = force_text(resultado['bloqueo'])
            return
        documento = resultado['documento']
        token = uuid.uuid4().hex
        request.session['borrador_mercancia_qa'] = {
            'token': token, 'vence': time.time() + 600, 'usuario': request.user.pk,
            'sociedad': conexion[1], 'factura': factura, 'tipo': tipo,
            'documento': documento, 'entrada_sap': resultado['hallazgo'].get('numero_entrada', ''),
        }
        contexto.update(documento=documento, token=token, sociedad=conexion[1])
        return

    if accion != 'crear':
        raise ErrorBorrador('Seleccione una acción válida.')
    vista = request.session.get('borrador_mercancia_qa') or {}
    if (not vista.get('token') or vista.get('token') != request.POST.get('token') or
            vista.get('usuario') != request.user.pk or vista.get('vence', 0) < time.time()):
        raise ErrorBorrador('La vista previa expiró. Cargue de nuevo el XML.')
    del request.session['borrador_mercancia_qa']
    conexion = configuracion_qa(vista['sociedad'])
    clave = hashlib.sha256(json.dumps([
        conexion[1], vista['documento']['CardCode'].upper(),
        vista['documento']['NumAtCard'].upper(),
    ]).encode('utf-8')).hexdigest()
    intento = []

    def reservar(documento):
        if documento != vista['documento']:
            raise ErrorBorrador('El documento cambió. Genere una nueva vista previa.')
        registro, reservado = IntentoBorradorQA.objects.get_or_create(
            clave=clave, defaults={'usuario_id': request.user.pk})
        if not reservado:
            if registro.doc_entry:
                raise ErrorBorrador('El piloto ya registró el borrador SAP {}.'.format(registro.doc_entry))
            raise ErrorBorrador('Ya hay un intento registrado. Revise en SAP antes de repetir.')
        intento.append(registro)

    tipo = vista.get('tipo', 'mercancia')
    historial = HistorialBorradorQA.objects.create(
        usuario_id=request.user.pk, referencia=vista['documento']['NumAtCard'][:100], tipo=tipo,
        proveedor_sap=vista['documento']['CardCode'][:32],
        entrada_sap=str(vista.get('entrada_sap') or '')[:64])
    try:
        from interlocutorc.cola_borrador_qa import turno_sap
        with turno_sap() as libre:
            if not libre:
                raise ErrorBorrador('SAP está procesando otra factura. Genere una nueva vista previa en unos segundos.')
            resultado = consultar_sap(conexion, vista['factura'], tipo,
                                       crear=True, antes_de_crear=reservar)
    except RechazoSAP as error:
        rechazo_confirmado = error.http == 400 and bool(error.codigo and error.detalle)
        historial.estado = 'Rechazado por SAP' if rechazo_confirmado else 'Por verificar'
        historial.error_http = error.http
        historial.error_codigo = error.codigo
        historial.detalle = error.detalle or force_text(error.args[0])
        with transaction.atomic():
            historial.save(update_fields=['estado', 'error_http', 'error_codigo', 'detalle'])
            if rechazo_confirmado and intento:
                IntentoBorradorQA.objects.filter(pk=intento[0].pk, doc_entry__isnull=True).delete()
        raise
    except (ErrorBorrador, requests.RequestException) as error:
        historial.estado = 'Por verificar' if intento else 'No enviado'
        historial.detalle = (force_text(error.args[0]) if isinstance(error, ErrorBorrador)
                             else 'No fue posible conectar con SAP Calidad.')
        historial.save(update_fields=['estado', 'detalle'])
        raise
    registro = intento[0]
    with transaction.atomic():
        registro.doc_entry = resultado['DocEntry']
        registro.save(update_fields=['doc_entry'])
        historial.estado = 'Borrador creado'
        historial.doc_entry = resultado['DocEntry']
        historial.numero_sap = resultado.get('DocNum')
        if resultado.get('aviso_impuestos'):
            historial.detalle = 'Revise los impuestos del borrador en SAP.'
        if resultado.get('comparacion_impuestos') is not None:
            historial.comparacion_impuestos = json.dumps(
                resultado['comparacion_impuestos'], cls=DjangoJSONEncoder)
        historial.save(update_fields=['estado', 'doc_entry', 'numero_sap', 'detalle',
                                       'comparacion_impuestos'])
    contexto['resultado'] = resultado


def consultar_sap(conexion, factura, tipo, crear, antes_de_crear=None):
    datos = factura
    if tipo == 'mercancia':
        datos = list(factura)
        datos[3] = [Decimal(valor) for valor in datos[3]]
    argumentos = {'crear': crear, 'tipo': tipo}
    with sesion_qa() as sesion:
        return procesar(sesion, *(conexion + (datos, argumentos)),
                        **{'antes_de_crear': antes_de_crear})
