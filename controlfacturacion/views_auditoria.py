"""
Auditoría de honorarios médicos — /api/v2/gestion-facturacion/auditoria/...

  GET  resumen/?periodo=YYYY-MM                → médicos del mes con su total de honorarios
  GET  medico/<cod>/?periodo=                  → líneas del médico (cod 0 = sin médico asignado)
  POST linea/                                  → OK / Glosa / ajuste / observación (una o varias líneas)
  POST cerrar/                                 → cierra o reabre la auditoría de un médico
  GET  exportar/?periodo=&cod_medico=&formato= → Excel COM-F-002-V1 (general | fisiatria)
  GET  tarifas/  · POST tarifas/importar/ · POST tarifas/<id>/ · POST tarifas/asignar-medico/
  GET  medicos/
  POST lumier/cargar/ · GET lumier/hallazgos/?periodo= · POST lumier/resolver/
  GET  sin-facturar/?periodo= [&exportar=1]     → servicios sin número de factura en SIESA
  GET  sin-tarifa/?periodo=                     → CUPS facturados por cada médico que no tienen tarifa
  GET  indicadores/?desde=YYYY-MM&hasta=YYYY-MM  → glosas y pagos por médico (de las líneas auditadas)
  GET  errores-resultados/?periodo=             → errores del médico en los resultados (revisión de resultados)

Reglas en controlfacturacion/services/honorarios.py.
"""

import hashlib
import html
import io
import os
import re
import tempfile
import threading
import time
from collections import Counter, defaultdict
from copy import copy
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.db import connections, transaction
from django.http import HttpResponse, JsonResponse
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from gedocumental.services.ai_revision import _reparar_texto
from .models import AuditoriaCierre, AuditoriaLinea, LumierEstudio, ResolucionLumier, TarifaHonorario
from .services import honorarios as h
from .services import cantidad_documentos as cdoc
from .services import cantidad_resultado as cres
from .services import medico_resultado as mres

PLANTILLAS = os.path.join(os.path.dirname(__file__), 'plantillas')
SIN_MEDICO = 0
MESES = ['ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO', 'JULIO', 'AGOSTO', 'SEPTIEMBRE',
         'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE']
# Columnas del formato de Fisiatría
COLUMNAS_FISIATRIA = [('EMG', ('930860', '930801', '930820')), ('VCN', ('891509',)),
                      ('REF H', ('891515',)), ('ONDA F', ('891514',))]


# ── helpers ──────────────────────────────────────────────────────────────────

def _periodo(request) -> str:
    p = request.GET.get('periodo') or (request.data.get('periodo') if request.method == 'POST' else '') or ''
    return p if re.fullmatch(r'\d{4}-\d{2}', str(p)) else h.periodo_anterior()


def _usuario(request) -> str:
    u = getattr(request, 'user', None)
    if u is None or not getattr(u, 'is_authenticated', False):
        return ''
    return (getattr(u, 'nombre', '') or u.get_full_name() or u.get_username() or '').strip()


def _dec(valor) -> Decimal | None:
    if valor in (None, ''):
        return None
    try:
        return Decimal(str(valor).replace(',', ''))
    except InvalidOperation:
        return None


def _num(v):
    return float(v) if v is not None else None


# Caché de los datos que no son del auditor: construir() cruza Zeus, GE (documentos) y el médico de los resultados
# (~20 s por mes) y se llamaba en cada clic (resumen, detalle de cada médico, cada OK/glosa). Esos datos se guardan
# unos minutos; las decisiones del auditor, tarifas, Lumier y cierres se leen siempre en vivo.
# invalidar_cache_auditoria() los descarta (fin de la lectura de resultados, ?refrescar=1).
CACHE_AUDITORIA_SEG = 600
_CACHE_AUD_VERSION = 'aud-version'


def invalidar_cache_auditoria():
    try:
        cache.incr(_CACHE_AUD_VERSION)
    except ValueError:
        cache.set(_CACHE_AUD_VERSION, 2, None)


# Pasados CACHE_AUDITORIA_SEG se sigue respondiendo con lo guardado y se recalcula por detrás (nadie espera); pasado
# CACHE_AUDITORIA_MAX_SEG (o tras invalidar) se recalcula en la consulta
CACHE_AUDITORIA_MAX_SEG = 6 * 3600


def _guardar_memo(clave, fn, args):
    valor = fn(*args)
    cache.set(clave, (time.time(), valor), CACHE_AUDITORIA_MAX_SEG)
    return valor


def _refrescar_memo(clave, fn, args):
    try:
        _guardar_memo(clave, fn, args)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('No se pudo refrescar la caché %s', clave)
    finally:
        cache.delete(f"{clave}:refrescando")
        connections.close_all()


def _memo(nombre: str, fn, *args):
    """fn(*args) guardado en caché (la caché devuelve una copia: el llamador la puede modificar)."""
    version = cache.get_or_set(_CACHE_AUD_VERSION, 1, None)
    clave = f"aud:{version}:{nombre}:{hashlib.md5(repr(args).encode()).hexdigest()}"
    guardado = cache.get(clave)
    if guardado is None:
        return _guardar_memo(clave, fn, args)
    hora, valor = guardado
    if time.time() - hora > CACHE_AUDITORIA_SEG and cache.add(f"{clave}:refrescando", 1, 900):
        threading.Thread(target=_refrescar_memo, args=(clave, fn, args), daemon=True).start()
    return valor


def precalentar_auditoria(periodo: str | None = None):
    """Calcula por detrás la auditoría del mes (por defecto el vencido) para dejar la caché lista."""
    def correr():
        try:
            time.sleep(5)
            construir(periodo or h.periodo_anterior())
        except Exception:
            import logging
            logging.getLogger(__name__).exception('No se pudo precalentar la auditoría')
        finally:
            connections.close_all()
    threading.Thread(target=correr, daemon=True).start()


def _orden(conjunto) -> tuple:
    return tuple(sorted(conjunto))


def medicos_zeus() -> list[dict]:
    with connections['zeussalud'].cursor() as cur:
        cur.execute("SELECT codigo, nombre, especialidad FROM Medicos")
        return [{'codigo': int(r[0]), 'nombre': ' '.join(_reparar_texto(r[1] or '').split()),
                 'especialidad': ' '.join(_reparar_texto(r[2] or '').split())} for r in cur.fetchall()]


def _medicos_activos() -> set:
    with connections['zeussalud'].cursor() as cur:
        cur.execute("""SELECT DISTINCT TRY_CAST(cod_medico AS INT) FROM sis_deta
                       WHERE fecha_servicio >= DATEADD(month, -6, GETDATE()) AND ISNULL(cod_medico, '') <> ''""")
        return {r[0] for r in cur.fetchall() if r[0]}


# Días de diferencia entre la fecha de servicio de SIESA y la de la atención (cita / HC) a partir de los cuales vale
# la de la atención: SIESA corre la fecha de servicio de algunas admisiones al facturar (consulta atendida el 03/10
# con fecha de servicio 01/11; consultas de julio con fecha 01/10, ya pagadas en su mes). La nómina de octubre de
# los neurólogos usa la fecha de la atención (verificado 2026-12-10 con los archivos de honorarios de octubre).
DIAS_FECHA_ATENCION = 3
# Primer mes auditado en el sistema: los estudios del sueño anteriores no entran al control de pagos
INICIO_CONTROL_SUENO = '2026-10'


def _lineas_zeus(periodo: str) -> list[dict]:
    return _memo('lineas_zeus', _lineas_zeus_sin_cache, periodo)


def _lineas_zeus_sin_cache(periodo: str) -> list[dict]:
    inicio, fin = h.rango_periodo(periodo)
    with connections['zeussalud'].cursor() as cur:
        cur.execute(
            """
            SELECT sd.id, sd.estudio, r.fecha_real,
                   LTRIM(RTRIM(ISNULL(sd.cod_servicio, ''))), sd.descripcion, sd.cantidad, sd.total,
                   TRY_CAST(sd.cod_medico AS INT),
                   LTRIM(RTRIM(COALESCE(sp.primer_nom,'') + ' ' + COALESCE(sp.segundo_nom,'') + ' '
                         + COALESCE(sp.primer_ape,'') + ' ' + COALESCE(sp.segundo_ape,''))),
                   LTRIM(RTRIM(ISNULL(sp.tipo_id, ''))), LTRIM(RTRIM(ISNULL(sp.num_id, ''))),
                   LTRIM(RTRIM(COALESCE(NULLIF(LTRIM(RTRIM(ct.alias)), ''), ct.nombre, ''))),
                   CASE WHEN ISNULL(sm.Prefijo, '') <> ''
                        THEN LTRIM(RTRIM(sm.Prefijo)) + ' ' + LTRIM(RTRIM(ISNULL(sm.NumeroFactura, '')))
                        ELSE '' END,
                   CAST(sd.fecha_servicio AS DATE),
                   CASE WHEN LEFT(LTRIM(sd.cod_servicio), 4) IN ('8902', '8903')
                             AND NOT EXISTS (SELECT 1 FROM hcingres hc WHERE hc.con_estudio = sd.estudio)
                        THEN 1 ELSE 0 END
            FROM sis_deta sd
            JOIN sis_maes sm       ON sm.con_estudio = sd.estudio
            LEFT JOIN sis_paci sp  ON sm.autoid = sp.autoid
            LEFT JOIN contratos ct ON sm.contrato = ct.codigo
            -- Fecha de la atención: la cita vigente o, sin cita, la apertura de la historia clínica
            OUTER APPLY (SELECT COALESCE(
                (SELECT MIN(CAST(c.fecha AS DATE)) FROM citas c WHERE c.estudio = sd.estudio
                   AND LTRIM(RTRIM(ISNULL(c.estado, ''))) NOT IN ('C', 'CA', 'NC', 'I', 'IN', 'INC')),
                (SELECT MIN(CAST(hc.fecha_ing AS DATE)) FROM hcingres hc WHERE hc.con_estudio = sd.estudio)) AS fecha) a
            OUTER APPLY (SELECT CASE WHEN a.fecha IS NOT NULL
                                      AND ABS(DATEDIFF(day, a.fecha, sd.fecha_servicio)) > %s
                                     THEN a.fecha ELSE CAST(sd.fecha_servicio AS DATE) END AS fecha_real) r
            WHERE sd.fecha_servicio >= DATEADD(month, -8, CAST(%s AS DATE))
              AND sd.fecha_servicio < DATEADD(month, 4, CAST(%s AS DATE))
              -- Del mes por la atención o por la admisión en SIESA (ver _por_mes_de_lectura)
              AND ((r.fecha_real >= %s AND r.fecha_real < %s)
                   OR (sd.fecha_servicio >= %s AND sd.fecha_servicio < %s))
              AND sd.TipoItem = 'Procedimiento'
              AND ISNULL(sd.ItemRevertido, 0) = 0
              AND ISNULL(sm.estado, '') <> 'N'
              -- Cita cancelada o inasistida: la admisión tiene citas y ninguna quedó vigente
              AND NOT (EXISTS (SELECT 1 FROM citas c WHERE c.estudio = sd.estudio)
                       AND NOT EXISTS (SELECT 1 FROM citas c WHERE c.estudio = sd.estudio
                                       AND LTRIM(RTRIM(ISNULL(c.estado, ''))) NOT IN ('C', 'CA', 'NC', 'I', 'IN', 'INC')))
              -- Procedimiento del médico en consultorio (bloqueos 0531, infiltraciones/toxina 8614, biopsias 8511) con la
              -- cita sin atender (CC): siempre quedan en 'A' cuando se hacen (caso 42171, toxina no atendida)
              AND NOT (LEFT(LTRIM(sd.cod_servicio), 4) IN ('0531', '8614', '8511')
                       AND EXISTS (SELECT 1 FROM citas c WHERE c.estudio = sd.estudio)
                       AND NOT EXISTS (SELECT 1 FROM citas c WHERE c.estudio = sd.estudio
                                       AND LTRIM(RTRIM(ISNULL(c.estado, ''))) = 'A'))
              -- Consulta sin historia clínica en Zeus: el paciente no fue atendido (caso 34858). Salvo la admisión que
              -- facturación crea SIN cita y ya facturada (jornadas, consultas sin HC en Zeus; casos 42272/42273
              -- Dra. Angélica, 2026-12-29): se muestra con alerta
              AND NOT (LEFT(LTRIM(sd.cod_servicio), 4) IN ('8902', '8903')
                       AND NOT EXISTS (SELECT 1 FROM hcingres hc WHERE hc.con_estudio = sd.estudio)
                       AND (EXISTS (SELECT 1 FROM citas c WHERE c.estudio = sd.estudio)
                            OR ISNULL(sm.Prefijo, '') = ''))
            """,
            [DIAS_FECHA_ATENCION, inicio.isoformat(), fin.isoformat(), inicio.isoformat(), fin.isoformat(),
             inicio.isoformat(), fin.isoformat()],
        )
        filas = cur.fetchall()
    lineas = []
    for (sid, estudio, fecha, cod, desc, cant, total, medico, paciente, tipo_id, num_id, contrato,
         factura, fecha_siesa, sin_hc) in filas:
        if h.excluido(cod):
            continue
        lineas.append({
            'sis_deta_id': int(sid), 'estudio': int(estudio), 'fecha': fecha,
            'cod_servicio': h.norm_cups(cod), 'descripcion': _texto_zeus(desc),
            'cantidad': float(cant or 1), 'valor_facturado': Decimal(str(total or 0)),
            'cod_medico_zeus': int(medico) if medico else SIN_MEDICO,
            'paciente': _reparar_texto(' '.join((paciente or '').split())),
            'tipo_id': tipo_id or '', 'documento': re.sub(r'\D', '', num_id or ''),
            'contrato': _reparar_texto(contrato or ''), 'factura': factura or '',
            'fecha_siesa': fecha_siesa if fecha_siesa != fecha else None, 'sin_hc': bool(sin_hc),
        })
    lineas = _sin_consultas_duplicadas(lineas)
    lineas = _por_mes_de_lectura(lineas)
    return [l for l in lineas if inicio <= l['fecha'] < fin]


