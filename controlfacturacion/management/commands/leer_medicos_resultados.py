"""
Lee el médico que firma los RESULTADOS de las admisiones de un mes (auditoría de honorarios, mes vencido).

    python manage.py leer_medicos_resultados                      # mes anterior
    python manage.py leer_medicos_resultados --periodo 2026-10
    python manage.py leer_medicos_resultados --admision 34102 --forzar
    python manage.py leer_medicos_resultados --periodo 2026-11 --sin-medico   # relee los que quedaron sin médico
    python manage.py leer_medicos_resultados --periodo 2026-11 --paciente     # relee los que tomaron al paciente
"""

import os

from django.core.management.base import BaseCommand

from controlfacturacion.services import honorarios as h
from controlfacturacion.services import cantidad_resultado as cres
from controlfacturacion.services import medico_resultado as mres


class Command(BaseCommand):
    help = 'Lee el médico que firma los RESULTADOS de las admisiones del mes (auditoría de honorarios)'

    def add_arguments(self, parser):
        parser.add_argument('--periodo', default='', help='YYYY-MM (por defecto el mes anterior)')
        parser.add_argument('--admision', type=int, nargs='*', help='Solo estas admisiones')
        parser.add_argument('--forzar', action='store_true', help='Vuelve a leer los ya leídos')
        parser.add_argument('--sin-medico', action='store_true',
                            help='Vuelve a leer solo los leídos en los que no se identificó el médico')
        parser.add_argument('--paciente', action='store_true',
                            help='Vuelve a leer los leídos con un médico cuyo nombre coincide con el del paciente')

    def handle(self, *args, **o):
        # Prioridad baja: convertir PDFs a imagen usa CPU; el servidor web y Zeus van primero
        if hasattr(os, 'nice'):
            try:
                os.nice(10)
            except OSError:
                pass
        from controlfacturacion.views_auditoria import _lineas_zeus
        if o['admision']:
            estudios = set(o['admision'])
            electro = estudios
        else:
            periodo = o['periodo'] or h.periodo_anterior()
            lineas = _lineas_zeus(periodo)
            estudios = {l['estudio'] for l in lineas}
            electro = {l['estudio'] for l in lineas if cres.es_electro(l['cod_servicio'])}
            self.stdout.write(f'{periodo}: {len(estudios)} admisiones')
            self.stdout.flush()

        def progreso(hechos, total):
            if hechos % 50 == 0 or hechos == total:
                self.stdout.write(f'  {hechos}/{total}')
                self.stdout.flush()   # avance visible aunque la salida vaya a un archivo (docker exec -d)

        conteo = mres.procesar(estudios, forzar=o['forzar'], progreso=progreso, sin_medico=o['sin_medico'],
                                paciente=o['paciente'])
        self.stdout.write(self.style.SUCCESS(
            f"Resultados: {conteo['archivos']} | leídos ahora: {conteo['leidos']} | sin médico identificado: "
            f"{conteo['sin_medico']} | errores: {conteo['errores']}"))
        # Electrodiagnóstico: cuántos nervios / extremidades trae el resultado
        c = cres.procesar(electro, forzar=o['forzar'], progreso=progreso)
        self.stdout.write(self.style.SUCCESS(
            f"Cantidades de electrodiagnóstico: {c['archivos']} resultados | leídos ahora: {c['leidos']} | "
            f"errores: {c['errores']}"))
        if o['admision']:
            for e, x in sorted(cres.por_estudio(estudios).items()):
                self.stdout.write(f"  {e}: cantidades en el resultado {x}")
            for e, x in sorted(mres.medicos_por_estudio(estudios).items()):
                self.stdout.write(f"  {e}: médicos {sorted(x['cods'])} | leído: {' | '.join(x['nombres'])}")
