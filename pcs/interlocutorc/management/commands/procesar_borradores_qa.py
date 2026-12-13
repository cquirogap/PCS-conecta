from django.core.management.base import BaseCommand
from interlocutorc.cola_borrador_qa import procesar_turno


class Command(BaseCommand):
    help = 'Procesa un turno de borradores pendientes en SAP Calidad.'

    def handle(self, *args, **options):
        procesar_turno()
