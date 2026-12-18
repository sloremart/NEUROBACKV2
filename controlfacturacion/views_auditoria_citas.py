"""
Auditoría diaria de citas por agenda — /api/v2/gestion-facturacion/auditoria-citas/...

  GET  medicos/?fecha=YYYY-MM-DD               → médicos con agenda ese día (citas, canceladas, auditadas)
  GET  agenda/?fecha=YYYY-MM-DD&cod_medico=N   → citas del médico ese día con su seguimiento
  POST guardar/                                → guarda el seguimiento de una cita (usuario logueado)
  GET  indicadores/?desde=&hasta=[&cod_medico=&usuario=]

Las citas se leen de Zeus (citas, sis_paci, sis_empre, contratos, sis_asunto). El seguimiento se guarda
en GE (auditoria_cita) con el usuario que está logueado. Una agenda = médico + día; queda "completa"
cuando todas sus citas no canceladas están en seguimiento "Auditada".

Seguimiento: Sin auditar / En gestión / Auditada.
Resultado:   Confirmada / Reprogramada / Cancelada (definitivos, solo con "Auditada") o Pendiente de gestión
             ("En gestión"). Motivo: lista condicionada al resultado (MOTIVOS); "Otro motivo" y "Pendiente de
             gestión" exigen observación.
"""
from collections import defaultdict
from datetime import date, datetime

from django.db import connections
from django.db.models import Q
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from gedocumental.services.ai_revision import _reparar_texto

from .models import AuditoriaCita

CARGOS_PERMITIDOS = {'administrativo', 'administrativogerencia', 'sistemas', 'gerenciacm',
                     'cuentasmedicas', 'lidercuentasmedicas'}

SEGUIMIENTOS = [('SIN_AUDITAR', 'Sin auditar'), ('EN_GESTION', 'En gestión'), ('AUDITADA', 'Auditada')]
RESULTADOS = [('CONFIRMADA', 'Confirmada'), ('REPROGRAMADA', 'Reprogramada'), ('CANCELADA', 'Cancelada'),
              ('PENDIENTE', 'Pendiente de gestión')]
DEFINITIVOS = {'CONFIRMADA', 'REPROGRAMADA', 'CANCELADA'}
MOTIVOS = {
    'CONFIRMADA': [
        ('BIEN_AGENDADA', 'Bien agendada — cumple con los requisitos'),
        ('SUBSANACION_DOCUMENTAL', 'Confirmada posterior a subsanación documental'),
    ],
    'REPROGRAMADA': [
        ('AUTORIZACION_VENCIDA', 'Autorización vencida'),
        ('AUTORIZACION_PENDIENTE', 'Autorización pendiente'),
        ('HISTORIA_FALTANTE', 'Historia clínica faltante'),
        ('ORDEN_FALTANTE', 'Orden médica faltante'),
        ('ORDEN_VENCIDA', 'Orden médica vencida'),
        ('LABORATORIOS_VENCIDOS', 'Laboratorios vencidos'),
        ('LABORATORIOS_NO_REALIZADOS', 'Laboratorios no realizados'),
        ('PREPARACION_INADECUADA', 'Preparación inadecuada para el procedimiento'),
        ('NECESIDAD_SERVICIO', 'Necesidad del servicio'),
        ('ERROR_AGENDAMIENTO', 'Error de agendamiento'),
        ('PROFESIONAL_INCORRECTO', 'Profesional o especialidad incorrecta'),
        ('ORDENANTE_NO_CORRESPONDE', 'Especialista ordenante no corresponde'),
        ('PROCEDIMIENTO_MAL_ORDENADO', 'Procedimiento incorrectamente ordenado'),
        ('SOLICITUD_USUARIO', 'Solicitud del usuario'),
        ('OTRO', 'Otro motivo'),
    ],
    'CANCELADA': [
        ('CUPS_NO_PACTADO', 'CUPS no pactado contractualmente'),
        ('SERVICIO_NO_AUTORIZADO', 'Servicio no autorizado para la entidad o IPS'),
        ('SOLICITUD_USUARIO', 'Solicitud del usuario'),
        ('NECESIDAD_SERVICIO', 'Necesidad del servicio'),
        ('DUPLICIDAD', 'Duplicidad de cita'),
        ('NO_CORRESPONDE_INSTITUCION', 'Servicio que no corresponde a la institución'),
        ('OTRO', 'Otro motivo'),
    ],
    'PENDIENTE': [],
}
ETQ_SEGUIMIENTO = dict(SEGUIMIENTOS)
ETQ_RESULTADO = dict(RESULTADOS)


