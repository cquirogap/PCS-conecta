# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import json
from contextlib import contextmanager

from django.test import TestCase
from django.utils import timezone

from . import cola_borrador_qa as cola
from .borrador_mercancia import ErrorBorrador
from .models import ConexionBorradorQA, IntentoBorradorQA, SolicitudBorradorQA
from .servicio_borrador_qa import LecturaSAP


class ColaBorradorQA(TestCase):
    def setUp(self):
        self.conexion = ('https://example.invalid', 'PCS261202', 'prueba', 'prueba')
        self.puerta = ConexionBorradorQA.objects.create(sociedad=self.conexion[1])
        self.carga = {
            'version': 1, 'sociedad': self.conexion[1], 'proveedor': 'A0001',
            'referencia': 'TEST-QA', 'tipo': 'servicio', 'moneda': 'COP',
            'fecha': '2026-12-13', 'lineas': [{'descripcion': 'Servicio', 'importe': '10.12'}],
            'impuestos': {'tipo': 'servicio', 'filas': []}, 'huella_xml': 'a' * 64,
            'factura_odoo': 1, 'compania_odoo': 1,
        }
        self.carga['documento'] = cola.preparar_odoo(self.carga)
        self.fila = SolicitudBorradorQA.objects.create(clave='b' * 64, origen='odoo',
            usuario_id=1, referencia='TEST-QA', proveedor='A0001', tipo='servicio',
            solicitud=cola.json_datos(self.carga))

        @contextmanager
        def sesion():
            yield None

        original_sesion = cola.sesion_qa
        original_procesar = cola.procesar
        self.addCleanup(setattr, cola, 'sesion_qa', original_sesion)
        self.addCleanup(setattr, cola, 'procesar', original_procesar)
        cola.sesion_qa = sesion

    def test_normaliza_moneda_y_neto(self):
        documento = self.carga['documento']
        self.assertEqual(documento['DocCurrency'], '$')
        self.assertEqual(documento['DocumentLines'][0]['LineTotal'], '10.12')
        invalida = dict(self.carga, lineas=[{'descripcion': 'Servicio', 'importe': 'NaN'}])
        with self.assertRaises(ErrorBorrador):
            cola.preparar_odoo(invalida)

    def test_doble_fallo_antes_del_envio(self):
        def consulta_fallida(*args, **kwargs):
            raise LecturaSAP('SAP inaccesible')

        cola.procesar = consulta_fallida
        cola.tramitar(self.fila, self.conexion, self.puerta)
        self.assertEqual(self.fila.estado, 'verificando')
        cola.tramitar(self.fila, self.conexion, self.puerta)
        self.assertEqual(self.fila.estado, 'fallido')
        self.assertTrue(json.loads(self.fila.resultado)['reintento'])
        self.assertIsNotNone(self.puerta.proximo)
        self.assertFalse(IntentoBorradorQA.objects.exists())

    def test_concilia_una_respuesta_perdida_sin_volver_a_crear(self):
        def respuesta_perdida(sesion, base, sociedad, usuario, clave, factura, opciones, antes_de_crear):
            self.assertTrue(opciones['crear'])
            antes_de_crear(opciones['preparado'])
            raise ErrorBorrador('Respuesta perdida')

        cola.procesar = respuesta_perdida
        cola.tramitar(self.fila, self.conexion, self.puerta)
        self.assertEqual(self.fila.estado, 'conciliar')
        self.assertTrue(self.fila.enviado)
        self.assertTrue(IntentoBorradorQA.objects.exists())

        def encontrado(sesion, base, sociedad, usuario, clave, factura, opciones, antes_de_crear):
            self.assertFalse(opciones['crear'])
            self.assertTrue(opciones['reconciliar'])
            return {'DocEntry': 3, 'DocNum': 7, 'comparacion_impuestos': {'filas': []}}

        cola.procesar = encontrado
        cola.tramitar(self.fila, self.conexion, self.puerta, conciliando=True)
        self.assertEqual(self.fila.estado, 'creado')
        self.assertEqual(IntentoBorradorQA.objects.get().doc_entry, 3)

    def test_reconexion_docepulsos_y_recuperacion_manual(self):
        def desconectado(conexion):
            raise LecturaSAP('SAP inaccesible')

        def disponible(conexion):
            return None

        anterior = cola._sonda
        self.addCleanup(setattr, cola, '_sonda', anterior)
        cola._sonda = desconectado
        cola.pausar(self.puerta)
        self.assertTrue(self.puerta.proximo > timezone.now())
        for _ in range(12):
            self.assertFalse(cola.sondear(self.conexion, self.puerta))
        self.assertEqual(self.puerta.fallos, 12)
        self.assertIsNone(self.puerta.proximo)
        self.assertTrue(cola.conexion_estado(self.puerta)['pausada'])
        cola._sonda = disponible
        self.assertTrue(cola.sondear(self.conexion, self.puerta, manual=True))
        estado = cola.conexion_estado(self.puerta)
        self.assertFalse(estado['pausada'])
        self.assertEqual(estado['intentos'][-1]['origen'], 'manual')
        self.assertEqual(estado['intentos'][-1]['resultado'], 'restablecida')
