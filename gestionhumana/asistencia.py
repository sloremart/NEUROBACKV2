"""
Asistencia con los relojes biométricos — /api/v2/gestion-humana/...

  GET  reloj/estado/                 → relojes, última lectura, marcaciones guardadas, bitácora
  POST reloj/sincronizar/            → lee los relojes ahora (solo lectura del dispositivo)
  POST reloj/importar/               → carga un archivo exportado del reloj (respaldo)
  GET  reloj/conciliacion/?desde&hasta → reloj vs Zeus Nómina (Rj_Marcaciones): qué falta cargar en Zeus
  GET  asistencia/?desde&hasta       → días esperados vs marcaciones vs ausencias de nómina + novedades
  POST asistencia/novedad/           → justificar / no justificar una novedad (usuario logueado)

Reglas (2026-12-21, sin turnos cargados en Zeus para la mayoría del personal):
- Día esperado: lunes a viernes, no festivo (Nm_DiasFestivos), con el contrato vigente y dentro de las
  fechas que tienen datos del reloj (no se inventan faltas antes de la primera ni después de la última lectura).
- Ausencia de nómina (Nm_Ausencias: vacaciones, incapacidades, licencias…) que cubre el día → no es novedad.
- Novedad "Sin marcación": día esperado sin ninguna marca y sin ausencia registrada.
- Novedad "Marcación incompleta": una sola marca en el día (falta la entrada o la salida). Con 3 o 5 marcas
  el día tiene entrada y salida (normalmente falta la del almuerzo): no se marca como novedad.
- Marcas a menos de 3 minutos entre sí cuentan como una (doble toque en el reloj).
- Quien no marcó nunca en el periodo va en una lista aparte (puede no usar el reloj); no se le generan novedades.
- Llegada tarde / salida anticipada: solo días con 2+ marcas y turno cargado en Zeus (Rj_MovProgramacion, bloques no
  descanso). Tarde = primera marca después de HoraEntradaF (fin de la tolerancia de Zeus), en minutos desde
  HoraEntrada. Salida anticipada = última marca antes de HoraSalidaI. Si la primera marca cae después de la mitad del turno (o la última antes) se toma como marca
  faltante y no como retraso. Es informativo: no genera novedad.
- La decisión sobre una novedad la toma una persona en GE; nunca se genera un descuento automático.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

from django.db import connections
from django.db.models import Count, Max, Min
from rest_framework.response import Response
from rest_framework.views import APIView

from gestionhumana import biometrico
from gestionhumana.models import MarcacionReloj, NovedadAsistencia, SincronizacionReloj
from gestionhumana.permisos import EsGestionHumana

MAX_DIAS = 93
DOBLE_TOQUE = timedelta(minutes=3)
DIAS = ['Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb', 'Dom']
TIPO_AUSENCIA = {0: 'Vacaciones', 1: 'Incapacidad', 2: 'Licencia', 3: 'Ausencia sin permiso'}
MOTIVOS = [
    ('PERMISO', 'Permiso autorizado'),
    ('OLVIDO_MARCACION', 'Olvidó marcar (sí asistió)'),
    ('TRABAJO_EXTERNO', 'Trabajo externo / comisión'),
    ('TURNO_DIFERENTE', 'Turno o jornada diferente'),
    ('NO_LABORA', 'No labora ese día'),
    ('FALLA_RELOJ', 'Falla del reloj'),
    ('OTRO', 'Otro motivo'),
]
DECISIONES = {'JUSTIFICADA', 'NO_JUSTIFICADA'}


def _usuario(request):
    u = request.user
    return (getattr(u, 'nombre', '') or u.get_full_name() or u.get_username() or '').strip()


def _fecha(v, defecto=None):
    try:
        return datetime.strptime(str(v), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return defecto


def _d(v):
    return v.date() if isinstance(v, datetime) else v


def _rango(request, defecto_dias=30):
    hoy = date.today()
    hasta = _fecha(request.GET.get('hasta'), hoy)
    desde = _fecha(request.GET.get('desde'), hasta - timedelta(days=defecto_dias - 1))
    if desde > hasta:
        desde, hasta = hasta, desde
    return desde, hasta


SQL_CONTRATOS = """
SELECT c.IDEN, ISNULL(e.CodDispositivoExterno, 0), ISNULL(LTRIM(RTRIM(e.Identificacion)), ''),
       ISNULL(NULLIF(LTRIM(RTRIM(e.Nombres)), ''),
              LTRIM(RTRIM(ISNULL(e.Nombre1, '') + ' ' + ISNULL(e.Nombre2, '') + ' '
                          + ISNULL(e.Apellido1, '') + ' ' + ISNULL(e.Apellido2, '')))),
       ISNULL(cg.Nombre, 'Sin cargo'), ISNULL(j.Nombre, 'Sin área asignada'), c.FechaInicio,
       CASE WHEN c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 THEN NULL ELSE c.FechaRetiro END