def etiqueta_motivo(resultado, motivo):
    return dict(MOTIVOS.get(resultado, [])).get(motivo, motivo)


def validar(seguimiento, resultado, motivo, observacion):
    """Devuelve el mensaje de error o None."""
    if seguimiento not in ETQ_SEGUIMIENTO:
        return 'Seguimiento inválido.'
    if resultado and resultado not in ETQ_RESULTADO:
        return 'Resultado inválido.'
    if seguimiento == 'SIN_AUDITAR' and (resultado or motivo):
        return 'Una cita "Sin auditar" no lleva resultado.'
    if seguimiento == 'AUDITADA' and resultado not in DEFINITIVOS:
        return 'Una cita "Auditada" debe quedar Confirmada, Reprogramada o Cancelada.'
    if seguimiento == 'EN_GESTION' and resultado in DEFINITIVOS:
        return 'Con resultado definitivo el seguimiento debe ser "Auditada".'
    opciones = dict(MOTIVOS.get(resultado, []))
    if opciones and motivo not in opciones:
        return 'Escoja el motivo del resultado.'
    if not opciones and motivo:
        return 'Ese resultado no lleva motivo.'
    if (motivo == 'OTRO' or resultado == 'PENDIENTE') and not observacion:
        return 'Escriba la observación (qué falta o cuál es el motivo).'
    return None


def catalogo():
    return {
        'seguimientos': SEGUIMIENTOS,
        'resultados': RESULTADOS,
        'motivos': MOTIVOS,
    }


class PuedeAuditarCitas(BasePermission):
    message = 'No tiene permiso para la auditoría de citas.'

    def has_permission(self, request, view):
        u = request.user
        if not (u and u.is_authenticated):
            return False
        if u.is_superuser:
            return True
        cargos = {c.strip().lower() for c in str(getattr(u, 'cargo', '') or '').split(',')}
        return bool(cargos & CARGOS_PERMITIDOS)


def _usuario(request):
    u = request.user
    return (getattr(u, 'nombre', '') or u.get_full_name() or u.get_username() or '').strip()


