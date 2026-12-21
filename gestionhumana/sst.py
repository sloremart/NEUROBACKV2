"""
Indicadores mínimos de SST (Resolución 0312 de 2019, art. 30) calculables con Zeus Nómina. Solo lectura.

GET /api/v2/gestion-humana/sst/?anio=YYYY

Fuentes (Nomina_Neuro, compatibilidad SQL 2008):
- Trabajadores del mes: contratos vigentes algún día del mes (FechaInicio ≤ fin de mes y, si se retiró,
  FechaRetiro ≥ inicio de mes).
- Ausencias: Nm_Ausencias. TipoAusencia 1 = incapacidad, con Nm_IncapacidadTipo:
  1 Enfermedad general, 2 Licencia de maternidad/paternidad, 3 Accidente de trabajo,
  4 Enfermedad profesional (laboral), 5 Hospitalaria. Los días se reparten por mes según el cruce de
  [FechaInicial, FechaFinal] con el mes (días calendario).

Fórmulas (art. 30):
- Ausentismo por causa médica = días de incapacidad (común + laboral) / días programados × 100.
  No incluye licencias de maternidad/paternidad (no son incapacidad por causa médica).
  Días programados: como los turnos no están cargados en Zeus para la mayoría del personal, se usan los
  días calendario de vigencia de los contratos en el mes (consistente con los días de incapacidad, que
  también son calendario).
- Frecuencia de accidentalidad = accidentes de trabajo del mes / trabajadores del mes × 100.
  Cuenta las incapacidades por accidente de trabajo que inician en el mes; un AT sin incapacidad no
  queda en nómina.
- Severidad de accidentalidad = días de incapacidad por AT (+ días cargados) / trabajadores × 100.
  Los días cargados no existen en nómina (se aplican a muerte o incapacidad permanente).
- Mortalidad, prevalencia e incidencia de enfermedad laboral: necesitan casos calificados por la ARL /
  junta; nómina no los tiene → se reportan como "sin fuente".

El diagnóstico (CIE-10) solo se entrega agregado; nunca junto al nombre del colaborador.
"""
import calendar
from collections import defaultdict
from datetime import date

from django.db import connections
from rest_framework.response import Response
from rest_framework.views import APIView

from gestionhumana.permisos import EsGestionHumana

TIPOS_INCAP = {1: 'Enfermedad general', 2: 'Licencia de maternidad/paternidad', 3: 'Accidente de trabajo',
               4: 'Enfermedad laboral', 5: 'Hospitalaria'}
CAUSA_MEDICA = {1, 3, 4, 5}       # para ausentismo por causa médica (sin maternidad/paternidad)
OTRAS_AUSENCIAS = {0: 'Vacaciones', 2: 'Licencias y permisos', 3: 'Ausencias sin permiso'}

SQL_CONTRATOS = """
SELECT c.IDEN, c.FechaInicio,
       CASE WHEN c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 THEN NULL ELSE c.FechaRetiro END,
       ISNULL(j.Nombre, 'Sin área asignada')
FROM dbo.Nm_Contrato c
LEFT JOIN dbo.Rj_Jefe j ON j.Iden = c.Iden_Jefe
WHERE c.FechaInicio <= %s
  AND (c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 OR c.FechaRetiro >= %s)
"""

SQL_AUSENCIAS = """
SELECT a.IDEN, a.IDEN_Contrato, a.TipoAusencia, a.IDEN_Incapacidad, a.FechaInicial, a.FechaFinal,
       LTRIM(RTRIM(ISNULL(d.Codigo, ''))), LTRIM(RTRIM(ISNULL(d.Nombre, ''))),
       ISNULL(LTRIM(RTRIM(e.Identificacion)), ''),
       ISNULL(NULLIF(LTRIM(RTRIM(e.Nombres)), ''),
              LTRIM(RTRIM(ISNULL(e.Nombre1, '') + ' ' + ISNULL(e.Nombre2, '') + ' '
                          + ISNULL(e.Apellido1, '') + ' ' + ISNULL(e.Apellido2, '')))),
       ISNULL(cg.Nombre, ''), ISNULL(j.Nombre, 'Sin área asignada')
FROM dbo.Nm_Ausencias a
JOIN dbo.Nm_Contrato c ON c.IDEN = a.IDEN_Contrato
JOIN dbo.Nm_Empleado e ON e.IDEN = c.IDEN_Empleado
LEFT JOIN dbo.Nm_Cargo cg ON cg.IDEN = c.IDEN_Cargo
LEFT JOIN dbo.Rj_Jefe j ON j.Iden = c.Iden_Jefe
LEFT JOIN dbo.Nm_IncapacidadDiagnostico d ON d.IDEN = a.IDEN_Diagnostico
WHERE a.FechaInicial <= %s AND a.FechaFinal >= %s
  AND ISNULL(a.IndEliminadaPeriodo, 0) = 0
"""