def _texto_zeus(texto) -> str:
    """Descripción de Zeus legible: repara la doble codificación y las entidades HTML que deja la historia clínica
    web ("NEUROLOG&amp;Iacute;A", codificado varias veces)."""
    texto = _reparar_texto(texto or '')
    for _ in range(10):   # cada vez que se edita la historia se codifica otra vez (&amp;amp;amp;Iacute;)
        previo, texto = texto, html.unescape(texto)
        if texto == previo:
            break
    return texto.strip()


def _sin_consultas_duplicadas(lineas: list[dict]) -> list[dict]:
    """
    Una consulta se paga una vez por admisión. En SIESA a veces queda cargada dos veces: la carga admisiones y el
    médico la vuelve a agregar al cerrar la historia clínica (caso 39449, ~17 en nov-dic 2026). Se deja la primera
    (la de admisiones) y se marca para avisar que en SIESA está repetida.
    """
    vistas, salida = {}, []
    for l in sorted(lineas, key=lambda x: x['sis_deta_id']):
        if h.categoria(l['cod_servicio'], l['descripcion']) == 'CONSULTAS':
            clave = (l['estudio'], h.cups_base(l['cod_servicio']))
            if clave in vistas:
                vistas[clave]['repetida_siesa'] = vistas[clave].get('repetida_siesa', 1) + 1
                continue
            vistas[clave] = l
        salida.append(l)
    return salida


def _mes(fecha) -> str:
    return f"{fecha:%Y-%m}"


def _por_mes_de_lectura(lineas: list[dict]) -> list[dict]:
    """
    Atendido en un mes (cita / HC) pero admisionado en SIESA en un mes posterior, y con el RESULTADO cargado en GE en
    ese mes posterior o después: el médico lo leyó en ese mes y se paga allá, no en el de la atención (regla
    2026-12-16: estudios del sueño y EEG de noviembre admisionados y leídos en diciembre). Sin resultado, o con el
    resultado cargado antes, se queda en el mes de la atención. Lo ya pagado en el mes de la atención (auditoría
    cerrada o nómina registrada con registrar_pagos) no se mueve.
    """
    candidatas = [l for l in lineas if l['fecha_siesa'] and _mes(l['fecha_siesa']) > _mes(l['fecha'])]
    if not candidatas:
        return lineas
    from django.db.models import Min
    from gedocumental.models import ArchivoFacturacion
    estudios = sorted({l['estudio'] for l in candidatas})
    carga = {}
    for i in range(0, len(estudios), 1000):
        carga.update(dict(ArchivoFacturacion.objects.filter(Admision_id__in=estudios[i:i + 1000],
                                                            Tipo__iexact='RESULTADO')
                          .values('Admision_id').annotate(m=Min('FechaCreacionArchivo'))
                          .values_list('Admision_id', 'm')))
    ids = [l['sis_deta_id'] for l in candidatas]
    cierres = set(AuditoriaCierre.objects.values_list('periodo', 'cod_medico'))
    pagadas = {}
    for i in range(0, len(ids), 1000):
        for d in AuditoriaLinea.objects.filter(sis_deta_id__in=ids[i:i + 1000]):
            if d.usuario == 'registrar_pagos' or (d.periodo, d.cod_medico) in cierres:
                pagadas[d.sis_deta_id] = d.periodo
    for l in candidatas:
        cargado = carga.get(l['estudio'])
        if not cargado or _mes(cargado) < _mes(l['fecha_siesa']):
            continue
        if pagadas.get(l['sis_deta_id']) == _mes(l['fecha']):
            continue
        l['fecha_atencion'], l['resultado_cargado'] = l['fecha'], cargado.date()
        l['fecha'], l['fecha_siesa'] = l['fecha_siesa'], None
    return lineas


def _agenda_zeus(periodo: str, cods: set) -> dict:
    """
    {cod_medico: [bloques]} de la agenda de Zeus (programacion_medico_detalle) en el mes. Cuenta los cupos
    programados (no bloqueados, o bloqueados pero con cita).
    """
    if not cods:
        return {}
    inicio, fin = h.rango_periodo(periodo)
    marcas = ', '.join(['%s'] * len(cods))
    with connections['zeussalud'].cursor() as cur:
        cur.execute(
            f"""SELECT d.Medico, CAST(d.Fecha AS DATE), d.IdProgramacionMedico, ISNULL(pm.intervalo, 0),
                       MIN(CONVERT(VARCHAR(5), d.Fecha, 108)), MAX(CONVERT(VARCHAR(5), d.Fecha, 108)), COUNT(*)
                FROM programacion_medico_detalle d
                JOIN programacion_medico pm ON pm.id = d.IdProgramacionMedico
                WHERE d.Medico IN ({marcas}) AND d.Fecha >= %s AND d.Fecha < %s
                  AND ISNULL(d.SinProgramacion, 0) = 0
                  AND (ISNULL(d.Bloqueado, 0) = 0 OR d.IdCita IS NOT NULL)
                GROUP BY d.Medico, CAST(d.Fecha AS DATE), d.IdProgramacionMedico, pm.intervalo""",
            [*sorted(cods), inicio.isoformat(), fin.isoformat()])
        filas = cur.fetchall()
    agenda = defaultdict(list)
    for medico, dia, _, intervalo, ini, fin_, cupos in filas:
        agenda[int(medico)].append({'dia': dia, 'inicio': ini, 'fin': fin_, 'intervalo': int(intervalo),
                                    'cupos': int(cupos)})
    return agenda


def _lineas_agenda(periodo: str, valor_hora: dict) -> list[dict]:
    """Una línea por día de agenda de cada médico pagado por hora: horas × valor de la hora."""
    lineas = []
    for cod, bloques in _agenda_zeus(periodo, set(valor_hora)).items():
        for d in h.horas_agenda(bloques):
            texto = ' y '.join(f"{b['inicio']}–{b['fin']}" for b in d['bloques'])
            horas = d['horas']
            lineas.append({
                'sis_deta_id': h.id_agenda(d['dia'], cod), 'estudio': 0, 'fecha': d['dia'],
                'cod_servicio': 'AGENDA', 'descripcion': f"{texto} ({float(horas):g} h)",
                'cantidad': float(horas), 'valor_facturado': Decimal(0), 'cod_medico_zeus': cod,
                'paciente': 'HORAS DE AGENDA', 'tipo_id': '', 'documento': '', 'contrato': '', 'factura': '',
                'tipo': 'AGENDA', 'bloques': [{'inicio': b['inicio'], 'fin': b['fin'], 'horas': float(b['horas'])}
                                               for b in d['bloques']],
                '_valor_hora': valor_hora[cod],
            })
    return lineas


def _clave_md(sid):
    return f"MD:{sid}"


def _estado_resultado(l: dict, mr: dict | None, medicos: dict, resoluciones: dict) -> dict:
    """
    ¿El médico al que se le paga la línea firma el RESULTADO cargado en GE de esa admisión?
    OK | OTRO (lo firma otro médico) | PENDIENTE (aún no hay resultado cargado) | SIN_LEER (cargado, falta leerlo)
    | SIN_MEDICO (leído, no se identificó el médico) | NO_APLICA (agenda, sedación, sin médico)
    """
    if (l['tipo'] != 'SERVICIO' or l['cod_medico'] == SIN_MEDICO
            or not h.valida_medico_resultado(l['cod_servicio'], l['descripcion'],
                                             medicos.get(l['cod_medico'], {}).get('especialidad', ''))):
        return {'estado': 'NO_APLICA'}
    if not mr:
        return {'estado': 'PENDIENTE'}
    firma = ', '.join(sorted(medicos.get(c, {}).get('nombre', str(c)) for c in mr['cods']))
    if mr['cods'] and l['cod_medico'] in mr['cods']:
        return {'estado': 'OK', 'firma': firma}
    if mr['cods']:
        clave = f"MR:{l['sis_deta_id']}"
        res = resoluciones.get(clave)
        return {'estado': 'OTRO', 'firma': firma, 'clave': clave, 'decision': res.decision if res else '',
                'cod_medico_resultado': next(iter(mr['cods'])) if len(mr['cods']) == 1 else None}
    if mr['sin_leer'] >= mr['archivos']:
        return {'estado': 'SIN_LEER'}
    clave = f"RS:{l['sis_deta_id']}"
    res = resoluciones.get(clave)
    return {'estado': 'SIN_MEDICO', 'leido': ' | '.join(mr['nombres']), 'clave': clave,
            'decision': res.decision if res else ''}


