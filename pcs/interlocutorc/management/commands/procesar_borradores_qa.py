import requests
from django.core.management.base import BaseCommand
from interlocutorc.cola_borrador_qa import procesar_turno
from interlocutorc.servicio_borrador_qa import configuracion_qa, sesion_qa


class Command(BaseCommand):
    help = 'Procesa turnos secuenciales de borradores pendientes en SAP Calidad.'

    def handle(self, *args, **options):
        base = configuracion_qa()[0]
        with sesion_qa() as sesion:
            try:
                for _ in range(5):
                    if not procesar_turno(sesion=sesion).get('procesada'):
                        break
            finally:
                if sesion.cookies.get('B1SESSION'):
                    try:
                        sesion.post(base + '/Logout', timeout=(5, 10), allow_redirects=False)
                    except requests.RequestException:
                        pass