def _d(v):
    return v.date() if hasattr(v, 'date') else v


def _cruce(ini, fin, desde, hasta):
    """Días calendario de [ini, fin] dentro de [desde, hasta]."""
    a, b = max(ini, desde), min(fin, hasta)
    return (b - a).days + 1 if a <= b else 0


def _pct(a, b, factor=100):
    return round(a * factor / b, 2) if b else None


def calcular(anio, hoy):
    ultimo_mes = 12 if anio < hoy.year else hoy.month
    inicio_anio, fin_anio = date(anio, 1, 1), date(anio, ultimo_mes, calendar.monthrange(anio, ultimo_mes)[1])
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_CONTRATOS, [fin_anio, inicio_anio])
        contratos = cur.fetchall()
        cur.execute(SQL_AUSENCIAS, [fin_anio, inicio_anio])
        ausencias = cur.fetchall()

    meses = []
    for m in range(1, ultimo_mes + 1):
        desde = date(anio, m, 1)
        hasta = min(date(anio, m, calendar.monthrange(anio, m)[1]), hoy) if (anio, m) == (hoy.year, hoy.month) \
            else date(anio, m, calendar.monthrange(anio, m)[1])
        meses.append({'mes': m, 'desde': desde, 'hasta': hasta, 'trabajadores': 0, 'dias_programados': 0,
                      'dias_incap': defaultdict(int), 'casos_incap': defaultdict(int),
                      'otras': defaultdict(int), 'at_nuevos': 0})

    area_trab = defaultdict(set)
    area_dias_prog = defaultdict(int)
    for iden, f_ini, f_ret, area in contratos:
        f_ini, f_ret = _d(f_ini), _d(f_ret) if f_ret else None
        for mm in meses:
            dias = _cruce(f_ini, f_ret or mm['hasta'], mm['desde'], mm['hasta'])
            if dias:
                mm['trabajadores'] += 1
                mm['dias_programados'] += dias
                area_trab[area].add(iden)
                area_dias_prog[area] += dias

    diagnosticos = defaultdict(lambda: {'casos': 0, 'dias': 0})
    area_dias_incap = defaultdict(int)
    lista = []
    for (iden, _contrato, tipo_aus, tipo_incap, f_ini, f_fin, dx_cod, dx_nom, doc, nombre, cargo,
         area) in ausencias:
        f_ini, f_fin = _d(f_ini), _d(f_fin)
        es_incap = tipo_aus == 1
        tipo_incap = int(tipo_incap) if tipo_incap is not None else (1 if es_incap else None)
        dias_anio = 0
        for mm in meses:
            dias = _cruce(f_ini, f_fin, mm['desde'], mm['hasta'])
            if not dias:
                continue
            dias_anio += dias
            if es_incap:
                mm['dias_incap'][tipo_incap] += dias
                if mm['desde'] <= f_ini <= mm['hasta']:
                    mm['casos_incap'][tipo_incap] += 1
                    if tipo_incap == 3:
                        mm['at_nuevos'] += 1
            elif tipo_aus in OTRAS_AUSENCIAS:
                mm['otras'][tipo_aus] += dias
        if not es_incap or not dias_anio:
            continue
        if tipo_incap in CAUSA_MEDICA:
            area_dias_incap[area] += dias_anio
            if dx_cod and dx_cod != '00':
                k = (dx_cod, ' '.join(dx_nom.split()))
                diagnosticos[k]['casos'] += 1
                diagnosticos[k]['dias'] += dias_anio
        lista.append({
            'documento': doc, 'nombre': ' '.join(str(nombre).split()), 'cargo': cargo, 'area': area,
            'tipo': TIPOS_INCAP.get(tipo_incap, 'Incapacidad'), 'tipo_id': tipo_incap,
            'desde': f_ini.isoformat(), 'hasta': f_fin.isoformat(), 'dias_en_anio': dias_anio,
        })

    salida_meses = []
    tot = defaultdict(int)
    for mm in meses:
        dias_cm = sum(v for k, v in mm['dias_incap'].items() if k in CAUSA_MEDICA)
        dias_at = mm['dias_incap'].get(3, 0)
        fila = {
            'mes': mm['mes'], 'trabajadores': mm['trabajadores'], 'dias_programados': mm['dias_programados'],
            'dias_causa_medica': dias_cm,
            'dias_por_tipo': {TIPOS_INCAP[k]: v for k, v in sorted(mm['dias_incap'].items()) if k in TIPOS_INCAP},
            'casos_por_tipo': {TIPOS_INCAP[k]: v for k, v in sorted(mm['casos_incap'].items()) if k in TIPOS_INCAP},
            'otras_ausencias': {OTRAS_AUSENCIAS[k]: v for k, v in sorted(mm['otras'].items())},
            'accidentes_trabajo': mm['at_nuevos'], 'dias_at': dias_at,
            'ausentismo': _pct(dias_cm, mm['dias_programados']),
            'frecuencia_at': _pct(mm['at_nuevos'], mm['trabajadores']),
            'severidad_at': _pct(dias_at, mm['trabajadores']),
        }
        salida_meses.append(fila)
        tot['dias_programados'] += mm['dias_programados']
        tot['dias_causa_medica'] += dias_cm
        tot['accidentes_trabajo'] += mm['at_nuevos']
        tot['dias_at'] += dias_at
        tot['casos_causa_medica'] += sum(v for k, v in mm['casos_incap'].items() if k in CAUSA_MEDICA)
        tot['dias_maternidad'] += mm['dias_incap'].get(2, 0)
        tot['trabajadores_mes'] += mm['trabajadores']

    prom_trab = tot['trabajadores_mes'] / len(meses) if meses else 0
    return {
        'anio': anio, 'corte': hoy.isoformat(), 'meses_calculados': len(meses),
        'resumen': {
            'trabajadores_promedio': round(prom_trab, 1),
            'dias_programados': tot['dias_programados'],
            'dias_causa_medica': tot['dias_causa_medica'],
            'casos_causa_medica': tot['casos_causa_medica'],
            'ausentismo': _pct(tot['dias_causa_medica'], tot['dias_programados']),
            'accidentes_trabajo': tot['accidentes_trabajo'],
            'dias_at': tot['dias_at'],
            'frecuencia_at': _pct(tot['accidentes_trabajo'], prom_trab),
            'severidad_at': _pct(tot['dias_at'], prom_trab),
            'dias_maternidad': tot['dias_maternidad'],
        },
        'meses': salida_meses,
        'por_area': sorted([{
            'area': a, 'trabajadores': len(area_trab[a]), 'dias_programados': area_dias_prog[a],
            'dias_causa_medica': area_dias_incap.get(a, 0),
            'ausentismo': _pct(area_dias_incap.get(a, 0), area_dias_prog[a]),
        } for a in area_trab], key=lambda x: -(x['ausentismo'] or 0)),
        'diagnosticos': sorted([{'codigo': k[0], 'nombre': k[1], **v} for k, v in diagnosticos.items()],
                               key=lambda x: (-x['dias'], -x['casos']))[:15],
        'incapacidades': sorted(lista, key=lambda x: x['desde'], reverse=True),
        'sin_fuente': [
            'Mortalidad por accidente de trabajo',
            'Prevalencia de enfermedad laboral',
            'Incidencia de enfermedad laboral',
        ],
    }


class IndicadoresSSTView(APIView):
    """GET /api/v2/gestion-humana/sst/?anio=YYYY"""
    permission_classes = [EsGestionHumana]

    def get(self, request):
        hoy = date.today()
        try:
            anio = int(request.GET.get('anio') or hoy.year)
        except ValueError:
            anio = hoy.year
        if anio < 2000 or anio > hoy.year:
            return Response({'error': 'Año inválido.'}, status=400)
        return Response(calcular(anio, hoy))