def construir(periodo: str) -> dict:
    """Líneas del mes con honorario calculado, decisiones del auditor y hallazgos de Lumier."""
    # CUPS que no se le cuentan a un médico en particular (ej. 890426 / 890202 al Dr. Carrasquilla)
    lineas = [l for l in _lineas_zeus(periodo) if not h.excluido_medico(l['cod_servicio'], l['cod_medico_zeus'])]
    medicos = {m['codigo']: m for m in _memo('medicos', medicos_zeus)}
    # Puntos de bloqueo MRC del mes de TODA la clínica (todos los médicos): divisor de la bolsa del Dr. Velasco
    puntos_bloqueo = h.puntos_bolsa_clinica(lineas)

    # Procedimientos de cada admisión (para la sedación escalonada)
    por_estudio = defaultdict(set)
    por_paciente_dia = defaultdict(set)   # la sedación va en una admisión aparte de la resonancia
    for l in lineas:
        if h.cups_base(l['cod_servicio']) != '998702':
            por_estudio[l['estudio']].add(h.cups_base(l['cod_servicio']))
            if h.categoria(l['cod_servicio'], l['descripcion']) != 'CONSULTAS':
                por_paciente_dia[(l['documento'], str(l['fecha'])[:10])].add(
                    (l['estudio'], h.cups_base(l['cod_servicio'])))

    # Cruce con Lumier
    estudios = list(LumierEstudio.objects.filter(periodo=periodo))
    lumier_cargado = bool(estudios)
    imagen = [l for l in lineas if h.es_imagen(l['cod_servicio'])]
    # Radiología se paga solo lo LEÍDO (regla 2026-12-11): el informe de Lumier del mes trae lo que se leyó en el mes,
    # también estudios de meses anteriores (el de octubre 2026 trae 107 de septiembre, que la nómina pagó en octubre).
    # Esas imágenes anteriores entran a este mes; las del mes que no están en el informe quedan en $0 (sin leer) y se
    # pagan en el mes cuyo informe las traiga
    ya_pagado = {}   # sis_deta_id -> periodo de la auditoría cerrada en que ya se pagó
    anteriores = _meses_anteriores(periodo, h.es_imagen) if lumier_cargado else []
    pareja, otro_cups, sin_pareja = (h.cruzar_lumier(imagen + anteriores, estudios) if lumier_cargado
                                     else ({}, {}, []))
    if lumier_cargado:
        leidos = set(pareja) | set(otro_cups)
        for l in imagen:
            if l['sis_deta_id'] not in leidos:
                l['sin_leer'] = True
        for l in anteriores:
            if l['sis_deta_id'] in leidos:
                l['leido_tarde'] = True
                lineas.append(l)
    # Estudios del sueño: el médico factura con su propio corte (Dra. Llanes ~23 al 22), así que se controla por
    # PAGO (regla 2026-12-11): entran los atendidos en el mes y los de los 2 meses anteriores que no se han pagado
    # en ninguna auditoría; lo que ya tomó otra auditoría no se vuelve a pagar
    lineas += _sueno_pendientes_anteriores(periodo, lineas)
    # Leídos tarde que ya quedaron pagados en la auditoría CERRADA de su mes: no se pagan otra vez
    tarde = [l['sis_deta_id'] for l in lineas if l.get('leido_tarde')]
    if tarde:
        cierres = set(AuditoriaCierre.objects.values_list('periodo', 'cod_medico'))
        for d in AuditoriaLinea.objects.filter(sis_deta_id__in=tarde, honorario_final__gt=0).exclude(periodo=periodo):
            if (d.periodo, d.cod_medico) in cierres:
                ya_pagado[d.sis_deta_id] = d.periodo
    # Imágenes a nombre de un médico que no las lee (ej. RX a un fisiatra): error de la admisión en SIESA. Si Lumier
    # dice quién lo leyó se le paga a ese radiólogo (más abajo); si no, la línea se descarta
    lineas = [l for l in lineas
              if l['sis_deta_id'] in pareja or l['sis_deta_id'] in otro_cups
              or not h.imagen_fuera_de_especialidad(l['cod_servicio'], l['descripcion'],
                                                    medicos.get(l['cod_medico_zeus'], {}).get('especialidad'))]
    # Sedación a nombre de un médico que no es anestesiólogo: error humano en SIESA, se descarta
    lineas = [l for l in lineas
              if not h.sedacion_fuera_de_especialidad(l['cod_servicio'], l['descripcion'],
                                                      medicos.get(l['cod_medico_zeus'], {}).get('especialidad'))]
    resoluciones = {r.clave: r for r in ResolucionLumier.objects.filter(periodo=periodo)}

    tarifas = defaultdict(list)
    for t in TarifaHonorario.objects.filter(activo=True, cod_medico__isnull=False):
        tarifas[t.cod_medico].append(t)
    # Médicos pagados por horas de agenda: valor de la hora = su tarifa "(HORA)" de entidades
    valor_hora = {}
    for cod, ts in tarifas.items():
        de_hora = [t for t in ts if h.es_tarifa_hora(t) and t.tipo == 'FIJO' and t.valor]
        if de_hora:
            valor_hora[cod] = max(t.valor for t in de_hora)
    for l in lineas:
        l['tipo'] = 'SERVICIO'
    lineas += _memo('agenda', _lineas_agenda, periodo, valor_hora)
    decisiones = {d.sis_deta_id: d for d in AuditoriaLinea.objects.filter(
        sis_deta_id__in=[l['sis_deta_id'] for l in lineas])} if lineas else {}
    # Médico que firma los RESULTADOS de cada admisión (leído con leer_medicos_resultados / botón de la pestaña)
    # Mientras se leen los resultados no se usa la caché: la pantalla debe ir mostrando lo que ya se leyó
    leyendo = bool(_leyendo())
    estudios_srv = _orden({l['estudio'] for l in lineas if l['tipo'] == 'SERVICIO'})
    res_medico = (mres.medicos_por_estudio(set(estudios_srv)) if leyendo
                  else _memo('medico_resultado', lambda e: mres.medicos_por_estudio(set(e)), estudios_srv))
    # Electrodiagnóstico: nervios / extremidades que trae el resultado (se paga por unidad)
    electro = _orden({l['estudio'] for l in lineas
                      if l['tipo'] == 'SERVICIO' and cres.es_electro(l['cod_servicio'])})
    cant_res = (cres.por_estudio(set(electro)) if leyendo
                else _memo('cantidad_resultado', lambda e: cres.por_estudio(set(e)), electro))
    # ORDEN y AUTORIZACION de cada admisión: la cantidad facturada debe estar soportada (revisión IA de GE)
    docs_adm = _memo('documentos', lambda e: cdoc.por_estudio(set(e)), estudios_srv)
    exigidos_adm = _memo('exigidos', lambda e: _documentos_exigidos(set(e)), estudios_srv)

    # Misma prestación (paciente, CUPS, día) en dos admisiones distintas: posible admisión duplicada en SIESA
    # (caso 2026-12-10: eco obstétrica en 33866 y 39219 el mismo día; la nómina la pagó una vez)
    por_prestacion = defaultdict(set)
    for l in lineas:
        if l['tipo'] == 'SERVICIO' and l['documento']:
            por_prestacion[(l['documento'], h.cups_base(l['cod_servicio']), l['fecha'])].add(l['estudio'])
    # Se paga una sola: la que está leída en Lumier o, si no, la primera admisión; las demás quedan en $0
    leidas_lumier = {l['estudio'] for l in lineas if l['sis_deta_id'] in pareja or l['sis_deta_id'] in otro_cups}
    ganadora = {k: min((e for e in ests if e in leidas_lumier), default=min(ests))
                for k, ests in por_prestacion.items() if len(ests) > 1}

    hallazgos, hallazgos_resultado = [], []
    for l in lineas:
        sid, alertas = l['sis_deta_id'], []
        if l['tipo'] == 'SERVICIO':
            otras = por_prestacion.get((l['documento'], h.cups_base(l['cod_servicio']), l['fecha']), set()) - {l['estudio']}
            if otras:
                clave_dup = (l['documento'], h.cups_base(l['cod_servicio']), l['fecha'])
                if ganadora.get(clave_dup, l['estudio']) != l['estudio']:
                    l['duplicado_de'] = ganadora[clave_dup]
                alertas.append(f"Posible duplicado: el mismo examen ese día en la admisión "
                               f"{', '.join(str(e) for e in sorted(otras))}"
                               + (" (esta no se paga)" if l.get('duplicado_de') else " (esta sí se paga)"))
        l['cod_medico'] = l['cod_medico_zeus']
        l['lumier'] = None
        base_hallazgo = {'sis_deta_id': sid, 'estudio': l['estudio'], 'fecha': l['fecha'],
                         'paciente': l['paciente'], 'documento': l['documento'], 'cups': l['cod_servicio'],
                         'examen': l['descripcion'],
                         'medico_zeus': medicos.get(l['cod_medico_zeus'], {}).get('nombre', 'Sin médico'),
                         'cod_medico_zeus': l['cod_medico_zeus']}
        emparejados = pareja.get(sid) or otro_cups.get(sid)
        if emparejados:
            e = emparejados[0]
            l['lumier'] = {'profesional': e.profesional, 'cod_medico': e.cod_medico,
                           'cups': e.cups, 'examen': e.examen, 'estudios': len(emparejados)}
            if sid in otro_cups:
                clave = f"CD:{sid}"
                hallazgos.append(dict(base_hallazgo, clave=clave, tipo='CUPS_DIFERENTE',
                                      medico_lumier=e.profesional, cod_medico_lumier=e.cod_medico,
                                      cups_lumier=e.cups, examen_lumier=e.examen))
                if clave not in resoluciones:
                    alertas.append(f"Lumier registra otro examen: {e.cups} {e.examen}")
            medicos_lumier = {x.cod_medico for x in emparejados}
            if medicos_lumier != {l['cod_medico_zeus']}:
                # Quien realmente lee el examen es el de Lumier: se le paga a él automáticamente (regla
                # 2026-11-23); solo si el auditor decide "Pagar a Zeus" se queda con el médico de Zeus
                res = resoluciones.get(_clave_md(sid))
                if res and res.decision == 'ZEUS':
                    pass
                elif e.cod_medico:
                    l['cod_medico'] = e.cod_medico
                    l['medico_agenda'] = medicos.get(l['cod_medico_zeus'], {}).get('nombre', 'Sin médico')
                else:
                    alertas.append(f"Lumier: leído por {e.profesional}, que no se encontró en Zeus; pendiente validar")
                hallazgos.append(dict(base_hallazgo, clave=_clave_md(sid), tipo='MEDICO_DIFERENTE',
                                      medico_lumier=', '.join(sorted({x.profesional for x in emparejados})),
                                      cod_medico_lumier=e.cod_medico))
        elif lumier_cargado and h.es_imagen(l['cod_servicio']) and not l.get('leido_tarde'):
            hallazgos.append(dict(base_hallazgo, clave=f"SZ:{sid}", tipo='SOLO_ZEUS', medico_lumier=''))
            if f"SZ:{sid}" not in resoluciones:
                alertas.append('No está en Lumier')

        # El médico al que se le paga debe ser el que firma el RESULTADO de la admisión (regla 2026-11-30)
        mr = res_medico.get(l['estudio'])
        # Procedimiento que no es de imágenes (infiltración, bloqueo...) con el resultado firmado solo por radiólogos:
        # es el informe de la guía ecográfica, no quien hizo el procedimiento. No se le pasa al radiólogo
        # (caso 43013, infiltración de la Dra. Maira movida al Dr. García Rossi, 2026-12-29)
        if mr and mr['cods'] and not h.es_imagen(l['cod_servicio']):
            no_radiologos = {c for c in mr['cods']
                             if not re.search(h.ESPECIALIDADES_IMAGEN, h.plano(medicos.get(c, {}).get('especialidad', '')))}
            if not no_radiologos:
                firma = ', '.join(sorted(medicos.get(c, {}).get('nombre', str(c)) for c in mr['cods']))
                l['_resultado_reasignado'] = {'estado': 'OK', 'firma': f"{firma} (informe de imagen de apoyo)"}
                mr = None
            elif no_radiologos != mr['cods']:
                mr = dict(mr, cods=no_radiologos)
        if (mr and l['tipo'] == 'SERVICIO' and l['cod_medico'] != SIN_MEDICO
                and h.valida_medico_resultado(l['cod_servicio'], l['descripcion'],
                                              medicos.get(l['cod_medico'], {}).get('especialidad', ''))):
            base_res = dict(base_hallazgo, medico_pagado=medicos.get(l['cod_medico'], {}).get('nombre', ''),
                            cod_medico_pagado=l['cod_medico'], leido=' | '.join(mr['nombres']))
            if mr['cods'] and l['cod_medico'] not in mr['cods']:
                clave = f"MR:{sid}"
                unico = next(iter(mr['cods'])) if len(mr['cods']) == 1 else None
                nombres_res = ', '.join(sorted(medicos.get(c, {}).get('nombre', str(c)) for c in mr['cods']))
                hallazgos_resultado.append(dict(base_res, clave=clave, tipo='MEDICO_RESULTADO',
                                                medico_resultado=nombres_res, cod_medico_resultado=unico))
                res = resoluciones.get(clave)
                # Quien firma el resultado es quien hizo el estudio: la línea pasa sola a su auditoría (regla
                # 2026-12-01, igual que Lumier); solo con "Dejar a Zeus" o "Descartar" se queda donde estaba
                if unico and (not res or res.decision == 'RESULTADO'):
                    l.setdefault('medico_agenda', medicos.get(l['cod_medico'], {}).get('nombre', 'Sin médico'))
                    l['reasignado_por'] = 'RESULTADO'
                    l['medico_resultado'] = nombres_res
                    l['cod_medico'] = unico
                    # En la auditoría del que firma, la línea es suya: el resultado lo firma él (OK)
                    l['_resultado_reasignado'] = {'estado': 'OK', 'firma': nombres_res, 'clave': clave,
                                                  'reasignado_desde': l['medico_agenda'],
                                                  'decision': 'RESULTADO', 'automatico': not res,
                                                  'cod_medico_resultado': unico}
            elif not mr['cods'] and mr['sin_leer'] < mr['archivos']:
                clave = f"RS:{sid}"
                hallazgos_resultado.append(dict(base_res, clave=clave, tipo='RESULTADO_SIN_MEDICO',
                                                medico_resultado='', cod_medico_resultado=None))

        l['resultado'] = l.pop('_resultado_reasignado', None) or _estado_resultado(l, mr, medicos, resoluciones)
        n_res = cres.faltante(l['cod_servicio'], l['cantidad'], cant_res.get(l['estudio']))             if l['tipo'] == 'SERVICIO' else None
        if n_res is not None:
            alertas.append(f"El resultado trae {n_res} {cres.unidad(l['cod_servicio'])}; facturado {int(l['cantidad'])}")
            l['resultado'] = dict(l['resultado'], cantidad_resultado=n_res)
        elif l['tipo'] == 'SERVICIO' and mr and cres.es_electro(l['cod_servicio']) and l['estudio'] not in cant_res:
            l['resultado'] = dict(l['resultado'], cantidad_sin_leer=True)   # falta contar nervios / extremidades

        l['por_horas'] = False
        if l['tipo'] == 'AGENDA':
            tarifa = None
            calculado = h._redondear(Decimal(str(l['cantidad'])) * l['_valor_hora'])
            l['tarifa'] = f"${int(l['_valor_hora']):,} por hora".replace(',', '.')
        elif l['cod_medico'] == SIN_MEDICO:
            alertas.append('Sin médico en Zeus')
            tarifa, calculado, l['tarifa'] = None, Decimal(0), ''
        elif h.en_bolsa_bloqueos(l['cod_medico'], l['cod_servicio'], l['contrato']) and h.honorario_bolsa_bloqueo(
                l['cod_medico'], 1, puntos_bloqueo.get(l['cod_medico'])):
            # Bloqueo MRC pagado de la bolsa mensual del médico (Dr. Velasco), por los puntos del bloqueo
            l['cantidad_pago'] = h.puntos_de_bloqueo(l['cod_servicio'], l['descripcion'], l['cantidad'])
            calculado, l['tarifa'] = h.honorario_bolsa_bloqueo(l['cod_medico'], l['cantidad_pago'],
                                                               puntos_bloqueo[l['cod_medico']])
            tarifa = True   # tiene tarifa (no es "sin tarifa")
        else:
            tarifa, alertas_t = h.elegir_tarifa(tarifas.get(l['cod_medico'], []), l['cod_servicio'], l['contrato'],
                                                l['cantidad'])
            alertas += alertas_t
            if tarifa is not None and h.es_tarifa_hora(tarifa):
                # Consulta de un médico pagado por horas: se paga en la línea de agenda del día
                calculado, l['tarifa'], l['por_horas'] = Decimal(0), 'Incluida en las horas de agenda', True
            elif tarifa is not None:
                n_proc = len(por_estudio.get(l['estudio'], ()))
                if not n_proc:
                    # Sedación sola en su admisión: cuentan los procedimientos del paciente ese día
                    n_proc = len(por_paciente_dia.get((l['documento'], str(l['fecha'])[:10]), ()))
                # Neuroconducción por extremidad (Dr. Chona): SIESA trae nervios, se paga por extremidad
                l['cantidad_pago'] = h.cantidad_a_pagar(l['cod_medico'], l['cod_servicio'], l['cantidad'],
                                                        l['descripcion'])
                calculado, alertas_c = h.calcular_honorario(tarifa, l['cantidad_pago'], l['valor_facturado'],
                                                            n_proc, l['descripcion'])
                alertas += alertas_c
                l['tarifa'] = _texto_tarifa(tarifa)
                if l['cantidad_pago'] != float(l['cantidad'] or 1) and not h.es_bloqueo(l['cod_servicio']):
                    l['tarifa'] = (l['tarifa'].replace(' por unidad', '') + f" por extremidad ({int(l['cantidad'])} "
                                   f"nervios = {int(l['cantidad_pago'])} extremidad"
                                   f"{'es' if l['cantidad_pago'] != 1 else ''})")
            else:
                calculado, l['tarifa'] = Decimal(0), ''
        if h.es_bloqueo(l['cod_servicio']) and l.get('cantidad_pago', l['cantidad']) != float(l['cantidad'] or 1):
            alertas.append(f"Admisionado con cantidad {float(l['cantidad'] or 1):g}; el bloqueo es de "
                           f"{float(l['cantidad_pago']):g} puntos: se pagan los puntos")
        # Honorario que se paga por cantidad (unidad, punto, hora, nervio...): la cantidad cobrada en SIESA debe
        # estar soportada por la ORDEN y la AUTORIZACION de GE. Si se paga por estudio, la cantidad no cambia el pago
        l['soportes'] = None
        l['paga_por_cantidad'] = l['tipo'] == 'SERVICIO' and not l['por_horas'] and (
            tarifa is True or (tarifa is not None and h.paga_por_cantidad(tarifa, l['descripcion'])))
        if l['paga_por_cantidad']:
            exigidos = exigidos_adm.get(l['estudio'], set())
            docs = docs_adm.get(l['estudio'], {})
            l['soportes'] = {}
            for tipo in cdoc.TIPOS:
                # Contratos en que basta orden O autorización: la otra no se exige si una está cargada
                exigido = tipo in exigidos or (f'{tipo}?' in exigidos and not any(docs.get(t) for t in cdoc.TIPOS))
                est = cdoc.estado_linea(tipo, docs.get(tipo), l['cod_servicio'], l['cantidad'], exigido)
                l['soportes'][tipo.lower()] = est
                texto = cdoc.alerta(tipo, est, l['cantidad'])
                if texto:
                    alertas.append(texto)
        # Imagen sin leer en Lumier: no se paga este mes, salvo que el auditor ya lo haya validado (hallazgo SZ)
        if l.get('sin_leer') and f"SZ:{sid}" not in resoluciones:
            l['oculta'] = True   # no se muestra en el mes (sigue en Hallazgos Lumier como "No está en Lumier")
            calculado = Decimal(0)
            l['tarifa'] = 'Sin leer en Lumier: se paga en el mes cuyo informe de Lumier lo traiga'
        if sid in ya_pagado:
            calculado = Decimal(0)
            l['tarifa'] = f"Ya pagado en la auditoría cerrada de {ya_pagado[sid]}"
        if l.get('duplicado_de'):
            calculado = Decimal(0)
            l['tarifa'] = f"Duplicado de la admisión {l['duplicado_de']}: no se paga"
        if l.get('leido_tarde'):
            alertas.append(f"Estudio del {l['fecha']:%d/%m/%Y} leído en el informe de Lumier de este mes: se paga aquí")
        if not l['factura'] and l['tipo'] != 'AGENDA':
            alertas.append('Sin factura en Zeus')
        if l.get('fecha_atencion'):
            alertas.append(f"Atendido el {l['fecha_atencion']:%d/%m/%Y}, admisionado en SIESA el {l['fecha']:%d/%m/%Y} "
                           f"y resultado cargado el {l['resultado_cargado']:%d/%m/%Y}: se paga en este mes")
        if l.get('fecha_siesa'):
            alertas.append(f"Atendido el {l['fecha']:%d/%m/%Y}; en SIESA la fecha de servicio es "
                           f"{l['fecha_siesa']:%d/%m/%Y}")
        if l.get('pagado_en'):
            calculado = Decimal(0)
            l['tarifa'] = f"Se paga en la auditoría de {l['pagado_en']}"
        if l.get('pendiente_anterior'):
            alertas.append(f"Atendido el {l['fecha']:%d/%m/%Y} y no se ha pagado en ninguna auditoría: se paga aquí")
        d = None if l.get('sin_decision') else decisiones.get(sid)
        l['grupo'] = h.grupo_contrato(l['contrato']) if l['tipo'] != 'AGENDA' else 'AGENDA'
        l['categoria'] = h.categoria(l['cod_servicio'], l['descripcion'])
        l['honorario_calculado'] = calculado
        l['estado'] = d.estado if d else 'PENDIENTE'
        l['valor_ajustado'] = d.valor_ajustado if d else None
        l['valor_glosa'] = d.valor_glosa if d else None
        l['observacion'] = d.observacion if d else ''
        l['auditado_por'] = d.usuario if d else ''
        l['honorario'] = h.honorario_final(calculado, l['estado'], l['valor_ajustado'], l['valor_glosa'])
        base = l['valor_ajustado'] if l['valor_ajustado'] is not None else calculado
        l['valor_glosado'] = (base - l['honorario']) if l['estado'] == 'GLOSA' else Decimal(0)
        if l.get('sin_hc'):
            alertas.append('Consulta sin cita ni historia clínica en Zeus (admisión creada por facturación): '
                           'verificar el soporte de la atención')
        if l.get('repetida_siesa'):
            alertas.append(f"La consulta está cargada {l['repetida_siesa']} veces en esta admisión de SIESA "
                           f"(admisiones y la historia clínica): se paga una; corregir en SIESA")
        l['alertas'] = alertas
        l['sin_tarifa'] = tarifa is None and l['tipo'] != 'AGENDA' and not l['por_horas']

    for e in sin_pareja:
        hallazgos.append({
            'clave': f"SL:{e.pk}", 'tipo': 'SOLO_LUMIER', 'sis_deta_id': None, 'estudio': None,
            'fecha': e.fecha, 'paciente': e.paciente, 'documento': e.documento, 'cups': e.cups,
            'examen': e.examen, 'medico_zeus': '', 'medico_lumier': e.profesional,
            'cod_medico_lumier': e.cod_medico,
        })
    for x in hallazgos:
        x.setdefault('cod_medico_zeus', None)
        x.setdefault('cod_medico_lumier', None)
        # Nombre del médico de Lumier como está en Zeus (Lumier lo escribe distinto: 'William  García  Rossi')
        x['medico_lumier_zeus'] = medicos.get(x['cod_medico_lumier'], {}).get('nombre', '') if x['cod_medico_lumier'] else ''
        r = resoluciones.get(x['clave'])
        x['decision'] = r.decision if r else ''
        x['nota'] = r.nota if r else ''
        x['validado_por'] = r.usuario if r else ''
        x['automatico'] = False
        if not r and x['tipo'] == 'MEDICO_DIFERENTE' and x['cod_medico_lumier']:
            # Se paga a Lumier sin intervención (el radiólogo de Lumier es quien leyó el examen)
            x.update(decision='LUMIER', automatico=True, validado_por='Automático',
                     nota='Se paga al radiólogo que leyó en Lumier')
    for x in hallazgos_resultado:
        r = resoluciones.get(x['clave'])
        x.update(decision=r.decision if r else '', nota=r.nota if r else '', validado_por=r.usuario if r else '',
                 automatico=False)
        if not r and x['tipo'] == 'MEDICO_RESULTADO' and x['cod_medico_resultado']:
            # Se pasó solo a la auditoría del médico que firma el resultado
            x.update(decision='RESULTADO', automatico=True, validado_por='Automático',
                     nota=f"Agendado a {x['medico_pagado']}; el resultado lo firma {x['medico_resultado']}")
    estudios_servicio = {l['estudio'] for l in lineas if l['tipo'] == 'SERVICIO'}
    # Imágenes sin leer en el Lumier del mes: aparecen en el mes cuyo informe las traiga (regla 2026-12-16)
    lineas = [l for l in lineas if not l.get('oculta')]
    return {'lineas': lineas, 'medicos': medicos, 'hallazgos': hallazgos, 'lumier_cargado': lumier_cargado,
            'lumier_estudios': len(estudios), 'valor_hora': valor_hora, 'hallazgos_resultado': hallazgos_resultado,
            'resultados': {'admisiones': len(estudios_servicio),
                           'con_resultado': sum(1 for e in estudios_servicio if e in res_medico),
                           'sin_leer': sum(1 for e in estudios_servicio
                                           if e in res_medico and res_medico[e]['sin_leer'])}}


