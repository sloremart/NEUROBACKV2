"""
Tarifas que faltaban en el Excel de honorarios y que la nómina sí paga (cruce con la nómina de octubre 2026,
pedidas por el usuario 2026-12-11). Se crean como tarifas 'Manual' para TODAS las entidades (no se borran al
reimportar el Excel) y se pueden editar en la pestaña Tarifas. No modifica ninguna tarifa existente.

  Ismael Martínez Flechas (9): 881511 eco testicular con doppler $80.000 · 881362 eco tejidos blandos de abdomen
      con doppler $64.437 · 882294 doppler de flujo sanguíneo en masas $64.437
  Ana Eleonora Rojas (21): 881435 eco obstétrica con evaluación de circulación placentaria y fetal $47.000
  María Ligia Rivero (7): 1005927-3 RX cadera comparativa y 1005927-4 RX rodillas comparativas $6.500

Uso: python manage.py tarifas_manuales
"""

from decimal import Decimal

from django.core.management.base import BaseCommand

from controlfacturacion.models import TarifaHonorario

TARIFAS = [
    (9, '881511', 'ECOGRAFÍA TESTICULAR CON ANÁLISIS DOPPLER', 80000),
    (9, '881362', 'ECOGRAFÍA DE TEJIDOS BLANDOS DE ABDOMEN CON ANÁLISIS DOPPLER', 64437),
    (9, '882294', 'ECOGRAFÍA DOPPLER CON EVALUACIÓN DE FLUJO SANGUÍNEO EN MASAS', 64437),
    (21, '881435', 'ECOGRAFÍA OBSTÉTRICA CON EVALUACIÓN DE CIRCULACIÓN PLACENTARIA Y FETAL', 47000),
    (7, '1005927-3', 'RADIOGRAFÍA DE CADERA COMPARATIVA', 6500),
    (7, '1005927-4', 'RADIOGRAFÍA DE RODILLAS COMPARATIVAS POSICIÓN VERTICAL', 6500),
]


class Command(BaseCommand):
    help = "Crea las tarifas que faltaban y que la nómina paga (no cambia las existentes)"

    def handle(self, *args, **o):
        from controlfacturacion.views_auditoria import medicos_zeus
        nombres = {m['codigo']: m['nombre'] for m in medicos_zeus()}
        for cod, cups, descripcion, valor in TARIFAS:
            existente = TarifaHonorario.objects.filter(cod_medico=cod, cups=cups, activo=True).exclude(area='Manual')
            if existente.exists():
                self.stdout.write(f"Ya existe (no se toca): {nombres.get(cod, cod)} · {cups}")
                continue
            _, creada = TarifaHonorario.objects.update_or_create(
                area='Manual', cod_medico=cod, cups=cups, grupo='TODOS',
                defaults={'encabezado': nombres.get(cod, ''), 'medico': nombres.get(cod, ''),
                          'descripcion': descripcion, 'tipo': 'FIJO', 'valor': Decimal(valor), 'por_unidad': False,
                          'activo': True, 'texto_original': 'Nómina octubre 2026 (2026-12-11)'})
            self.stdout.write(f"{'Creada' if creada else 'Actualizada'}: {nombres.get(cod, cod)} · {cups} · ${valor:,}")