FROM dbo.Nm_Contrato c
JOIN dbo.Nm_Empleado e ON e.IDEN = c.IDEN_Empleado
LEFT JOIN dbo.Nm_Cargo cg ON cg.IDEN = c.IDEN_Cargo
LEFT JOIN dbo.Rj_Jefe j ON j.Iden = c.Iden_Jefe
WHERE c.FechaInicio <= %s
  AND (c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 OR c.FechaRetiro >= %s)
"""
SQL_AUSENCIAS = """
SELECT IDEN_Contrato, FechaInicial, FechaFinal, TipoAusencia
FROM dbo.Nm_Ausencias
WHERE FechaInicial <= %s AND FechaFinal >= %s AND ISNULL(IndEliminadaPeriodo, 0) = 0
"""
SQL_FESTIVOS = "SELECT Fecha FROM dbo.Nm_DiasFestivos WHERE Fecha BETWEEN %s AND %s"
SQL_ZEUS_MARC = """
SELECT Iden_Contrato, CONVERT(date, FechaHora), COUNT(*), MAX(FechaHora)
FROM dbo.Rj_Marcaciones
WHERE FechaHora >= %s AND FechaHora < %s
GROUP BY Iden_Contrato, CONVERT(date, FechaHora)
"""
SQL_TURNOS = """
SELECT Iden_Contrato, CONVERT(date, Fecha), MIN(HoraEntrada), MIN(ISNULL(HoraEntradaF, HoraEntrada)),
       MAX(HoraSalida), MAX(ISNULL(HoraSalidaI, HoraSalida))
FROM dbo.Rj_MovProgramacion
WHERE Fecha >= %s AND Fecha < %s AND ISNULL(TipoDescanso, 0) = 0
  AND HoraEntrada IS NOT NULL AND HoraSalida IS NOT NULL AND HoraSalida > HoraEntrada