def _fecha(valor, defecto=None):
    try:
        return datetime.strptime(str(valor), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return defecto


def es_cancelada(estado):
    e = (estado or '').strip().upper()
    return e in ('C', 'CA', 'NC') or e.startswith('CA')


def estado_cita(estado, fecha_cita, hoy):
    """Mismas categorías del informe de citas de Zeus."""
    e = (estado or '').strip().upper()
    if es_cancelada(e):
        return 'cancelada'
    if e == 'A' or e.startswith('AT'):
        return 'atendida'
    if e == 'CC':
        return 'confirmada'
    if e in ('I', 'IN', 'INC') or (e == 'P' and fecha_cita < hoy):
        return 'incumplida'
    if e == 'P':
        return 'programada'
    return 'sin_estado' if not e else 'atendida'


def _hora_24(hora, meridiano):
    """'02:11' + 'pm' → '14:11' (para ordenar y mostrar)."""
    try:
        h, m = [int(x) for x in str(hora or '').strip()[:5].split(':')]
    except ValueError:
        return str(hora or '')
    mer = str(meridiano or '').strip().lower()
    if mer.startswith('p') and h < 12:
        h += 12
    if mer.startswith('a') and h == 12:
        h = 0
    return f'{h:02d}:{m:02d}'


def _serializar(a):
    if a is None:
        return None
    return {
        'seguimiento': a.seguimiento,
        'resultado': a.resultado,
        'motivo': a.motivo,
        'observacion': a.observacion,
        'usuario': a.usuario,
        'usuario_creo': a.usuario_creo,
        'fecha': a.fecha.strftime('%Y-%m-%d %H:%M') if a.fecha else None,
    }


# ── Médicos con agenda ───────────────────────────────────────────────────────
SQL_MEDICOS = """
SELECT c.cod_medi, MAX(ISNULL(sm.nombre, '')) AS nombre, COUNT(*) AS total,
       SUM(CASE WHEN UPPER(LTRIM(RTRIM(ISNULL(c.estado, '')))) IN ('C', 'NC')
                  OR UPPER(LTRIM(RTRIM(ISNULL(c.estado, '')))) LIKE 'CA%%' THEN 1 ELSE 0 END) AS canceladas
FROM citas c
LEFT JOIN sis_medi sm ON sm.codigo = c.cod_medi
WHERE CONVERT(date, c.fecha) = %s
GROUP BY c.cod_medi
ORDER BY MAX(ISNULL(sm.nombre, ''))
"""


class MedicosAgendaView(APIView):
    permission_classes = [PuedeAuditarCitas]

    def get(self, request):
        fecha = _fecha(request.GET.get('fecha'), date.today())
        with connections['zeussalud'].cursor() as cur:
            cur.execute(SQL_MEDICOS, [fecha])
            filas = cur.fetchall()
        auditadas = defaultdict(int)
        for cod in AuditoriaCita.objects.filter(fecha_cita=fecha, seguimiento='AUDITADA').values_list('cod_medico', flat=True):
            auditadas[cod] += 1
        medicos = [{
            'cod_medico': int(cod),
            'nombre': (nombre or '').strip() or f'Médico {cod}',
            'citas': int(total),
            'canceladas': int(canc or 0),
            'auditadas': auditadas.get(int(cod), 0),
        } for cod, nombre, total, canc in filas if cod is not None]
        return Response({'fecha': fecha.isoformat(), 'medicos': medicos})


# ── Agenda del médico ────────────────────────────────────────────────────────
SQL_AGENDA = """
SELECT c.id, c.hora, c.meridiano, LTRIM(RTRIM(ISNULL(c.estado, ''))),
       LTRIM(RTRIM(ISNULL(sp.tipo_id, ''))), LTRIM(RTRIM(ISNULL(sp.num_id, ''))),
       LTRIM(RTRIM(ISNULL(sp.primer_nom, '') + ' ' + ISNULL(sp.segundo_nom, '') + ' '
                   + ISNULL(sp.primer_ape, '') + ' ' + ISNULL(sp.segundo_ape, ''))),
       LTRIM(RTRIM(ISNULL(sp.telefono, ''))),
       ISNULL(se.nombre, ISNULL(c.empresa, '')), ISNULL(ct.nombre, ISNULL(c.contrato, '')),
       ISNULL(sa.nombre, ''), LTRIM(RTRIM(ISNULL(c.observacion, ''))),
       ISNULL(sm.nombre, '')
FROM citas c
LEFT JOIN sis_paci sp   ON sp.autoid = c.autoid
LEFT JOIN sis_empre se  ON se.codigo = c.empresa
LEFT JOIN contratos ct  ON ct.codigo = TRY_CAST(c.contrato AS BIGINT)
LEFT JOIN sis_asunto sa ON sa.id = c.asunto
LEFT JOIN sis_medi sm   ON sm.codigo = c.cod_medi
WHERE c.cod_medi = %s AND CONVERT(date, c.fecha) = %s
"""

SQL_CUPS = """
SELECT cpa.IdCita, cpa.CodProcedimiento, ISNULL(cpa.NomProcedimiento, '')
FROM citas_procedimientos_asuntos cpa
JOIN citas c ON c.id = cpa.IdCita
WHERE c.cod_medi = %s AND CONVERT(date, c.fecha) = %s
UNION ALL
SELECT cp.id_cita, cp.id_procedimiento, ISNULL(pr.DescripcionCups, '')
FROM citas_procedimientos cp
JOIN citas c ON c.id = cp.id_cita
LEFT JOIN sis_proc pr ON pr.codigo = cp.id_procedimiento AND pr.tipo = cp.tipo
WHERE c.cod_medi = %s AND CONVERT(date, c.fecha) = %s
"""


def agenda_zeus(cod_medico, fecha):
    with connections['zeussalud'].cursor() as cur:
        cur.execute(SQL_AGENDA, [cod_medico, fecha])
        filas = cur.fetchall()
        cur.execute(SQL_CUPS, [cod_medico, fecha, cod_medico, fecha])
        cups_filas = cur.fetchall()
    cups = defaultdict(list)
    for id_cita, cod, nom in cups_filas:
        cups[int(id_cita)].append({'cups': str(cod or '').strip(), 'nombre': ' '.join(_reparar_texto(str(nom or '')).split())})
    hoy = date.today()
    citas = []
    for (cid, hora, mer, estado, tipo_id, num_id, paciente, tel, entidad, contrato, servicio, obs,
         medico) in filas:
        citas.append({
            'cita_id': int(cid),
            'hora': _hora_24(hora, mer),
            'estado': estado,
            'estado_cita': estado_cita(estado, fecha, hoy),
            'tipo_id': tipo_id,
            'documento': num_id,
            'paciente': ' '.join(paciente.split()),
            'telefono': tel,
            'entidad': ' '.join(str(entidad).split()),
            'contrato': ' '.join(str(contrato).split()),
            'servicio': ' '.join(_reparar_texto(str(servicio)).split()),
            'observacion_cita': obs,
            'medico': ' '.join(str(medico).split()),
            'cups': cups.get(int(cid), []),
        })
    citas.sort(key=lambda c: (c['hora'], c['cita_id']))
    return citas


class AgendaMedicoView(APIView):
    permission_classes = [PuedeAuditarCitas]

    def get(self, request):
        fecha = _fecha(request.GET.get('fecha'))
        try:
            cod = int(request.GET.get('cod_medico'))
        except (TypeError, ValueError):
            cod = None
        if not fecha or cod is None:
            return Response({'error': 'Indique fecha (YYYY-MM-DD) y cod_medico.'}, status=400)
        citas = agenda_zeus(cod, fecha)
        auds = {a.cita_id: a for a in AuditoriaCita.objects.filter(cita_id__in=[c['cita_id'] for c in citas])}
        for c in citas:
            c['auditoria'] = _serializar(auds.get(c['cita_id']))
        activas = [c for c in citas if c['estado_cita'] != 'cancelada']
        def cuenta(campo, valor):
            return sum(1 for c in activas if c['auditoria'] and c['auditoria'][campo] == valor)
        resumen = {
            'citas': len(citas),
            'canceladas': len(citas) - len(activas),
            'auditadas': cuenta('seguimiento', 'AUDITADA'),
            'en_gestion': cuenta('seguimiento', 'EN_GESTION'),
            **{r.lower(): cuenta('resultado', r) for r, _ in RESULTADOS},
        }
        resumen['pendientes'] = len(activas) - resumen['auditadas']
        return Response({
            'fecha': fecha.isoformat(), 'cod_medico': cod,
            'medico': citas[0]['medico'] if citas else '',
            'usuario': _usuario(request),
            'catalogo': catalogo(),
            'resumen': resumen,
            'citas': citas,
        })


# ── Guardar seguimiento ──────────────────────────────────────────────────────
class GuardarAuditoriaView(APIView):
    """Body: {cita_id, fecha, cod_medico, seguimiento, resultado, motivo, observacion}.
    La cita se vuelve a leer de Zeus para guardar la foto (no se confía en lo que mande el navegador)."""
    permission_classes = [PuedeAuditarCitas]

    def post(self, request):
        d = request.data
        fecha = _fecha(d.get('fecha'))
        try:
            cita_id, cod = int(d.get('cita_id')), int(d.get('cod_medico'))
        except (TypeError, ValueError):
            return Response({'error': 'cita_id y cod_medico son obligatorios.'}, status=400)
        if not fecha:
            return Response({'error': 'fecha es obligatoria (YYYY-MM-DD).'}, status=400)
        seguimiento = str(d.get('seguimiento') or 'SIN_AUDITAR').upper()
        resultado = str(d.get('resultado') or '').upper()
        motivo = str(d.get('motivo') or '').upper()
        observacion = str(d.get('observacion') or '').strip()
        error = validar(seguimiento, resultado, motivo, observacion)
        if error:
            return Response({'error': error}, status=400)

        cita = next((c for c in agenda_zeus(cod, fecha) if c['cita_id'] == cita_id), None)
        if cita is None:
            return Response({'error': 'La cita no pertenece a la agenda de ese médico en esa fecha.'}, status=404)

        usuario = _usuario(request)
        a = AuditoriaCita.objects.filter(cita_id=cita_id).first() or AuditoriaCita(cita_id=cita_id, usuario_creo=usuario)
        a.fecha_cita, a.cod_medico = fecha, cod
        a.medico = cita['medico'][:150]
        a.paciente = cita['paciente'][:200]
        a.documento = cita['documento'][:30]
        a.entidad = cita['entidad'][:150]
        a.servicio = cita['servicio'][:150]
        a.estado_cita = cita['estado'][:10]
        a.seguimiento, a.resultado, a.motivo = seguimiento, resultado, motivo
        a.observacion, a.usuario = observacion, usuario
        a.save()
        return Response({'ok': True, 'cita_id': cita_id, 'auditoria': _serializar(a)})


# ── Indicadores ──────────────────────────────────────────────────────────────
SQL_CITAS_RANGO = """
SELECT CONVERT(date, c.fecha), c.cod_medi, MAX(ISNULL(sm.nombre, '')), COUNT(*)
FROM citas c
LEFT JOIN sis_medi sm ON sm.codigo = c.cod_medi
WHERE CONVERT(date, c.fecha) BETWEEN %s AND %s
  AND NOT (UPPER(LTRIM(RTRIM(ISNULL(c.estado, '')))) IN ('C', 'NC')
           OR UPPER(LTRIM(RTRIM(ISNULL(c.estado, '')))) LIKE 'CA%%')
  {filtro}
GROUP BY CONVERT(date, c.fecha), c.cod_medi
"""


def _pct(a, b):
    return round(a / b, 4) if b else None


class IndicadoresView(APIView):
    permission_classes = [PuedeAuditarCitas]

    def get(self, request):
        hoy = date.today()
        hasta = _fecha(request.GET.get('hasta'), hoy)
        desde = _fecha(request.GET.get('desde'), hasta.replace(day=1))
        if desde > hasta:
            desde, hasta = hasta, desde
        if (hasta - desde).days > 366:
            return Response({'error': 'El rango máximo es de un año.'}, status=400)
        try:
            cod = int(request.GET['cod_medico']) if request.GET.get('cod_medico') else None
        except ValueError:
            cod = None
        usuario = (request.GET.get('usuario') or '').strip()

        sql, params = SQL_CITAS_RANGO, [desde, hasta]
        if cod is not None:
            sql, params = sql.format(filtro='AND c.cod_medi = %s'), params + [cod]
        else:
            sql = sql.format(filtro='')
        with connections['zeussalud'].cursor() as cur:
            cur.execute(sql, params)
            agenda = cur.fetchall()

        qs = AuditoriaCita.objects.filter(fecha_cita__range=(desde, hasta))
        if cod is not None:
            qs = qs.filter(cod_medico=cod)
        usuarios_todos = sorted(set(qs.exclude(usuario='').values_list('usuario', flat=True)))
        if usuario:
            qs = qs.filter(Q(usuario=usuario) | Q(usuario_creo=usuario))
        auds = [a for a in qs if not es_cancelada(a.estado_cita)]

        citas_agenda = defaultdict(int)       # (fecha, cod) → citas no canceladas
        nombres = {}
        for f, cm, nombre, n in agenda:
            f = f if isinstance(f, date) else _fecha(str(f)[:10])
            citas_agenda[(f, int(cm))] += int(n)
            nombres[int(cm)] = (nombre or '').strip() or f'Médico {cm}'

        aud_por_agenda = defaultdict(int)
        for a in auds:
            if a.seguimiento == 'AUDITADA':
                aud_por_agenda[(a.fecha_cita, a.cod_medico)] += 1

        total_citas = sum(citas_agenda.values())
        auditadas = sum(1 for a in auds if a.seguimiento == 'AUDITADA')
        en_gestion = sum(1 for a in auds if a.seguimiento == 'EN_GESTION')
        por_resultado = {r: sum(1 for a in auds if a.resultado == r) for r, _ in RESULTADOS}
        completas = sum(1 for k, n in citas_agenda.items() if aud_por_agenda.get(k, 0) >= n)
        parciales = sum(1 for k, n in citas_agenda.items() if 0 < aud_por_agenda.get(k, 0) < n)

        def fila():
            return {'citas': 0, 'auditadas': 0, 'en_gestion': 0, 'confirmadas': 0, 'reprogramadas': 0,
                    'canceladas': 0, 'agendas': 0, 'agendas_completas': 0}
        clave_res = {'CONFIRMADA': 'confirmadas', 'REPROGRAMADA': 'reprogramadas', 'CANCELADA': 'canceladas'}
        por_dia, por_medico = defaultdict(fila), defaultdict(fila)
        for (f, cm), n in citas_agenda.items():
            for d in (por_dia[f], por_medico[cm]):
                d['citas'] += n
                d['agendas'] += 1
                d['agendas_completas'] += aud_por_agenda.get((f, cm), 0) >= n
        por_usuario = defaultdict(lambda: {'auditadas': 0, 'en_gestion': 0, 'reprogramadas': 0, 'canceladas': 0,
                                           'dias': set(), 'agendas': set()})
        motivos = defaultdict(int)
        for a in auds:
            u = por_usuario[a.usuario or a.usuario_creo or 'Sin usuario']
            for d in (por_dia[a.fecha_cita], por_medico[a.cod_medico], u):
                if a.seguimiento == 'AUDITADA':
                    d['auditadas'] += 1
                elif a.seguimiento == 'EN_GESTION':
                    d['en_gestion'] += 1
                k = clave_res.get(a.resultado)
                if k and k in d:
                    d[k] += 1
            nombres.setdefault(a.cod_medico, a.medico or f'Médico {a.cod_medico}')
            u['dias'].add(a.fecha.date() if a.fecha else a.fecha_cita)
            u['agendas'].add((a.fecha_cita, a.cod_medico))
            if a.resultado and a.motivo:
                motivos[(a.resultado, a.motivo)] += 1

        novedades = [{
            'cita_id': a.cita_id, 'fecha_cita': a.fecha_cita.isoformat(), 'medico': a.medico,
            'paciente': a.paciente, 'documento': a.documento, 'entidad': a.entidad, 'servicio': a.servicio,
            'resultado': a.resultado, 'motivo': etiqueta_motivo(a.resultado, a.motivo),
            'observacion': a.observacion, 'usuario': a.usuario,
            'fecha': a.fecha.strftime('%Y-%m-%d %H:%M') if a.fecha else None,
        } for a in sorted(auds, key=lambda x: x.fecha, reverse=True)
            if a.resultado in ('REPROGRAMADA', 'CANCELADA', 'PENDIENTE')]
        con_resultado = sum(por_resultado.values())

        return Response({
            'desde': desde.isoformat(), 'hasta': hasta.isoformat(),
            'usuarios': usuarios_todos,
            'catalogo': catalogo(),
            'resumen': {
                'citas': total_citas,
                'auditadas': auditadas,
                'en_gestion': en_gestion,
                'sin_auditar': max(total_citas - auditadas - en_gestion, 0),
                'cobertura': _pct(auditadas, total_citas),
                **{r.lower(): n for r, n in por_resultado.items()},
                'tasa_novedad': _pct(por_resultado['REPROGRAMADA'] + por_resultado['CANCELADA'], auditadas),
                'agendas': len(citas_agenda),
                'agendas_completas': completas,
                'agendas_parciales': parciales,
                'agendas_sin_auditar': len(citas_agenda) - completas - parciales,
                'auditores': len(por_usuario),
            },
            'resultados': [{'resultado': r, 'label': t, 'cantidad': por_resultado[r],
                            'pct': _pct(por_resultado[r], con_resultado)} for r, t in RESULTADOS],
            'motivos': sorted([{'resultado': r, 'motivo': m, 'label': etiqueta_motivo(r, m), 'cantidad': n,
                                'pct': _pct(n, por_resultado.get(r, 0))}
                               for (r, m), n in motivos.items()], key=lambda x: -x['cantidad']),
            'por_dia': [{'fecha': f.isoformat(), **v, 'cobertura': _pct(v['auditadas'], v['citas'])}
                        for f, v in sorted(por_dia.items())],
            'por_medico': sorted([{'cod_medico': cm, 'medico': nombres.get(cm, f'Médico {cm}'), **v,
                                   'cobertura': _pct(v['auditadas'], v['citas'])} for cm, v in por_medico.items()],
                                 key=lambda x: -x['citas']),
            'por_usuario': sorted([{'usuario': k, 'auditadas': v['auditadas'], 'en_gestion': v['en_gestion'],
                                    'reprogramadas': v['reprogramadas'], 'canceladas': v['canceladas'],
                                    'dias_con_auditoria': len(v['dias']), 'agendas': len(v['agendas'])}
                                   for k, v in por_usuario.items()], key=lambda x: -x['auditadas']),
            'novedades': novedades[:300],
        })