def _reclamo_sueno(d, periodo: str, cierres: set) -> str | None:
    """Mes de la auditoría que ya tomó (pagó o está pagando) la línea de sueño, si es otro distinto a este."""
    if not d or d.periodo == periodo:
        return None
    if (d.periodo, d.cod_medico) in cierres:
        # Cerrada: solo cuenta como pagada si se le pagó algo (glosada en $0 queda libre para otro mes)
        return d.periodo if (d.honorario_final or 0) > 0 else None
    return d.periodo if d.estado != 'PENDIENTE' else None


def _sueno_pendientes_anteriores(periodo: str, lineas: list[dict]) -> list[dict]:
    """
    Marca las líneas de sueño del mes que ya tomó otra auditoría (pagado_en) y devuelve las de los 2 meses
    anteriores que nadie ha pagado (pendiente_anterior), para pagarlas en este mes.
    """
    anteriores = [l for l in _meses_anteriores(periodo, h.es_sueno)
                  if l['fecha'] and l['fecha'].strftime('%Y-%m') >= INICIO_CONTROL_SUENO]
    del_mes = [l for l in lineas if h.es_sueno(l['cod_servicio'])]
    sids = [l['sis_deta_id'] for l in del_mes + anteriores]
    if not sids:
        return []
    decis = {d.sis_deta_id: d for d in AuditoriaLinea.objects.filter(sis_deta_id__in=sids)}
    cierres = set(AuditoriaCierre.objects.values_list('periodo', 'cod_medico'))
    for l in del_mes:
        otro = _reclamo_sueno(decis.get(l['sis_deta_id']), periodo, cierres)
        if otro:
            l['pagado_en'] = otro
    salida = []
    for l in anteriores:
        d = decis.get(l['sis_deta_id'])
        if _reclamo_sueno(d, periodo, cierres):
            continue
        l['pendiente_anterior'] = True
        # La decisión que tenga es de su mes (glosada en $0 en una auditoría cerrada): aquí se audita de nuevo
        l['sin_decision'] = bool(d and d.periodo != periodo)
        salida.append(l)
    return salida


def _meses_anteriores(periodo: str, filtro, meses: int = 2) -> list[dict]:
    """Líneas de Zeus de los meses anteriores que cumplen el filtro (por CUPS): candidatas a leerse tarde."""
    salida, p = [], periodo
    for _ in range(meses):
        p = h.periodo_anterior(h.rango_periodo(p)[0])
        salida += [l for l in _lineas_zeus(p)
                   if filtro(l['cod_servicio']) and not h.excluido_medico(l['cod_servicio'], l['cod_medico_zeus'])]
    return salida


def _texto_tarifa(t) -> str:
    if t.tipo == 'PORCENTAJE':
        return f"{t.porcentaje.normalize():f}% del valor facturado"
    if t.tipo == 'ESCALONADO':
        return 'Escalonado ' + ' / '.join(f"{int(x):,}".replace(',', '.') for x in t.escalas.split(',') if x)
    valor = f"${int(t.valor or 0):,}".replace(',', '.')
    if t.tipo == 'POR_PUNTO':
        return f"{valor} por punto" + (f" (máx. {t.max_puntos})" if t.max_puntos else '')
    return valor + (' por unidad' if t.por_unidad else '')


def _linea_json(l: dict) -> dict:
    return {
        'sis_deta_id': l['sis_deta_id'], 'estudio': l['estudio'],
        'fecha': l['fecha'].isoformat() if l['fecha'] else None,
        'paciente': l['paciente'], 'tipo_id': l['tipo_id'], 'documento': l['documento'],
        'cups': l['cod_servicio'], 'descripcion': l['descripcion'], 'cantidad': l['cantidad'],
        'contrato': l['contrato'], 'grupo': l['grupo'], 'factura': l['factura'],
        'valor_facturado': _num(l['valor_facturado']), 'tarifa': l['tarifa'],
        'honorario_calculado': _num(l['honorario_calculado']), 'valor_ajustado': _num(l['valor_ajustado']),
        'honorario': _num(l['honorario']), 'estado': l['estado'], 'observacion': l['observacion'],
        'auditado_por': l['auditado_por'], 'alertas': l['alertas'], 'sin_tarifa': l['sin_tarifa'],
        'cod_medico': l['cod_medico'], 'cod_medico_zeus': l['cod_medico_zeus'],
        'lumier': l['lumier'], 'tipo': l['tipo'], 'por_horas': l['por_horas'], 'bloques': l.get('bloques'),
        'valor_glosa': _num(l['valor_glosa']), 'valor_glosado': _num(l['valor_glosado']),
        'medico_agenda': l.get('medico_agenda', ''), 'categoria': l.get('categoria', 'PROCEDIMIENTOS'),
        'reasignado_por': l.get('reasignado_por', ''), 'medico_resultado': l.get('medico_resultado', ''),
        'resultado': l.get('resultado') or {'estado': 'NO_APLICA'},
        'cantidad_pago': l.get('cantidad_pago', l['cantidad']),
        'soportes': l.get('soportes'), 'paga_por_cantidad': l.get('paga_por_cantidad', False),
    }


def _documentos_exigidos(estudios) -> dict:
    """
    {estudio: {'ORDEN', 'AUTORIZACION', 'ORDEN?'...}} según el contrato (documentos_requeridos): 'X?' = basta con
    la orden o la autorización. Particulares, anuladas, solo sedación y exoneradas por directriz: vacío.
    """
    from gedocumental.services import documentos_requeridos as dr
    try:
        datos = dr.datos_admisiones(estudios)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('No se pudieron consultar los documentos exigidos')
        return {}
    salida = {}
    for est, d in datos.items():
        tipos = set()
        if not (d['sin_documentos'] or d['anulada']):
            for grupo in dr.requisitos(d['contrato'], d['es_consulta'], d['primera_vez'], d['sedacion']):
                if len(grupo) == 1:
                    tipos.add(grupo[0])
                else:
                    tipos |= {f'{t}?' for t in grupo}
        salida[est] = tipos
    return salida


def _cerrada(periodo, cod_medico) -> AuditoriaCierre | None:
    return AuditoriaCierre.objects.filter(periodo=periodo, cod_medico=cod_medico).first()