GROUP BY Iden_Contrato, CONVERT(date, Fecha)
"""


def contratos_nomina(desde, hasta):
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_CONTRATOS, [hasta, desde])
        filas = cur.fetchall()
    return {int(iden): {
        'iden_contrato': int(iden), 'codigo_reloj': int(cod or 0), 'documento': doc,
        'nombre': ' '.join(str(nom).split()), 'cargo': cargo, 'area': area,
        'inicio': _d(ini), 'retiro': _d(ret) if ret else None,
    } for iden, cod, doc, nom, cargo, area, ini, ret in filas}


def _ausencias_por_dia(desde, hasta):
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_AUSENCIAS, [hasta, desde])
        filas = cur.fetchall()
    out = {}
    for iden, ini, fin, tipo in filas:
        d, fin = max(_d(ini), desde), min(_d(fin), hasta)
        while d <= fin:
            out[(int(iden), d)] = TIPO_AUSENCIA.get(tipo, 'Ausencia')
            d += timedelta(days=1)
    return out


def _festivos(desde, hasta):
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_FESTIVOS, [desde, hasta])
        return {_d(f) for (f,) in cur.fetchall()}


def _turnos(desde, hasta):
    """{(contrato, fecha): (entrada, fin tolerancia entrada, salida, inicio tolerancia salida)} de Zeus."""
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_TURNOS, [desde, hasta + timedelta(days=1)])
        return {(int(i), _d(f)): (e, ef, sa, si) for i, f, e, ef, sa, si in cur.fetchall()}


def _hhmm(dt):
    return dt.strftime('%H:%M') if dt else None


def _minutos(delta):
    return int(delta.total_seconds() // 60)


def _marcas_reloj(desde, hasta):
    """{(contrato, fecha): [horas sin dobles toques]}"""
    por_dia = defaultdict(list)
    for iden, fh in MarcacionReloj.objects.filter(fecha__range=(desde, hasta), iden_contrato__isnull=False) \
            .order_by('fecha_hora').values_list('iden_contrato', 'fecha_hora'):
        lista = por_dia[(iden, fh.date())]
        if not lista or fh - lista[-1] >= DOBLE_TOQUE:
            lista.append(fh)
    return por_dia


# ── Relojes ──────────────────────────────────────────────────────────────────
class EstadoRelojView(APIView):
    permission_classes = [EsGestionHumana]

    def get(self, request):
        totales = {r['dispositivo']: r for r in MarcacionReloj.objects.values('dispositivo')
                   .annotate(n=Count('id'), desde=Min('fecha'), hasta=Max('fecha'))}
        dispositivos = []
        for clave, cfg in biometrico.DISPOSITIVOS.items():
            ultimo = SincronizacionReloj.objects.filter(dispositivo=clave).order_by('-id').first()
            ultimo_ok = SincronizacionReloj.objects.filter(dispositivo=clave, estado='OK').order_by('-id').first()
            t = totales.get(clave, {})
            dispositivos.append({
                'dispositivo': clave, 'nombre': cfg['nombre'], 'ip': cfg['ip'],
                'marcaciones': t.get('n', 0),
                'desde': t['desde'].isoformat() if t.get('desde') else None,
                'hasta': t['hasta'].isoformat() if t.get('hasta') else None,
                'ultimo_intento': biometrico.serializar_log(ultimo) if ultimo else None,
                'ultima_lectura_ok': ultimo_ok.fecha.strftime('%Y-%m-%d %H:%M') if ultimo_ok else None,
            })
        sin_contrato = list(MarcacionReloj.objects.filter(iden_contrato__isnull=True)
                            .values('dispositivo', 'id_number').annotate(n=Count('id'), ultima=Max('fecha'))
                            .order_by('-n'))
        return Response({
            'dispositivos': dispositivos,
            'sin_contrato': [{**x, 'ultima': x['ultima'].isoformat()} for x in sin_contrato],
            'bitacora': [biometrico.serializar_log(x) for x in SincronizacionReloj.objects.order_by('-id')[:15]],
        })


class SincronizarRelojView(APIView):
    permission_classes = [EsGestionHumana]

    def post(self, request):
        claves = [c for c in (request.data.get('dispositivos') or []) if c in biometrico.DISPOSITIVOS] or None
        logs = biometrico.sincronizar(_usuario(request), claves)
        return Response({'resultados': [biometrico.serializar_log(x) for x in logs]})


class ImportarArchivoRelojView(APIView):
    permission_classes = [EsGestionHumana]

    def post(self, request):
        archivo = request.FILES.get('archivo')
        dispositivo = str(request.data.get('dispositivo') or '').upper()
        if dispositivo not in biometrico.DISPOSITIVOS:
            return Response({'error': 'Indique de qué reloj es el archivo.'}, status=400)
        if not archivo:
            return Response({'error': 'Adjunte el archivo exportado del reloj.'}, status=400)
        if archivo.size > 20 * 1024 * 1024:
            return Response({'error': 'El archivo supera 20 MB.'}, status=400)
        registros = biometrico.leer_archivo(archivo.read())
        if not registros:
            return Response({'error': 'No se encontraron marcaciones en el archivo (se espera ID y fecha/hora).'},
                            status=400)
        log = biometrico.guardar(dispositivo, registros, 'ARCHIVO', _usuario(request))
        return Response({'resultado': biometrico.serializar_log(log)})


# ── Conciliación reloj vs Zeus ───────────────────────────────────────────────
class ConciliacionRelojView(APIView):
    """Días-persona con marcación en el reloj y sin marcación cargada en Zeus Nómina."""
    permission_classes = [EsGestionHumana]

    def get(self, request):
        desde, hasta = _rango(request, 90)
        if (hasta - desde).days > 400:
            return Response({'error': 'El rango máximo es de 13 meses.'}, status=400)
        contratos = contratos_nomina(desde, hasta)
        with connections['nomina'].cursor() as cur:
            cur.execute(SQL_ZEUS_MARC, [desde, hasta + timedelta(days=1)])
            zeus = {(int(i), _d(f)): (int(n), u) for i, f, n, u in cur.fetchall()}
        reloj = defaultdict(int)
        for iden, f, n in MarcacionReloj.objects.filter(fecha__range=(desde, hasta), iden_contrato__isnull=False) \
                .values_list('iden_contrato', 'fecha').annotate(n=Count('id')):
            reloj[(iden, f)] = n

        por_mes = defaultdict(lambda: {'reloj_marcaciones': 0, 'reloj_dias': 0, 'zeus_marcaciones': 0,
                                       'zeus_dias': 0, 'pendientes': 0})
        por_persona = defaultdict(lambda: {'dias_reloj': 0, 'dias_zeus': 0, 'pendientes': 0,
                                           'ultima_reloj': None, 'ultima_zeus': None})
        for (iden, f), n in reloj.items():
            m, p = por_mes[f.strftime('%Y-%m')], por_persona[iden]
            m['reloj_marcaciones'] += n
            m['reloj_dias'] += 1
            p['dias_reloj'] += 1
            p['ultima_reloj'] = max(p['ultima_reloj'] or f, f)
            if (iden, f) not in zeus:
                m['pendientes'] += 1
                p['pendientes'] += 1
        for (iden, f), (n, _u) in zeus.items():
            m, p = por_mes[f.strftime('%Y-%m')], por_persona[iden]
            m['zeus_marcaciones'] += n
            m['zeus_dias'] += 1
            p['dias_zeus'] += 1
            p['ultima_zeus'] = max(p['ultima_zeus'] or f, f)

        personas = []
        for iden, v in por_persona.items():
            c = contratos.get(iden, {'nombre': f'Contrato {iden}', 'documento': '', 'cargo': '', 'area': ''})
            personas.append({'iden_contrato': iden, 'nombre': c['nombre'], 'documento': c['documento'],
                             'cargo': c['cargo'], 'area': c['area'], **v,
                             'ultima_reloj': v['ultima_reloj'].isoformat() if v['ultima_reloj'] else None,
                             'ultima_zeus': v['ultima_zeus'].isoformat() if v['ultima_zeus'] else None})
        personas.sort(key=lambda x: (-x['pendientes'], x['nombre']))
        ultima_zeus = max((f for (_i, f) in zeus), default=None)
        activos = [c for c in contratos.values() if c['retiro'] is None]
        return Response({
            'desde': desde.isoformat(), 'hasta': hasta.isoformat(),
            'resumen': {
                'reloj_dias': sum(v['reloj_dias'] for v in por_mes.values()),
                'reloj_marcaciones': sum(v['reloj_marcaciones'] for v in por_mes.values()),
                'zeus_dias': sum(v['zeus_dias'] for v in por_mes.values()),
                'zeus_marcaciones': sum(v['zeus_marcaciones'] for v in por_mes.values()),
                'pendientes': sum(v['pendientes'] for v in por_mes.values()),
                'ultima_zeus': ultima_zeus.isoformat() if ultima_zeus else None,
                'activos_sin_codigo_reloj': sum(1 for c in activos if not c['codigo_reloj']),
            },
            'por_mes': [{'mes': k, **v} for k, v in sorted(por_mes.items())],
            'personas': personas,
        })


# ── Asistencia y novedades ───────────────────────────────────────────────────
class AsistenciaView(APIView):
    permission_classes = [EsGestionHumana]

    def get(self, request):
        desde, hasta = _rango(request, 30)
        if (hasta - desde).days >= MAX_DIAS:
            return Response({'error': f'El rango máximo es de {MAX_DIAS} días.'}, status=400)
        cobertura = MarcacionReloj.objects.aggregate(desde=Min('fecha'), hasta=Max('fecha'))
        if not cobertura['desde']:
            return Response({'error': 'Todavía no hay marcaciones del reloj en GE. Sincronice los relojes.',
                             'sin_datos': True}, status=503)
        hoy = date.today()
        # Hasta dónde hay datos: la última marca o la última lectura correcta de TODOS los relojes
        # (si se leyeron hoy y nadie ha marcado, hoy igual está cubierto).
        ultimas_ok = [SincronizacionReloj.objects.filter(dispositivo=k, estado='OK').aggregate(f=Max('fecha'))['f']
                      for k in biometrico.DISPOSITIVOS]
        ultima_lectura = min(ultimas_ok) if all(ultimas_ok) else None
        cubierto = max(cobertura['hasta'], ultima_lectura.date() if ultima_lectura else cobertura['hasta'])
        eval_desde, eval_hasta = max(desde, cobertura['desde']), min(hasta, cubierto, hoy)

        contratos = contratos_nomina(desde, hasta)
        festivos = _festivos(desde, hasta)
        ausencias = _ausencias_por_dia(desde, hasta)
        marcas = _marcas_reloj(desde, hasta)
        turnos = _turnos(desde, hasta)
        gestion = {(n.iden_contrato, n.fecha): n for n in
                   NovedadAsistencia.objects.filter(fecha__range=(desde, hasta))}

        personas, novedades, sin_marcaciones, detalle = [], [], [], []
        for c in sorted(contratos.values(), key=lambda x: x['nombre']):
            iden = c['iden_contrato']
            dias_marca = {f for (i, f) in marcas if i == iden}
            esperados = aus = marcados = 0
            jornadas, nov_persona, llegadas = [], [], []
            tardes = min_tarde = antes = min_antes = dias_turno = 0
            d = eval_desde
            while d <= eval_hasta:
                vigente = c['inicio'] <= d and (c['retiro'] is None or d <= c['retiro'])
                habil = d.weekday() < 5 and d not in festivos
                lista = marcas.get((iden, d), [])
                en_curso = d == hoy   # el día no ha terminado: se ve el detalle, pero no cuenta ni genera novedades
                if lista and len(lista) >= 2 and not en_curso:
                    jornadas.append((lista[-1] - lista[0]).total_seconds() / 3600)
                turno = turnos.get((iden, d)) if vigente else None
                if lista or turno:
                    tarde = anticipada = None
                    revisar = None
                    if turno and lista and (iden, d) not in ausencias and (len(lista) >= 2 or en_curso):
                        dias_turno += 1
                        ent, ent_f, sal, sal_i = turno
                        mitad = ent + (sal - ent) / 2
                        if lista[0] > mitad:
                            revisar = 'Sin marca de entrada: la primera es después de la mitad del turno'
                        elif lista[0] > ent_f:
                            tarde = _minutos(lista[0] - ent)
                            tardes += 1
                            min_tarde += tarde
                        if en_curso:
                            pass   # todavía no termina el día: la salida no se evalúa
                        elif lista[-1] < mitad:
                            revisar = 'Sin marca de salida: la última es antes de la mitad del turno'
                        elif lista[-1] < sal_i:
                            anticipada = _minutos(sal - lista[-1])
                            antes += 1
                            min_antes += anticipada
                    if lista and habil and len(lista) >= 2:
                        llegadas.append(lista[0].hour * 60 + lista[0].minute)
                    detalle.append({
                        'iden_contrato': iden, 'fecha': d.isoformat(), 'dia': DIAS[d.weekday()],
                        'habil': habil, 'ausencia': ausencias.get((iden, d)), 'en_curso': en_curso,
                        'turno': f'{_hhmm(turno[0])}–{_hhmm(turno[2])}' if turno else None,
                        'entrada': _hhmm(lista[0]) if lista else None,
                        'salida': _hhmm(lista[-1]) if len(lista) >= 2 else None,
                        'horas': round((lista[-1] - lista[0]).total_seconds() / 3600, 2) if len(lista) >= 2 else None,
                        'marcas': [x.strftime('%H:%M') for x in lista],
                        'min_tarde': tarde, 'min_anticipada': anticipada,
                        'revisar': revisar,
                    })
                if vigente and habil and not en_curso:
                    esperados += 1
                    if (iden, d) in ausencias:
                        aus += 1
                    elif lista:
                        marcados += 1
                if vigente and (habil or lista) and (iden, d) not in ausencias and not en_curso:
                    tipo = None
                    if habil and not lista:
                        tipo = 'SIN_MARCACION'
                    elif len(lista) == 1:
                        tipo = 'INCOMPLETA'
                    if tipo:
                        nov_persona.append((d, tipo, lista))
                d += timedelta(days=1)

            if not dias_marca:
                detalle = [x for x in detalle if x['iden_contrato'] != iden]
                if esperados:
                    sin_marcaciones.append({k: c[k] for k in ('iden_contrato', 'nombre', 'documento', 'cargo', 'area')}
                                           | {'dias_esperados': esperados, 'dias_ausencia': aus,
                                              'codigo_reloj': c['codigo_reloj']})
                continue

            gest = [gestion.get((iden, f)) for f, _t, _l in nov_persona]
            for (f, tipo, lista), g in zip(nov_persona, gest):
                novedades.append({
                    'iden_contrato': iden, 'nombre': c['nombre'], 'documento': c['documento'],
                    'cargo': c['cargo'], 'area': c['area'], 'fecha': f.isoformat(), 'dia': DIAS[f.weekday()],
                    'tipo': tipo, 'marcas': [x.strftime('%H:%M') for x in lista],
                    'gestion': {'decision': g.decision, 'motivo': g.motivo, 'observacion': g.observacion,
                                'usuario': g.usuario, 'fecha': g.fecha_gestion.strftime('%Y-%m-%d %H:%M')} if g else None,
                })
            laborables = esperados - aus
            personas.append({
                'iden_contrato': iden, 'nombre': c['nombre'], 'documento': c['documento'], 'cargo': c['cargo'],
                'area': c['area'], 'dias_esperados': esperados, 'dias_ausencia': aus, 'dias_marcados': marcados,
                'cumplimiento': round(marcados / laborables, 4) if laborables else None,
                'jornada_promedio': round(sum(jornadas) / len(jornadas), 2) if jornadas else None,
                'llegada_promedio': (lambda m: f'{m // 60:02d}:{m % 60:02d}')(round(sum(llegadas) / len(llegadas)))
                if llegadas else None,
                'dias_con_turno': dias_turno, 'llegadas_tarde': tardes, 'minutos_tarde': min_tarde,
                'salidas_anticipadas': antes, 'minutos_anticipada': min_antes,
                'novedades': len(nov_persona),
                'pendientes': sum(1 for g in gest if g is None),
                'sin_marcacion': sum(1 for _f, t, _l in nov_persona if t == 'SIN_MARCACION'),
                'incompletas': sum(1 for _f, t, _l in nov_persona if t == 'INCOMPLETA'),
            })

        novedades.sort(key=lambda x: (x['gestion'] is not None, x['fecha'], x['nombre']), reverse=False)
        esp = sum(p['dias_esperados'] for p in personas)
        aus = sum(p['dias_ausencia'] for p in personas)
        marc = sum(p['dias_marcados'] for p in personas)
        return Response({
            'desde': desde.isoformat(), 'hasta': hasta.isoformat(),
            'evaluado': {'desde': eval_desde.isoformat(), 'hasta': eval_hasta.isoformat()},
            'cobertura_reloj': {'desde': cobertura['desde'].isoformat(), 'hasta': cubierto.isoformat()},
            'ultima_lectura': ultima_lectura.strftime('%Y-%m-%d %H:%M') if ultima_lectura else None,
            'hoy': hoy.isoformat(),
            'motivos': MOTIVOS,
            'resumen': {
                'personas': len(personas), 'sin_marcaciones': len(sin_marcaciones),
                'dias_esperados': esp, 'dias_ausencia': aus, 'dias_marcados': marc,
                'cumplimiento': round(marc / (esp - aus), 4) if esp - aus else None,
                'novedades': len(novedades),
                'pendientes': sum(1 for n in novedades if not n['gestion']),
                'justificadas': sum(1 for n in novedades if n['gestion'] and n['gestion']['decision'] == 'JUSTIFICADA'),
                'no_justificadas': sum(1 for n in novedades if n['gestion'] and n['gestion']['decision'] == 'NO_JUSTIFICADA'),
                'sin_marcacion': sum(1 for n in novedades if n['tipo'] == 'SIN_MARCACION'),
                'incompletas': sum(1 for n in novedades if n['tipo'] == 'INCOMPLETA'),
                'personas_con_turno': sum(1 for p in personas if p['dias_con_turno']),
                'dias_con_turno': sum(p['dias_con_turno'] for p in personas),
                'llegadas_tarde': sum(p['llegadas_tarde'] for p in personas),
                'minutos_tarde': sum(p['minutos_tarde'] for p in personas),
                'salidas_anticipadas': sum(p['salidas_anticipadas'] for p in personas),
                'minutos_anticipada': sum(p['minutos_anticipada'] for p in personas),
            },
            'personas': sorted(personas, key=lambda x: (-x['pendientes'], x['nombre'])),
            'novedades': novedades,
            'sin_marcaciones': sin_marcaciones,
            'detalle': sorted(detalle, key=lambda x: x['fecha'], reverse=True),
        })


class GestionarNovedadView(APIView):
    """Body: {iden_contrato, fecha, tipo, decision, motivo, observacion}. decision vacía = quitar la gestión."""
    permission_classes = [EsGestionHumana]

    def post(self, request):
        d = request.data
        try:
            iden = int(d.get('iden_contrato'))
        except (TypeError, ValueError):
            return Response({'error': 'iden_contrato es obligatorio.'}, status=400)
        fecha = _fecha(d.get('fecha'))
        tipo = str(d.get('tipo') or '').upper()
        decision = str(d.get('decision') or '').upper()
        motivo = str(d.get('motivo') or '').upper()
        observacion = str(d.get('observacion') or '').strip()
        if not fecha or tipo not in {'SIN_MARCACION', 'INCOMPLETA'}:
            return Response({'error': 'Fecha o tipo de novedad inválidos.'}, status=400)
        if not decision:
            NovedadAsistencia.objects.filter(iden_contrato=iden, fecha=fecha).delete()
            return Response({'ok': True, 'gestion': None})
        if decision not in DECISIONES:
            return Response({'error': 'Decisión inválida.'}, status=400)
        if decision == 'JUSTIFICADA' and motivo not in dict(MOTIVOS):
            return Response({'error': 'Escoja el motivo de la justificación.'}, status=400)
        if (decision == 'NO_JUSTIFICADA' or motivo == 'OTRO') and not observacion:
            return Response({'error': 'Escriba la observación.'}, status=400)
        n, _ = NovedadAsistencia.objects.update_or_create(
            iden_contrato=iden, fecha=fecha,
            defaults={'tipo': tipo, 'decision': decision, 'motivo': motivo if decision == 'JUSTIFICADA' else '',
                      'observacion': observacion, 'usuario': _usuario(request)[:150]})
        return Response({'ok': True, 'gestion': {
            'decision': n.decision, 'motivo': n.motivo, 'observacion': n.observacion, 'usuario': n.usuario,
            'fecha': n.fecha_gestion.strftime('%Y-%m-%d %H:%M')}})
