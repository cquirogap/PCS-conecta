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
from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from interlocutorc.borrador_mercancia import ErrorBorrador, leer_factura
from interlocutorc.models import IntentoBorradorQA, Permisos, Usuarios_datos
from interlocutorc.servicio_borrador_qa import configuracion_qa, procesar, sesion_qa


class FormularioBorrador(forms.Form):
    xml = forms.FileField(label='Factura XML')
    proveedor = forms.RegexField(label='Código SAP del proveedor', regex=r'^[A-Za-z0-9_-]+\Z',
                                 max_length=30)
    entrada = forms.IntegerField(label='Identificador interno de la entrada (DocEntry)', min_value=1)
    lineas = forms.RegexField(label='Líneas de la entrada en orden del XML',
                              regex=r'^[0-9]+(?: *, *[0-9]+)*\Z', max_length=200,
                              help_text='Sepáralas con comas. La primera línea de SAP puede ser 0.')

    def leer(self):
        datos = self.cleaned_data
        xml = datos['xml']
        if xml.size > 5 * 1024 * 1024:
            raise ErrorBorrador('El XML supera el tamaño admitido por el piloto.')
        factura = list(leer_factura(xml.read()))
        factura[3] = [format(cantidad, 'f') for cantidad in factura[3]]
        return factura, {
            'proveedor': datos['proveedor'],
            'entrada': datos['entrada'],
            'linea_base': [int(valor) for valor in datos['lineas'].split(',')],
        }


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
            contexto['error'] = (str(error) if isinstance(error, ErrorBorrador) else
                                 'No fue posible conectar con SAP Calidad.')
    return render(request, 'piloto_borrador_mercancia.html', contexto)


def ejecutar_prueba(request, contexto):
    accion = request.POST.get('accion')
    if accion == 'vista_previa':
        request.session.pop('borrador_mercancia_qa', None)
        formulario = FormularioBorrador(request.POST, request.FILES)
        contexto['formulario'] = formulario
        if not formulario.is_valid():
            return
        factura, opciones = formulario.leer()
        conexion = configuracion_qa()
        documento = consultar_sap(conexion, factura, opciones, crear=False)
        token = uuid.uuid4().hex
        request.session['borrador_mercancia_qa'] = {
            'token': token, 'vence': time.time() + 600, 'usuario': request.user.pk,
            'sociedad': conexion[1], 'factura': factura, 'opciones': opciones,
            'documento': documento,
        }
        contexto.update(documento=documento, token=token, sociedad=conexion[1])
        return

    if accion != 'crear':
        raise ErrorBorrador('Seleccione una acción válida.')
    vista = request.session.get('borrador_mercancia_qa') or {}
    if (vista.get('token') != request.POST.get('token') or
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

    resultado = consultar_sap(conexion, vista['factura'], vista['opciones'],
                               crear=True, antes_de_crear=reservar)
    registro = intento[0]
    registro.doc_entry = resultado['DocEntry']
    registro.save(update_fields=['doc_entry'])
    contexto['resultado'] = resultado


def consultar_sap(conexion, factura, opciones, crear, antes_de_crear=None):
    datos = list(factura)
    datos[3] = [Decimal(valor) for valor in datos[3]]
    argumentos = dict(opciones, crear=crear)
    with sesion_qa() as sesion:
        return procesar(sesion, *(conexion + (datos, argumentos)),
                        **{'antes_de_crear': antes_de_crear})
