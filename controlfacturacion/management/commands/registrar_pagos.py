"""
Registra como PAGADAS en un mes las líneas que se pagaron fuera del sistema (nómina armada con la factura del
médico), para que el control de pagos de estudios del sueño no las vuelva a pagar en otro mes.

    python manage.py registrar_pagos controlfacturacion/datos/pagos_sueno_2026-10.json
    python manage.py registrar_pagos controlfacturacion/datos/pagos_sueno_2026-10.json --aplicar

Sin --aplicar solo muestra lo que haría. No toca líneas que ya tengan una decisión del auditor en otro mes.
"""

import json
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from controlfacturacion.models import AuditoriaLinea


class Command(BaseCommand):
    help = 'Marca como pagadas en un mes las líneas de un archivo de pagos (JSON)'

    def add_arguments(self, parser):
        parser.add_argument('archivo')
        parser.add_argument('--aplicar', action='store_true', help='Guarda los cambios (sin esto solo simula)')

    def handle(self, *args, **o):
        with open(o['archivo'], encoding='utf-8') as f:
            datos = json.load(f)
        periodo = datos['periodo']
        nota = f"Pagado en la nómina de {periodo} ({datos.get('fuente', 'factura del médico')})"
        existentes = {d.sis_deta_id: d for d in AuditoriaLinea.objects.filter(
            sis_deta_id__in=[p['sis_deta_id'] for p in datos['pagos']])}
        nuevas, actualizadas, omitidas = 0, 0, []
        with transaction.atomic():
            for p in datos['pagos']:
                d = existentes.get(p['sis_deta_id'])
                if d and d.periodo != periodo and d.estado != 'PENDIENTE':
                    omitidas.append((p['estudio'], d.periodo, d.estado))   # ya la tomó otra auditoría
                    continue
                if d is None:
                    d = AuditoriaLinea(sis_deta_id=p['sis_deta_id'])
                    nuevas += 1
                else:
                    actualizadas += 1
                d.periodo = periodo
                d.cod_medico = p['cod_medico']
                d.estado = 'OK'
                d.valor_glosa = None
                d.honorario_calculado = Decimal(p['valor'])
                d.honorario_final = Decimal(p['valor'])
                d.cups = str(p.get('cups', ''))[:20]
                if not (d.observacion or '').strip():
                    d.observacion = nota
                d.usuario = 'registrar_pagos'
                if o['aplicar']:
                    d.save()
            if not o['aplicar']:
                transaction.set_rollback(True)
        self.stdout.write(f"{periodo}: {len(datos['pagos'])} pagos | nuevas {nuevas} | actualizadas {actualizadas} | "
                          f"omitidas {len(omitidas)}" + ('' if o['aplicar'] else '  (SIMULACIÓN: use --aplicar)'))
        for e, per, est in omitidas:
            self.stdout.write(f"  omitida admisión {e}: ya marcada {est} en la auditoría de {per}")
