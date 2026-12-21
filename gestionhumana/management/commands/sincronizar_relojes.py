"""Lee los relojes biométricos y guarda las marcaciones nuevas en GE (solo lectura del reloj).

Cron sugerido en el servidor (cada hora):
  0 * * * * cd /opt/dockers/GedocumentalV2/NEUROBACKV2 && docker compose exec -T web python manage.py sincronizar_relojes
"""
from django.core.management.base import BaseCommand

from gestionhumana import biometrico


class Command(BaseCommand):
    help = 'Sincroniza las marcaciones de los relojes biométricos ZKTeco (solo lectura).'

    def add_arguments(self, parser):
        parser.add_argument('--dispositivo', choices=list(biometrico.DISPOSITIVOS), action='append',
                            help='Solo este reloj (se puede repetir). Por defecto, todos.')

    def handle(self, *args, **opts):
        for log in biometrico.sincronizar('cron', opts.get('dispositivo')):
            linea = (f'{log.dispositivo}: {log.estado} · leídos {log.leidos} · nuevos {log.nuevos} · '
                     f'sin contrato {log.sin_contrato}' + (f' · {log.detalle}' if log.detalle else ''))
            self.stdout.write(self.style.SUCCESS(linea) if log.estado == 'OK' else self.style.ERROR(linea))