# ── resumen y detalle ────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def resumen(request):
    periodo = _periodo(request)
    datos = construir(periodo)
    cierres = {c.cod_medico: c for c in AuditoriaCierre.objects.filter(periodo=periodo)}
    medico_de_linea = {l['sis_deta_id']: l['cod_medico_zeus'] for l in datos['lineas']}
    hall_pend = defaultdict(int)
    for x in datos['hallazgos']:
        if not x['decision']:
            # El hallazgo se avisa a los dos médicos implicados (el de Zeus y el de Lumier)
            for cod in {x.get('cod_medico_lumier'), medico_de_linea.get(x['sis_deta_id'], x.get('cod_medico_zeus'))}:
                if cod is not None:
                    hall_pend[cod] += 1
    filas = defaultdict(lambda: {'lineas': 0, 'honorario': Decimal(0), 'pendientes': 0, 'ok': 0, 'glosas': 0,
                                 'con_alertas': 0, 'sin_tarifa': 0, 'facturado': Decimal(0),
                                 'glosado': Decimal(0)})
    for l in datos['lineas']:
        f = filas[l['cod_medico']]
        f['lineas'] += 1
        f['honorario'] += l['honorario']
        f['facturado'] += l['valor_facturado']
        f['pendientes'] += l['estado'] == 'PENDIENTE'
        f['ok'] += l['estado'] == 'OK'
        f['glosas'] += l['estado'] == 'GLOSA'
        f['glosado'] += l['valor_glosado']
        f['con_alertas'] += bool(l['alertas'])
        f['sin_tarifa'] += l['sin_tarifa']
    salida = []
    for cod, f in filas.items():
        m = datos['medicos'].get(cod, {})
        c = cierres.get(cod)
        salida.append({
            'cod_medico': cod, 'medico': m.get('nombre') or 'SIN MÉDICO ASIGNADO',
            'especialidad': m.get('especialidad', ''), 'lineas': f['lineas'],
            'honorario': _num(f['honorario']), 'facturado': _num(f['facturado']),
            'pendientes': f['pendientes'], 'ok': f['ok'], 'glosas': f['glosas'], 'glosado': _num(f['glosado']),
            'con_alertas': f['con_alertas'], 'sin_tarifa': f['sin_tarifa'],
            'hallazgos_lumier': hall_pend.get(cod, 0),
            'cerrada': bool(c), 'cerrada_por': c.usuario if c else '',
            'fecha_cierre': c.fecha.isoformat() if c else None,
        })
    salida.sort(key=lambda x: (x['cod_medico'] == SIN_MEDICO, -x['honorario']))
    pendientes_lumier = sum(1 for x in datos['hallazgos'] if not x['decision'])
    return JsonResponse({
        'periodo': periodo, 'medicos': salida,
        'total_honorarios': sum(x['honorario'] for x in salida),
        'lumier': {'cargado': datos['lumier_cargado'], 'estudios': datos['lumier_estudios'],
                   'hallazgos': len(datos['hallazgos']), 'pendientes': pendientes_lumier},
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def detalle_medico(request, cod_medico: int):
    periodo = _periodo(request)
    datos = construir(periodo)
    lineas = [l for l in datos['lineas'] if l['cod_medico'] == cod_medico]
    lineas.sort(key=lambda l: (l['fecha'] or h.date.min, l['paciente'], l['cod_servicio']))
    m = datos['medicos'].get(cod_medico, {})
    c = _cerrada(periodo, cod_medico)
    return JsonResponse({
        'periodo': periodo, 'cod_medico': cod_medico,
        'medico': m.get('nombre') or 'SIN MÉDICO ASIGNADO', 'especialidad': m.get('especialidad', ''),
        'cerrada': bool(c), 'cerrada_por': c.usuario if c else '',
        'lineas': [_linea_json(l) for l in lineas],
        'por_horas': cod_medico in datos['valor_hora'],
        'leyendo_resultados': _leyendo() == periodo,
        'valor_hora': _num(datos['valor_hora'].get(cod_medico)),
        'tiene_formato_fisiatria': any(h.cups_base(l['cod_servicio']) in sum((list(c) for _, c in COLUMNAS_FISIATRIA), [])
                                       for l in lineas),
        # Médico que se maneja en Lumier (imágenes): solo a ellos se les muestran los botones de Lumier
        'tiene_lumier': any(h.es_imagen(l['cod_servicio']) or l.get('lumier') for l in lineas)
                        or any(cod_medico in (x.get('cod_medico_zeus'), x.get('cod_medico_lumier'))
                               for x in datos['hallazgos']),
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def guardar_linea(request):
    """{periodo, cod_medico, ids:[sis_deta_id...] | sis_deta_id, estado?, observacion?, valor_ajustado?}"""
    periodo = _periodo(request)
    cod_medico = request.data.get('cod_medico')
    if cod_medico is not None and _cerrada(periodo, int(cod_medico)):
        return JsonResponse({'error': 'La auditoría de este médico está cerrada. Reábrala para editar.'}, status=400)
    ids = request.data.get('ids') or ([request.data['sis_deta_id']] if request.data.get('sis_deta_id') else [])
    estado = request.data.get('estado')
    if estado and estado not in ('PENDIENTE', 'OK', 'GLOSA'):
        return JsonResponse({'error': 'Estado no válido'}, status=400)
    if estado == 'GLOSA' and len(ids) == 1 and not (request.data.get('observacion') or '').strip():
        existente = AuditoriaLinea.objects.filter(sis_deta_id=ids[0]).first()
        if not (existente and existente.observacion.strip()):
            return JsonResponse({'error': 'La glosa necesita una observación'}, status=400)
    # Foto de cada línea (lo que vio el auditor): {sis_deta_id: {honorario_calculado, cups, descripcion, contrato}}
    fotos = request.data.get('lineas') or {}
    usuario = _usuario(request)
    # Línea que ya quedó pagada en la auditoría cerrada de otro mes (sueño, leídos tarde): no se toca desde aquí
    cierres = set(AuditoriaCierre.objects.values_list('periodo', 'cod_medico'))
    bloqueadas = {d.sis_deta_id for d in AuditoriaLinea.objects.filter(sis_deta_id__in=[int(x) for x in ids],
                                                                       honorario_final__gt=0).exclude(periodo=periodo)
                  if (d.periodo, d.cod_medico) in cierres}
    ids = [x for x in ids if int(x) not in bloqueadas]
    with transaction.atomic():
        for sid in ids:
            d, _ = AuditoriaLinea.objects.get_or_create(sis_deta_id=int(sid), defaults={'periodo': periodo})
            d.periodo = periodo
            if cod_medico is not None:
                d.cod_medico = int(cod_medico)
            if estado:
                d.estado = estado
            if 'observacion' in request.data:
                d.observacion = (request.data.get('observacion') or '').strip()
            if 'valor_ajustado' in request.data:
                d.valor_ajustado = _dec(request.data.get('valor_ajustado'))
            if d.estado != 'GLOSA':
                d.valor_glosa = None
            elif 'valor_glosa' in request.data:
                d.valor_glosa = _dec(request.data.get('valor_glosa'))   # vacío = se glosa todo
            foto = fotos.get(str(sid)) or {}
            if foto:
                d.honorario_calculado = _dec(foto.get('honorario_calculado'))
                d.cups = str(foto.get('cups') or '')[:20]
                d.descripcion = str(foto.get('descripcion') or '')[:255]
                d.contrato = str(foto.get('contrato') or '')[:150]
            if d.honorario_calculado is not None:
                d.honorario_final = h.honorario_final(d.honorario_calculado, d.estado, d.valor_ajustado,
                                                      d.valor_glosa)
            d.usuario = usuario
            d.save()
    return JsonResponse({'ok': True, 'actualizadas': len(ids)})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cerrar(request):
    periodo = _periodo(request)
    cod_medico = int(request.data.get('cod_medico'))
    if request.data.get('reabrir'):
        AuditoriaCierre.objects.filter(periodo=periodo, cod_medico=cod_medico).delete()
        return JsonResponse({'ok': True, 'cerrada': False})
    datos = construir(periodo)
    lineas = [l for l in datos['lineas'] if l['cod_medico'] == cod_medico]
    pendientes = sum(1 for l in lineas if l['estado'] == 'PENDIENTE')
    if pendientes:
        return JsonResponse({'error': f'Quedan {pendientes} líneas pendientes por auditar'}, status=400)
    total = sum((l['honorario'] for l in lineas), Decimal(0))
    # Foto definitiva de las líneas (indicadores)
    with transaction.atomic():
        for l in lineas:
            if l.get('pagado_en'):
                continue   # la tomó otra auditoría: su registro es de ese mes
            AuditoriaLinea.objects.filter(sis_deta_id=l['sis_deta_id']).update(
                periodo=periodo, cod_medico=cod_medico, honorario_calculado=l['honorario_calculado'], honorario_final=l['honorario'],
                cups=l['cod_servicio'][:20], descripcion=l['descripcion'][:255], contrato=l['contrato'][:150])
    AuditoriaCierre.objects.update_or_create(periodo=periodo, cod_medico=cod_medico,
                                             defaults={'total': total, 'usuario': _usuario(request)})
    return JsonResponse({'ok': True, 'cerrada': True, 'total': _num(total)})


# ── exportar al formato COM-F-002-V1 ─────────────────────────────────────────

def _copiar_estilo(origen, destino):
    destino.font, destino.border, destino.fill = copy(origen.font), copy(origen.border), copy(origen.fill)
    destino.number_format, destino.alignment = origen.number_format, copy(origen.alignment)


def _insertar_columna_cups(ws):
    """Formato general: columna CUPS (E) antes de EXAMEN, para validar el código aparte del nombre del servicio."""
    anchos = {c: ws.column_dimensions[c].width for c in 'EFGH'}
    ws.unmerge_cells('C1:E3')
    ws.insert_cols(5)
    ws.merge_cells('C1:F3')
    for c, sig in zip('EFGH', 'FGHI'):
        ws.column_dimensions[sig].width = anchos[c]
    ws.column_dimensions['E'].width = 12
    for r in range(1, ws.max_row + 1):
        _copiar_estilo(ws.cell(row=r, column=4 if r <= 3 else 6), ws.cell(row=r, column=5))
    ws['E6'] = 'CUPS'
    ws['H9'] = None   # la fórmula =SUM(G7:G8) de la plantilla quedaría sumando la CANT; el total se escribe aparte
    ws.print_area = 'A1:H14'


def _hora_24(hora, meridiano) -> str:
    """'06:30' + 'pm' -> '18:30' (Zeus guarda la hora de la cita en formato de 12 horas)."""
    m = re.match(r'\s*(\d{1,2}):(\d{2})', str(hora or ''))
    if not m:
        return ''
    hh, mm = int(m.group(1)), m.group(2)
    mer = str(meridiano or '').strip().lower()
    if mer.startswith('p') and hh < 12:
        hh += 12
    elif mer.startswith('a') and hh == 12:
        hh = 0
    return f"{hh:02d}:{mm}"


def _citas_medico(periodo: str, cod_medico: int, estudios=()) -> list[dict]:
    """
    Citas del médico en el mes con su hora, estado y la hora en que se abrió la historia clínica. Con estudios,
    además las citas de esas admisiones aunque estén a nombre de otro profesional (EEG agendado al técnico).
    """
    inicio, fin = h.rango_periodo(periodo)
    estudios = sorted({int(e) for e in estudios if e})
    extra = (f" OR c.estudio IN ({','.join(str(e) for e in estudios)})") if estudios else ''
    with connections['zeussalud'].cursor() as cur:
        cur.execute(
            """
            SELECT CAST(c.fecha AS DATE), c.hora, c.meridiano, LTRIM(RTRIM(ISNULL(c.estado, ''))),
                   ISNULL(c.estudio, 0), LTRIM(RTRIM(ISNULL(sa.nombre, ''))),
                   LTRIM(RTRIM(COALESCE(sp.primer_nom,'') + ' ' + COALESCE(sp.segundo_nom,'') + ' '
                         + COALESCE(sp.primer_ape,'') + ' ' + COALESCE(sp.segundo_ape,''))),
                   LTRIM(RTRIM(ISNULL(sp.num_id, ''))),
                   (SELECT TOP 1 hc.hora_ing FROM hcingres hc WHERE hc.con_estudio = c.estudio AND c.estudio <> 0),
                   c.cod_medi
            FROM citas c
            LEFT JOIN sis_asunto sa ON sa.id = c.asunto
            LEFT JOIN sis_paci sp   ON sp.autoid = c.autoid
            WHERE (c.cod_medi = %s AND c.fecha >= %s AND c.fecha < %s)""" + extra,
            [cod_medico, inicio.isoformat(), fin.isoformat()],
        )
        filas = cur.fetchall()
    hoy = h.date.today()
    salida = []
    for fecha, hora, mer, estado, estudio, asunto, paciente, doc, hora_hc, cod in filas:
        otro = int(cod or 0) != int(cod_medico)
        if estado in ('C', 'CA', 'NC') or estado.startswith('CANCE'):
            atendida = 'Cancelada'
        elif estado in ('I', 'IN', 'INC') or (estado == 'P' and fecha and fecha < hoy):
            atendida = 'No asistió'
        elif estado == 'P':
            atendida = 'Programada'
        else:
            atendida = 'Sí' + (f" · HC {str(hora_hc).strip()[:5]}" if hora_hc and str(hora_hc).strip() else '')
        salida.append({'fecha': fecha, 'hora': _hora_24(hora, mer), 'estudio': int(estudio or 0), 'otro': otro,
                       'atendida': atendida, 'asunto': _reparar_texto(asunto or ''),
                       'paciente': _reparar_texto(' '.join((paciente or '').split())),
                       'documento': re.sub(r'\D', '', doc or '')})
    return salida


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def exportar(request):
    import openpyxl
    periodo = _periodo(request)
    cod_medico = int(request.GET.get('cod_medico'))
    formato = request.GET.get('formato', 'general')
    datos = construir(periodo)
    # Sin las glosas totales. Las consultas de los médicos por horas sí van (pacientes atendidos), con su valor
    # "Incluida en agenda": se pagan en la fila de horas de agenda de ese día
    lineas = [l for l in datos['lineas'] if l['cod_medico'] == cod_medico
              and (l['estado'] != 'GLOSA' or l['honorario'] > 0)]
    # Médicos por horas: hora de la cita y si se atendió; también las citas del mes que no se atendieron
    por_horas = cod_medico in datos['valor_hora']
    if por_horas:
        citas = _citas_medico(periodo, cod_medico, {l['estudio'] for l in lineas if l['tipo'] != 'AGENDA'})
        cita_de = {}
        for c in sorted(citas, key=lambda c: c['atendida'][:2] != 'Sí'):   # la atendida primero
            if c['estudio']:
                cita_de.setdefault(c['estudio'], c)
        for l in lineas:
            c = cita_de.get(l['estudio']) if l['tipo'] != 'AGENDA' else None
            l['_hora_cita'], l['_atendida'] = (c['hora'], c['atendida']) if c else ('', '')
        for c in citas:
            if not c['estudio'] and not c['otro'] and c['atendida'] != 'Programada':
                lineas.append({'tipo': 'CITA', 'por_horas': False, 'fecha': c['fecha'], 'paciente': c['paciente'],
                               'documento': c['documento'], 'cod_servicio': 'CITA', 'descripcion': c['asunto'],
                               'cantidad': None, 'honorario': Decimal(0), '_hora_cita': c['hora'],
                               '_atendida': c['atendida']})
    lineas.sort(key=lambda l: (l['fecha'] or h.date.min, l['tipo'] != 'AGENDA', l.get('_hora_cita') or '99',
                               l['paciente']))
    m = datos['medicos'].get(cod_medico, {})
    anio, mes = periodo.split('-')
    nombre_mes = MESES[int(mes) - 1]

    if formato == 'fisiatria':
        wb = openpyxl.load_workbook(os.path.join(PLANTILLAS, 'honorarios_fisiatria.xlsx'))
        ws = wb.active
        ws['A4'] = f"PROFESIONAL: {m.get('nombre', '')}"
        ws['A5'] = f"MES DE SERVICIOS: {nombre_mes}"
        ws['D5'] = f"AÑO: {anio}"
        # Una fila por paciente: en EMG / VCN / REF H / ONDA F va la CANTIDAD y en TOTAL el honorario
        # (regla 2026-11-21). Los paquetes particulares (000004/5/6) suman sus electromiografías y
        # neuroconducciones.
        cantidades = defaultdict(lambda: defaultdict(Decimal))
        totales = defaultdict(lambda: defaultdict(Decimal))
        info = {}
        for l in lineas:
            sanitas = l['grupo'] == 'SANITAS'
            partes = _columnas_fisiatria(l)
            if not partes:
                continue
            clave = l['documento'] or l['paciente']
            if clave not in info or (l['fecha'] or h.date.max) < (info[clave]['fecha'] or h.date.max):
                info[clave] = l
            for col, cant in partes:
                cantidades[clave][(sanitas, col)] += cant
            totales[clave][sanitas] += l['honorario']
        estilo = [ws.cell(row=7, column=c) for c in range(1, 15)]
        orden = sorted(info, key=lambda k: (info[k]['fecha'] or h.date.min, info[k]['paciente']))
        for n, clave in enumerate(orden, start=1):
            r = 6 + n
            l = info[clave]
            fila = [n, l['fecha'], l['paciente'], l['documento']]
            for sanitas in (False, True):
                parte = [float(cantidades[clave].get((sanitas, i), 0)) or None for i in range(4)]
                fila += parte + [float(totales[clave].get(sanitas, 0)) or None]
            for c, v in enumerate(fila, start=1):
                celda = ws.cell(row=r, column=c, value=v)
                _copiar_estilo(estilo[c - 1], celda)
                if c == 2:
                    celda.number_format = 'DD/MM/YYYY'
                elif c in (9, 14):
                    celda.number_format = '"$"#,##0'
                elif c >= 5:
                    celda.number_format = '0'
        total_r = 7 + len(orden)
        ws.cell(row=total_r, column=3, value='TOTAL').font = copy(ws['A6'].font)
        for c in range(5, 15):
            # Valor ya sumado (no fórmula): Excel en vista protegida muestra vacía una fórmula sin calcular
            suma = sum(float(ws.cell(row=r, column=c).value or 0) for r in range(7, total_r))
            celda = ws.cell(row=total_r, column=c, value=suma or None)
            celda.number_format = '"$"#,##0' if c in (9, 14) else '0'
            celda.font = copy(ws['A6'].font)
    else:
        wb = openpyxl.load_workbook(os.path.join(PLANTILLAS, 'honorarios_general.xlsx'))
        ws = wb.active
        _insertar_columna_cups(ws)
        ws['A4'] = f"PROFESIONAL: {m.get('nombre', '')}"
        ws['F4'] = f"ÁREA: {m.get('especialidad', '')}"
        ws['A5'] = f"MES DE SERVICIOS: {nombre_mes}"
        ws['D5'] = f"AÑO: {anio}"
        # Relación separada por tipo de examen (RX, RX columna total x3, TAC...): título y subtotal por grupo.
        # Los médicos por horas van por fecha y hora de la cita (sin grupos)
        orden_cat = {c: i for i, c in enumerate(h.CATEGORIAS)}
        grupos = defaultdict(list)
        for l in lineas:
            grupos['' if por_horas else l.get('categoria', 'PROCEDIMIENTOS')].append(l)
        con_grupos = len(grupos) > 1
        filas_salida = []   # ('titulo', cat) | ('linea', l) | ('subtotal', cat, valor)
        for cat in sorted(grupos, key=lambda c: orden_cat.get(c, 99)):
            if con_grupos:
                filas_salida.append(('titulo', cat))
            filas_salida += [('linea', l) for l in grupos[cat]]
            if con_grupos:
                filas_salida.append(('subtotal', cat, sum(l['honorario'] for l in grupos[cat] if not l['por_horas'])))
        n_filas = max(len(filas_salida), 1)
        if n_filas > 2:   # la plantilla trae 2 filas de datos (7 y 8) y el total en la 9
            ws.insert_rows(9, n_filas - 2)
        estilo = [ws.cell(row=7, column=c) for c in range(1, 9)]
        alto = ws.row_dimensions[7].height
        negrita = copy(ws['A6'].font)
        n = 0
        for i, fila_s in enumerate(filas_salida, start=1):
            r = 6 + i
            if fila_s[0] != 'linea':
                for c in range(1, 9):
                    _copiar_estilo(estilo[c - 1], ws.cell(row=r, column=c))
                if fila_s[0] == 'titulo':
                    celda = ws.cell(row=r, column=1, value=fila_s[1])
                    celda.font = negrita
                else:
                    ws.cell(row=r, column=6, value=f"Subtotal {fila_s[1]}").font = negrita
                    celda = ws.cell(row=r, column=8, value=float(fila_s[2]))
                    celda.number_format = '"$"#,##0'
                    celda.font = negrita
                ws.row_dimensions[r].height = min(alto or 15, 30)
                continue
            l = fila_s[1]
            n += 1
            if l['tipo'] == 'CITA':
                valor, cups, examen = 'No se paga', '', f"CITA {l['descripcion']}".strip()
            else:
                valor = 'Incluida en agenda' if l['por_horas'] else float(l['honorario'])
                cups, examen = l['cod_servicio'], l['descripcion']
            # CUPS en su propia columna (texto, para que Excel no le quite ceros ni lo vuelva número)
            fila = [l['documento'], n, l['fecha'], l['paciente'], str(cups or ''), examen,
                    l.get('cantidad_pago', l['cantidad']), valor]
            if por_horas:
                fila += [l.get('_hora_cita') or '', l.get('_atendida') or '']
            for c, v in enumerate(fila, start=1):
                celda = ws.cell(row=r, column=c, value=v)
                base = estilo[min(c, 8) - 1]
                _copiar_estilo(base, celda)
                celda.alignment = copy(base.alignment)
                if c == 3:
                    celda.number_format = 'DD/MM/YYYY'
                elif c == 5:
                    celda.number_format = '@'
                elif c == 8:
                    celda.number_format = '"$"#,##0'
            ws.row_dimensions[r].height = min(alto or 15, 30)
        total_r = 7 + n_filas
        if por_horas:
            # Columnas extra: hora de la cita y si se atendió (con el estilo del encabezado VALOR)
            for c, titulo in ((9, 'HORA CITA'), (10, 'ATENDIDA')):
                celda = ws.cell(row=6, column=c, value=titulo)
                _copiar_estilo(ws.cell(row=6, column=8), celda)
                celda.alignment = copy(ws.cell(row=6, column=8).alignment)
            ws.column_dimensions['I'].width = 12
            ws.column_dimensions['J'].width = 20
        # Valor ya sumado (no fórmula): Excel en vista protegida muestra vacía una fórmula sin calcular
        total = ws.cell(row=total_r, column=8, value=float(sum(l['honorario'] for l in lineas if not l['por_horas'])))
        total.number_format = '"$"#,##0'
        texto = ws.cell(row=total_r + 3, column=1)
        if texto.value and str(texto.value).startswith('Yo'):
            texto.value = (f"Yo {m.get('nombre', '')} identificado con documento de identidad No ________ dejo "
                           f"constancia, que los servicios relacionados, corresponden a la totalidad de las "
                           f"actividades que desarrollé durante el mes {nombre_mes.lower()} del año {anio}.")
    buffer = io.BytesIO()
    wb.save(buffer)
    nombre = re.sub(r'[^A-Za-z0-9]+', '_', m.get('nombre', 'medico')).strip('_')
    respuesta = HttpResponse(buffer.getvalue(),
                             content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    respuesta['Content-Disposition'] = (f'attachment; filename="Honorarios_{nombre}_{periodo}'
                                        f'{"_fisiatria" if formato == "fisiatria" else ""}.xlsx"')
    return respuesta


def _columnas_fisiatria(l) -> list[tuple[int, Decimal]]:
    """[(columna EMG=0/VCN=1/REF H=2/ONDA F=3, cantidad)] de una línea para el formato de Fisiatría."""
    base = h.cups_base(l['cod_servicio'])
    col = next((i for i, (_, cups) in enumerate(COLUMNAS_FISIATRIA) if base in cups), None)
    if col is not None:
        # La neuroconducción por extremidad va en extremidades (lo que se paga), no en nervios
        return [(col, Decimal(str(l.get('cantidad_pago') or l['cantidad'] or 1)))]
    # Paquete particular: "PAQUETE 2 ELECTROMIOGRAFIAS + 2 NEUROCONDUCCIONES"
    texto = h.plano(l['descripcion'])
    if 'PAQUETE' in texto:
        partes = []
        for col, patron in ((0, r'(\d+)\s*ELECTROMIOGRAF'), (1, r'(\d+)\s*NEUROCONDUC')):
            m = re.search(patron, texto)
            if m:
                partes.append((col, Decimal(m.group(1))))
        return partes
    return []


# ── servicios sin factura en SIESA ───────────────────────────────────────────

def _sin_facturar(periodo: str) -> list[dict]:
    datos = construir(periodo)
    salida = []
    for l in datos['lineas']:
        if l['tipo'] == 'AGENDA' or l['factura']:
            continue
        salida.append({
            'sis_deta_id': l['sis_deta_id'], 'estudio': l['estudio'], 'fecha': l['fecha'],
            'entidad': l['contrato'] or 'SIN CONTRATO', 'cups': l['cod_servicio'], 'descripcion': l['descripcion'],
            'paciente': l['paciente'], 'tipo_id': l['tipo_id'], 'documento': l['documento'],
            'cantidad': l['cantidad'], 'valor': l['valor_facturado'],
            'medico': datos['medicos'].get(l['cod_medico'], {}).get('nombre', 'Sin médico'),
        })
    salida.sort(key=lambda x: (x['entidad'], x['cups'], x['fecha'] or h.date.min, x['paciente']))
    return salida


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def sin_facturar(request):
    periodo = _periodo(request)
    filas = _sin_facturar(periodo)
    if request.GET.get('exportar'):
        return _exportar_sin_facturar(periodo, filas)
    return JsonResponse({'periodo': periodo, 'filas': [
        dict(f, fecha=f['fecha'].isoformat() if f['fecha'] else None, valor=_num(f['valor'])) for f in filas]})


def _exportar_sin_facturar(periodo: str, filas: list[dict]) -> HttpResponse:
    """Excel por entidad, procedimiento y fecha + hoja de resumen por entidad y procedimiento."""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Sin facturar'
    encabezado = ['Entidad', 'CUPS', 'Procedimiento', 'Fecha', 'Estudio', 'Paciente', 'Documento', 'Médico',
                  'Cantidad', 'Valor']
    negrita, fondo = Font(bold=True, color='FFFFFF'), PatternFill('solid', fgColor='2D1B69')
    ws.append(encabezado)
    for c in ws[1]:
        c.font, c.fill, c.alignment = negrita, fondo, Alignment(horizontal='center')
    for f in filas:
        ws.append([f['entidad'], f['cups'], f['descripcion'], f['fecha'], f['estudio'], f['paciente'],
                   f"{f['tipo_id']} {f['documento']}".strip(), f['medico'], f['cantidad'], float(f['valor'])])
    for fila in ws.iter_rows(min_row=2):
        fila[3].number_format = 'DD/MM/YYYY'
        fila[9].number_format = '"$"#,##0'
    for letra, ancho in zip('ABCDEFGHIJ', (34, 11, 50, 12, 9, 34, 16, 30, 9, 13)):
        ws.column_dimensions[letra].width = ancho
    ws.auto_filter.ref = ws.dimensions
    ws.freeze_panes = 'A2'

    resumen = wb.create_sheet('Resumen')
    resumen.append(['Entidad', 'CUPS', 'Procedimiento', 'Servicios', 'Valor'])
    for c in resumen[1]:
        c.font, c.fill = negrita, fondo
    grupos = defaultdict(lambda: [0, Decimal(0), ''])
    for f in filas:
        g = grupos[(f['entidad'], f['cups'])]
        g[0] += 1
        g[1] += f['valor']
        g[2] = f['descripcion']
    entidad_actual = None
    for (entidad, cups), (n, valor, desc) in sorted(grupos.items()):
        if entidad_actual is not None and entidad != entidad_actual:
            resumen.append([])
        entidad_actual = entidad
        resumen.append([entidad, cups, desc, n, float(valor)])
        resumen.cell(row=resumen.max_row, column=5).number_format = '"$"#,##0'
    for letra, ancho in zip('ABCDE', (34, 11, 50, 11, 14)):
        resumen.column_dimensions[letra].width = ancho

    buffer = io.BytesIO()
    wb.save(buffer)
    respuesta = HttpResponse(buffer.getvalue(),
                             content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    respuesta['Content-Disposition'] = f'attachment; filename="Sin_facturar_SIESA_{periodo}.xlsx"'
    return respuesta


# ── CUPS sin tarifa ──────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def sin_tarifa(request):
    periodo = _periodo(request)
    datos = construir(periodo)
    grupos = {}
    for l in datos['lineas']:
        if not l['sin_tarifa'] or l['cod_medico'] == SIN_MEDICO:
            continue
        clave = (l['cod_medico'], l['cod_servicio'])
        g = grupos.setdefault(clave, {
            'cod_medico': l['cod_medico'],
            'medico': datos['medicos'].get(l['cod_medico'], {}).get('nombre', ''),
            'cups': l['cod_servicio'], 'descripcion': l['descripcion'], 'lineas': 0, 'facturado': Decimal(0),
            'contratos': set(), 'motivo': next((a for a in l['alertas'] if 'tarifa' in a.lower()), 'Sin tarifa'),
        })
        g['lineas'] += 1
        g['facturado'] += l['valor_facturado']
        g['contratos'].add(l['contrato'])
    salida = [dict(g, facturado=_num(g['facturado']), contratos=sorted(g['contratos'])) for g in grupos.values()]
    salida.sort(key=lambda g: (g['medico'], -g['lineas']))
    return JsonResponse({'periodo': periodo, 'cups': salida})


# ── indicadores ──────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def indicadores(request):
    """Glosas y pagos por médico, por mes y por motivo, con las líneas ya auditadas (OK o glosa)."""
    hasta = request.GET.get('hasta') or h.periodo_anterior()
    desde = request.GET.get('desde') or hasta
    if not (re.fullmatch(r'\d{4}-\d{2}', desde) and re.fullmatch(r'\d{4}-\d{2}', hasta)):
        return JsonResponse({'error': 'Periodo no válido'}, status=400)
    lineas = AuditoriaLinea.objects.filter(periodo__gte=desde, periodo__lte=hasta).exclude(estado='PENDIENTE')
    nombres = {m['codigo']: m for m in medicos_zeus()}
    por_medico = defaultdict(lambda: {'lineas': 0, 'ok': 0, 'glosas': 0, 'glosado': Decimal(0),
                                      'pagado': Decimal(0), 'calculado': Decimal(0)})
    por_mes = defaultdict(lambda: {'pagado': Decimal(0), 'glosado': Decimal(0), 'glosas': 0, 'lineas': 0})
    motivos = defaultdict(lambda: {'glosas': 0, 'glosado': Decimal(0)})
    cups_glosados = defaultdict(lambda: {'glosas': 0, 'glosado': Decimal(0), 'descripcion': ''})
    for d in lineas:
        calculado = d.honorario_calculado if d.honorario_calculado is not None else Decimal(0)
        final = (d.honorario_final if d.honorario_final is not None
                 else h.honorario_final(calculado, d.estado, d.valor_ajustado, d.valor_glosa))
        base = d.valor_ajustado if d.valor_ajustado is not None else calculado
        glosado = (base - final) if d.estado == 'GLOSA' else Decimal(0)
        m = por_medico[d.cod_medico or 0]
        m['lineas'] += 1
        m['ok'] += d.estado == 'OK'
        m['glosas'] += d.estado == 'GLOSA'
        m['glosado'] += glosado
        m['pagado'] += final
        m['calculado'] += calculado
        mes = por_mes[d.periodo]
        mes['lineas'] += 1
        mes['pagado'] += final
        if d.estado == 'GLOSA':
            mes['glosas'] += 1
            mes['glosado'] += glosado
            motivo = ' '.join((d.observacion or 'Sin motivo').split()).capitalize()[:120]
            motivos[motivo]['glosas'] += 1
            motivos[motivo]['glosado'] += glosado
            if d.cups:
                c = cups_glosados[d.cups]
                c['glosas'] += 1
                c['glosado'] += glosado
                c['descripcion'] = d.descripcion
    medicos_salida = []
    for cod, m in por_medico.items():
        info = nombres.get(cod, {})
        medicos_salida.append({
            'cod_medico': cod, 'medico': info.get('nombre') or 'SIN MÉDICO', 'especialidad': info.get('especialidad', ''),
            'lineas': m['lineas'], 'ok': m['ok'], 'glosas': m['glosas'], 'glosado': _num(m['glosado']),
            'pagado': _num(m['pagado']), 'calculado': _num(m['calculado']),
            'pct_glosas': round(100 * m['glosas'] / m['lineas'], 1) if m['lineas'] else 0,
        })
    return JsonResponse({
        'desde': desde, 'hasta': hasta, 'medicos': medicos_salida,
        'meses': [dict(periodo=p, pagado=_num(v['pagado']), glosado=_num(v['glosado']), glosas=v['glosas'],
                       lineas=v['lineas']) for p, v in sorted(por_mes.items())],
        'motivos': sorted([dict(motivo=k, glosas=v['glosas'], glosado=_num(v['glosado'])) for k, v in motivos.items()],
                          key=lambda x: -x['glosas'])[:15],
        'cups': sorted([dict(cups=k, descripcion=v['descripcion'], glosas=v['glosas'], glosado=_num(v['glosado']))
                        for k, v in cups_glosados.items()], key=lambda x: -x['glosas'])[:15],
        'cierres': AuditoriaCierre.objects.filter(periodo__gte=desde, periodo__lte=hasta).count(),
    })


# ── tarifas ──────────────────────────────────────────────────────────────────

def _tarifa_json(t: TarifaHonorario) -> dict:
    return {'id': t.id, 'area': t.area, 'encabezado': t.encabezado, 'cod_medico': t.cod_medico,
            'medico': t.medico, 'cups': t.cups, 'descripcion': t.descripcion, 'grupo': t.grupo,
            'tipo': t.tipo, 'valor': _num(t.valor), 'porcentaje': _num(t.porcentaje),
            'max_puntos': t.max_puntos, 'escalas': t.escalas, 'por_unidad': t.por_unidad,
            'solo_contrato': t.solo_contrato, 'texto_original': t.texto_original, 'activo': t.activo,
            'texto': _texto_tarifa(t)}


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def tarifas(request):
    return JsonResponse({'tarifas': [_tarifa_json(t) for t in TarifaHonorario.objects.all()]})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def importar_tarifas(request):
    archivo = request.FILES.get('archivo')
    if not archivo:
        return JsonResponse({'error': 'Adjunte el Excel de tarifas'}, status=400)
    try:
        nuevas, avisos = h.leer_excel_tarifas(archivo, medicos_zeus(), _medicos_activos())
    except Exception as exc:
        return JsonResponse({'error': f'No se pudo leer el Excel: {exc}'}, status=400)
    if not nuevas:
        return JsonResponse({'error': 'El Excel no trae tarifas reconocibles'}, status=400)
    # Las asignaciones manuales de médico (por encabezado) se conservan al reimportar
    manuales = dict(TarifaHonorario.objects.exclude(cod_medico__isnull=True)
                    .values_list('encabezado', 'cod_medico').distinct())
    nombres = {m['codigo']: m['nombre'] for m in medicos_zeus()}
    campos = {f.name for f in TarifaHonorario._meta.get_fields()}
    with transaction.atomic():
        TarifaHonorario.objects.exclude(area='Manual').delete()   # las creadas en la pantalla se conservan
        objetos = []
        for t in nuevas:
            if t.get('cod_medico') is None and manuales.get(t['encabezado']):
                t['cod_medico'] = manuales[t['encabezado']]
                t['medico'] = nombres.get(t['cod_medico'], t['medico'])
            objetos.append(TarifaHonorario(**{k: v for k, v in t.items() if k in campos}))
        TarifaHonorario.objects.bulk_create(objetos)
    sin_medico = sorted({t['encabezado'] for t in nuevas if t.get('cod_medico') is None})
    return JsonResponse({'ok': True, 'tarifas': len(objetos), 'avisos': avisos, 'sin_medico': sin_medico})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def editar_tarifa(request, tarifa_id: int):
    t = TarifaHonorario.objects.filter(pk=tarifa_id).first()
    if not t:
        return JsonResponse({'error': 'Tarifa no encontrada'}, status=404)
    return _editar(t, request.data)


def _editar(t: TarifaHonorario, d) -> JsonResponse:
    if 'tipo' in d and d['tipo'] in dict(TarifaHonorario.TIPOS):
        t.tipo = d['tipo']
    if 'grupo' in d and d['grupo'] in dict(TarifaHonorario.GRUPOS):
        t.grupo = d['grupo']
    for campo in ('valor', 'porcentaje'):
        if campo in d:
            setattr(t, campo, _dec(d[campo]))
    if 'max_puntos' in d:
        t.max_puntos = int(d['max_puntos']) if str(d['max_puntos'] or '').strip() else None
    for campo in ('escalas', 'solo_contrato'):
        if campo in d:
            setattr(t, campo, str(d[campo] or '').strip())
    for campo in ('por_unidad', 'activo'):
        if campo in d:
            setattr(t, campo, bool(d[campo]))
    t.save()
    return JsonResponse({'ok': True, 'tarifa': _tarifa_json(t)})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def crear_tarifa(request):
    """Tarifa nueva desde la pantalla (médico o CUPS que no están en el Excel)."""
    d = request.data
    try:
        cod = int(d.get('cod_medico'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Seleccione el médico'}, status=400)
    cups = h.norm_cups(d.get('cups'))
    if not cups or cups == '0':
        return JsonResponse({'error': 'Escriba el CUPS'}, status=400)
    nombre = next((m['nombre'] for m in medicos_zeus() if m['codigo'] == cod), '')
    t = TarifaHonorario.objects.create(area='Manual', encabezado=nombre, cod_medico=cod, medico=nombre, cups=cups,
                                       descripcion=(d.get('descripcion') or '').strip()[:255])
    return _editar(t, d)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def asignar_medico(request):
    """Asocia un encabezado del Excel ('MAIRA') con un médico de Zeus en todas sus tarifas."""
    encabezado = request.data.get('encabezado') or ''
    cod = request.data.get('cod_medico')
    cod = int(cod) if str(cod or '').strip() else None
    nombre = next((m['nombre'] for m in medicos_zeus() if m['codigo'] == cod), encabezado)
    n = TarifaHonorario.objects.filter(encabezado=encabezado).update(cod_medico=cod, medico=nombre)
    return JsonResponse({'ok': True, 'actualizadas': n})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def medicos(request):
    return JsonResponse({'medicos': sorted(medicos_zeus(), key=lambda m: m['nombre'])})


# ── Lumier ───────────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cargar_lumier(request):
    archivo = request.FILES.get('archivo')
    if not archivo:
        return JsonResponse({'error': 'Adjunte el Excel de Lumier'}, status=400)
    try:
        filas = h.leer_lumier(archivo)
    except Exception as exc:
        return JsonResponse({'error': f'No se pudo leer el Excel: {exc}'}, status=400)
    if not filas:
        return JsonResponse({'error': 'El archivo no trae estudios (¿es el informe de Lumier?)'}, status=400)
    # El informe es del MES DE LECTURA: todas sus filas quedan en ese mes, aunque traiga estudios de meses anteriores
    # (leídos tarde). Antes cada fila iba al mes de su fecha y el informe de octubre borraba el de septiembre.
    periodo = (request.POST.get('periodo') or '').strip()
    if not re.fullmatch(r'\d{4}-\d{2}', periodo):
        periodo = Counter(f['fecha'].strftime('%Y-%m') for f in filas).most_common(1)[0][0]
    lista_medicos, activos = medicos_zeus(), _medicos_activos()
    asociados, sin_asociar = {}, set()
    for f in filas:
        clave = f['profesional_doc'] or f['profesional']
        if clave not in asociados:
            asociados[clave] = h.asociar_medico(f['profesional'], lista_medicos, activos)
            if asociados[clave] is None and f['profesional']:
                sin_asociar.add(f['profesional'])
        f['cod_medico'] = asociados[clave]
        f['periodo'] = periodo
    with transaction.atomic():
        LumierEstudio.objects.filter(periodo=periodo).delete()
        LumierEstudio.objects.bulk_create([LumierEstudio(**f) for f in filas])
    anteriores = sum(1 for f in filas if f['fecha'].strftime('%Y-%m') < periodo)
    return JsonResponse({'ok': True, 'estudios': len(filas), 'periodo': periodo, 'periodos': {periodo: len(filas)},
                         'de_meses_anteriores': anteriores, 'profesionales_sin_asociar': sorted(sin_asociar)})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def hallazgos_lumier(request):
    periodo = _periodo(request)
    datos = construir(periodo)
    salida = []
    for x in datos['hallazgos']:
        y = dict(x)
        y['fecha'] = x['fecha'].isoformat() if x.get('fecha') else None
        salida.append(y)
    orden = {'MEDICO_DIFERENTE': 0, 'CUPS_DIFERENTE': 1, 'SOLO_LUMIER': 2, 'SOLO_ZEUS': 3}
    salida.sort(key=lambda x: (bool(x['decision']), orden.get(x['tipo'], 9), x['fecha'] or ''))
    return JsonResponse({'periodo': periodo, 'cargado': datos['lumier_cargado'],
                         'estudios': datos['lumier_estudios'], 'hallazgos': salida})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def resolver_lumier(request):
    periodo = _periodo(request)
    clave = str(request.data.get('clave') or '')
    decision = request.data.get('decision') or ''
    if not re.fullmatch(r'(MD|SL|SZ|CD|MR|RS):\d+', clave):
        return JsonResponse({'error': 'Hallazgo no válido'}, status=400)
    if decision == '':
        ResolucionLumier.objects.filter(clave=clave).delete()
        return JsonResponse({'ok': True})
    if decision not in dict(ResolucionLumier.DECISIONES):
        return JsonResponse({'error': 'Decisión no válida'}, status=400)
    ResolucionLumier.objects.update_or_create(
        clave=clave, defaults={'periodo': periodo, 'decision': decision,
                               'nota': (request.data.get('nota') or '').strip(), 'usuario': _usuario(request)})
    return JsonResponse({'ok': True})



# ── errores del médico en los resultados ─────────────────────────────────────
# Hallazgos de la revisión de RESULTADOS (RevisionIA) que son un error de lo que escribió el médico.
# No cuentan: el resultado sin cargar ("Ausencia del reporte"), el documento de otro paciente (error de cargue)
# ni lo que el sistema descartó porque la IA leyó mal el documento.
NO_ES_ERROR_MEDICO = re.compile(
    r'ausencia del reporte|sin resultado cargado|paciente no corresponde|'
    # La IA leyó el diagnóstico CIE-10 de la historia (H818, M545, G43X) como el procedimiento realizado: falso
    # positivo, no error del médico (caso 7711; los hallazgos cerrados antes del arreglo 1360a88 seguían contando)
    r"documento\s*(?:trae|tiene|reporta|es)?\s*:?\s*['\"‘“]?\s*[A-Za-z]\d{2}[0-9Xx]?\b", re.IGNORECASE)
CATEGORIAS_ERROR_RESULTADO = (
    ('NOMBRE', 'Nombre del paciente mal escrito',
     re.compile(r'nombre del (usuario|paciente)', re.IGNORECASE)),
    ('DATOS', 'Edad o documento del paciente',
     re.compile(r'\bedad\b|naci[óo]|documento de identidad|n[úu]mero de documento|identificaci[óo]n', re.IGNORECASE)),
    ('LATERALIDAD', 'Lado equivocado (derecho / izquierdo)',
     re.compile(r'derech\w*.*izquierd|izquierd\w*.*derech', re.IGNORECASE | re.DOTALL)),
    ('ESTUDIO', 'Estudio o procedimiento no corresponde',
     re.compile(r'no corresponde|no coincide|esperaba|no incluye|no se especifica|mientras que|'
                r'pero la admisi[óo]n|diferente', re.IGNORECASE)),
)
CATEGORIA_ERROR_OTRO = ('OTRO', 'Otro error en el resultado')
# Se calculan con los datos (no con el texto de la revisión IA)
CATEGORIA_SIN_RESULTADO = ('SIN_RESULTADO', 'Resultado sin cargar')
CATEGORIA_CANTIDAD = ('CANTIDAD', 'Cantidad del resultado menor a la facturada')
# Palabras del hallazgo → categoría de la línea (honorarios.categoria), para saber cuál médico leyó el estudio
PALABRAS_CATEGORIA = (
    (re.compile(r'\bRX\b|RADIOGRAF', re.IGNORECASE), 'RADIOGRAFÍA (RX)'),
    (re.compile(r'\bTAC\b|TOMOGRAF|UROTAC', re.IGNORECASE), 'TOMOGRAFÍA (TAC)'),
    (re.compile(r'RESONANCIA', re.IGNORECASE), 'RESONANCIA'),
    (re.compile(r'ECOGRAF', re.IGNORECASE), 'ECOGRAFÍA'),
    (re.compile(r'DOPPLER', re.IGNORECASE), 'DOPPLER'),
    (re.compile(r'MAMOGRAF', re.IGNORECASE), 'MAMOGRAFÍA'),
    (re.compile(r'\bPET', re.IGNORECASE), 'PET-CT'),
    (re.compile(r'SUE[ÑN]O|POLISOMNO|CPAP', re.IGNORECASE), 'ESTUDIOS DEL SUEÑO'),
    (re.compile(r'CONSULTA', re.IGNORECASE), 'CONSULTAS'),
)


def errores_resultado(descripcion: str) -> list[tuple[str, str, str]]:
    """Partes del hallazgo que son error del médico: [(clave, categoría, texto)]. Vacío si ninguna lo es."""
    salida = []
    for parte in (descripcion or '').split(' | '):
        parte = parte.strip()
        if not parte or NO_ES_ERROR_MEDICO.search(parte):
            continue
        clave, nombre = next(((c, n) for c, n, rx in CATEGORIAS_ERROR_RESULTADO if rx.search(parte)),
                             CATEGORIA_ERROR_OTRO)
        salida.append((clave, nombre, parte))
    return salida


def medicos_del_error(texto: str, lineas: list[dict]) -> set:
    """Médicos de la admisión a los que se atribuye el error: si hay varios, el que leyó ese tipo de estudio."""
    medicos = {l['cod_medico_zeus'] for l in lineas if l['cod_medico_zeus'] != SIN_MEDICO}
    if len(medicos) <= 1:
        return medicos or {SIN_MEDICO}
    categorias = {cat for rx, cat in PALABRAS_CATEGORIA if rx.search(texto)}
    elegidos = {l['cod_medico_zeus'] for l in lineas
                if l['cod_medico_zeus'] != SIN_MEDICO and h.categoria(l['cod_servicio'], l['descripcion']) in categorias}
    return elegidos or medicos


def _requiere_resultado(l: dict) -> bool:
    """La línea debe tener RESULTADO cargado: no las consultas, la sedación ni los particulares."""
    return (h.categoria(l['cod_servicio'], l['descripcion']) != 'CONSULTAS'
            and h.cups_base(l['cod_servicio']) != '998702'
            and h.grupo_contrato(l['contrato']) != 'PARTICULAR')


def _estado_error(r) -> str | None:
    """PENDIENTE / CORREGIDO / ACEPTADO, o None si no fue error del médico (se corrigió el dato en Zeus)."""
    if r.Resuelta and re.search(r'zeus', r.NotaResolucion or '', re.IGNORECASE):
        return None
    if not r.Resuelta:
        return 'PENDIENTE'
    return 'ACEPTADO' if r.Resolucion == 'ACEPTADO' else 'CORREGIDO'


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def errores_resultados(request):
    """
    Errores del médico en los resultados de las admisiones del mes (los detecta la revisión de resultados):
    nombre o datos del paciente mal escritos, lado equivocado, estudio que no corresponde. Cuenta también los ya
    corregidos (el error se cometió); el mismo error repetido en una admisión cuenta una sola vez.
    """
    from gedocumental.models import RevisionIA
    periodo = _periodo(request)
    por_estudio = defaultdict(list)
    for l in _lineas_zeus(periodo):
        por_estudio[l['estudio']].append(l)
    nombres = {m['codigo']: m for m in medicos_zeus()}

    errores = {}   # (admisión, categoría) → error; la revisión más reciente define el estado
    ids = list(por_estudio)
    for i in range(0, len(ids), 1000):
        revisiones = (RevisionIA.objects
                      .filter(AdmisionId__in=ids[i:i + 1000], TipoDocumento__iexact='RESULTADO')
                      .exclude(TipoHallazgo='OK').exclude(Resolucion='DESCARTADO')
                      .order_by('Fecha'))
        for r in revisiones:
            estado = _estado_error(r)
            for clave, nombre, texto in errores_resultado(r.Descripcion):
                if estado is None:   # el dato estaba mal en Zeus: no era error del médico
                    errores.pop((r.AdmisionId, clave), None)
                    continue
                anterior = errores.get((r.AdmisionId, clave)) or {}
                errores[(r.AdmisionId, clave)] = {
                    'id': r.IdRevision, 'admision': r.AdmisionId, 'categoria': clave, 'categoria_texto': nombre,
                    'descripcion': texto, 'estado': estado,
                    'fecha_hallazgo': anterior.get('fecha_hallazgo') or r.Fecha.date().isoformat(),
                }

    # Resultado sin cargar en GE y electrodiagnóstico con menos nervios / extremidades que lo facturado
    con_resultado = mres.medicos_por_estudio(ids)
    cantidades = cres.por_estudio({e for e, ls in por_estudio.items()
                                   if any(cres.es_electro(l['cod_servicio']) for l in ls)})
    for estudio, lineas in por_estudio.items():
        if estudio not in con_resultado:
            requieren = [l for l in lineas if _requiere_resultado(l)]
            if requieren:
                errores[(estudio, CATEGORIA_SIN_RESULTADO[0])] = {
                    'id': None, 'admision': estudio, 'categoria': CATEGORIA_SIN_RESULTADO[0],
                    'categoria_texto': CATEGORIA_SIN_RESULTADO[1], 'estado': 'PENDIENTE', 'fecha_hallazgo': None,
                    'descripcion': 'No hay RESULTADO cargado en GE para ' + ', '.join(
                        sorted({f"{l['cod_servicio']} {l['descripcion']}" for l in requieren}))[:250],
                    'cods': {l['cod_medico_zeus'] for l in requieren}}
            continue
        faltan = [(l, n) for l in lineas
                  for n in [cres.faltante(l['cod_servicio'], l['cantidad'], cantidades.get(estudio))] if n is not None]
        if faltan:
            errores[(estudio, CATEGORIA_CANTIDAD[0])] = {
                'id': None, 'admision': estudio, 'categoria': CATEGORIA_CANTIDAD[0],
                'categoria_texto': CATEGORIA_CANTIDAD[1], 'estado': 'PENDIENTE', 'fecha_hallazgo': None,
                'descripcion': '; '.join(f"{l['cod_servicio']}: facturado {int(l['cantidad'])}, el resultado trae {n} "
                                         f"{cres.unidad(l['cod_servicio'])}" for l, n in faltan),
                'cods': {l['cod_medico_zeus'] for l, _ in faltan}}

    medicos = defaultdict(lambda: {'errores': 0, 'admisiones_error': set(), 'pendientes': 0,
                                   'por_categoria': defaultdict(int)})
    filas = []
    for e in errores.values():
        lineas = por_estudio[e['admision']]
        cods = e.pop('cods', None) or medicos_del_error(e['descripcion'], lineas)
        for cod in cods:
            m = medicos[cod]
            m['errores'] += 1
            m['admisiones_error'].add(e['admision'])
            m['pendientes'] += e['estado'] == 'PENDIENTE'
            m['por_categoria'][e['categoria']] += 1
        l0 = lineas[0]
        servicios = [l for l in lineas if l['cod_medico_zeus'] in cods] or lineas
        filas.append(dict(
            e, fecha=l0['fecha'].isoformat() if l0['fecha'] else None, paciente=l0['paciente'],
            documento=f"{l0['tipo_id']} {l0['documento']}".strip(), contrato=l0['contrato'],
            cod_medicos=sorted(cods),
            medico=', '.join(nombres.get(c, {}).get('nombre', 'SIN MÉDICO') for c in sorted(cods)),
            servicios=', '.join(sorted({f"{l['cod_servicio']} {l['descripcion']}" for l in servicios}))[:300],
        ))

    # Admisiones de cada médico en el mes: base del porcentaje
    admisiones = defaultdict(set)
    for estudio, lineas in por_estudio.items():
        for l in lineas:
            admisiones[l['cod_medico_zeus']].add(estudio)
    medicos_salida = []
    for cod, m in medicos.items():
        info = nombres.get(cod, {})
        total = len(admisiones.get(cod, ()))
        medicos_salida.append({
            'cod_medico': cod, 'medico': info.get('nombre') or 'SIN MÉDICO', 'especialidad': info.get('especialidad', ''),
            'errores': m['errores'], 'pendientes': m['pendientes'], 'admisiones': total,
            'admisiones_error': len(m['admisiones_error']),
            'pct': round(100 * len(m['admisiones_error']) / total, 1) if total else 0,
            'por_categoria': dict(m['por_categoria']),
        })
    medicos_salida.sort(key=lambda x: (-x['errores'], x['medico']))
    filas.sort(key=lambda f: (f['estado'] != 'PENDIENTE', f['medico'], f['fecha'] or ''))
    categorias = ([{'clave': c, 'texto': n} for c, n, _ in CATEGORIAS_ERROR_RESULTADO]
                  + [{'clave': c, 'texto': n} for c, n in (CATEGORIA_CANTIDAD, CATEGORIA_SIN_RESULTADO,
                                                            CATEGORIA_ERROR_OTRO)])
    return JsonResponse({'periodo': periodo, 'medicos': medicos_salida, 'errores': filas, 'categorias': categorias})


# ── médico del resultado ─────────────────────────────────────────────────────
# Mes vencido: el médico al que se le paga cada línea debe ser el que firma el RESULTADO cargado en GE para esa
# admisión. Los PDFs se leen una vez (botón "Leer resultados" o comando leer_medicos_resultados) y lo leído queda en
# MedicoResultado.
_BLOQUEO_LECTURA = os.path.join(tempfile.gettempdir(), 'auditoria_leer_resultados.lock')
_LECTURA_MAX_SEG = 3 * 3600


def _leyendo() -> str:
    """Periodo que se está leyendo ('' si no hay lectura en curso)."""
    try:
        if time.time() - os.path.getmtime(_BLOQUEO_LECTURA) < _LECTURA_MAX_SEG:
            with open(_BLOQUEO_LECTURA, encoding='utf-8') as f:
                return f.read().strip()
    except OSError:
        pass
    return ''


def _leer_en_segundo_plano(periodo: str, estudios: set, electro: set | None = None):
    from django.db import connections as conns
    try:
        def progreso(hechos, total):
            if hechos % 20 == 0:
                os.utime(_BLOQUEO_LECTURA)   # sigue viva
        mres.procesar(estudios, progreso=progreso)
        if electro:
            cres.procesar(electro, progreso=progreso)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Falló la lectura de médicos de resultados de %s', periodo)
    finally:
        try:
            os.remove(_BLOQUEO_LECTURA)
        except OSError:
            pass
        invalidar_cache_auditoria()
        conns.close_all()
        precalentar_auditoria(periodo)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def resultados_medico(request):
    periodo = _periodo(request)
    datos = construir(periodo)
    salida = []
    for x in datos['hallazgos_resultado']:
        y = dict(x)
        y['fecha'] = x['fecha'].isoformat() if x.get('fecha') else None
        salida.append(y)
    orden = {'MEDICO_RESULTADO': 0, 'RESULTADO_SIN_MEDICO': 1}
    salida.sort(key=lambda x: (bool(x['decision']), orden.get(x['tipo'], 9), x['fecha'] or ''))
    return JsonResponse({'periodo': periodo, 'hallazgos': salida, 'resultados': datos['resultados'],
                         'leyendo': _leyendo() == periodo})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def leer_resultados_medico(request):
    periodo = _periodo(request)
    if _leyendo():
        return JsonResponse({'ok': True, 'leyendo': True, 'mensaje': 'Ya hay una lectura en curso'})
    cod_medico = request.data.get('cod_medico')
    if cod_medico not in (None, ''):
        # Solo las admisiones del médico que se está auditando
        lineas = [l for l in construir(periodo)['lineas']
                  if l['tipo'] == 'SERVICIO' and l['cod_medico'] == int(cod_medico)]
    else:
        lineas = _lineas_zeus(periodo)
    estudios = {l['estudio'] for l in lineas}
    electro = {l['estudio'] for l in lineas if cres.es_electro(l['cod_servicio'])}
    with open(_BLOQUEO_LECTURA, 'w', encoding='utf-8') as f:
        f.write(periodo)
    threading.Thread(target=_leer_en_segundo_plano, args=(periodo, estudios, electro), daemon=True).start()
    return JsonResponse({'ok': True, 'leyendo': True, 'admisiones': len(estudios)})
