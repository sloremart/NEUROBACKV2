import os
import sys

from django.apps import AppConfig


class ControlfacturacionConfig(AppConfig):
    name = 'controlfacturacion'

    def ready(self):
        # Al arrancar el servidor se precalcula la auditoría de honorarios del mes vencido, para que la primera
        # consulta no espere ~20 s. Solo en el proceso que atiende (runserver hijo), no en tests ni comandos
        if 'runserver' in sys.argv and os.environ.get('RUN_MAIN') == 'true':
            from .views_auditoria import precalentar_auditoria
            precalentar_auditoria()
