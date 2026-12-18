"""
Capacitaciones de la Intranet NeuroDX (solo lectura).

La intranet (Node/Express, puerto 4040) no tiene base SQL: guarda todo en archivos JSON dentro de su
volumen Docker `intranet_data`, que se monta en solo lectura en settings.INTRANET_DATA_DIR:
  - capacitaciones.json               cursos (mes, rolDestino/areasDestino, fechaLimite, notaMinima...)
  - resultados_capacitaciones.json    un registro por usuario y curso (mejor nota, completado, intentos)
  - usuarios.json                     usuarios de la intranet (se usa solo id, username, nombre,
                                      documento, cargo, area; NUNCA se devuelve el hash de clave)
  - grupos_capacitacion.json          grupos/áreas con sus miembros

"Convocado" replica puedeUsuarioVerCapacitacion() de src/routes/capacitacionesRoutes.js de la
intranet, sin el acceso total de administradores/creador (ellos ven todo pero no están convocados).
"Todos" = solo quien pertenece a algún grupo, igual que en la intranet.

Indicadores separados (como pide el punto 6):
  asistencia  = presentaron / convocados
  aprobación  = aprobados / presentaron
  cumplimiento = aprobados / convocados
El cruce con nómina es por documento (usuarios.documento ↔ Nm_Empleado.Identificacion).
"""
import json
import os
import unicodedata
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.db import connections
from rest_framework.response import Response
from rest_framework.views import APIView

from gestionhumana.permisos import EsGestionHumana

TZ = timezone(timedelta(hours=-5))  # Colombia, sin horario de verano
MESES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto',
         'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']
PARA_TODOS = {'todos', 'todos los roles', 'todas las areas', 'general', 'todos los grupos', 'personal general'}
DIAS_POR_VENCER = 30


# ── Lectura de la intranet ─────────────────────────────────────────────────
class IntranetNoDisponible(Exception):
    pass


def _leer(nombre, obligatorio=True):
    ruta = os.path.join(settings.INTRANET_DATA_DIR, nombre)
    if not os.path.exists(ruta):
        if obligatorio:
            raise IntranetNoDisponible(f'No se encontró {nombre} en {settings.INTRANET_DATA_DIR}')
        return []
    with open(ruta, encoding='utf-8-sig') as f:
        datos = json.load(f)
    return datos if isinstance(datos, list) else []


def _fecha_mod(nombre):
    ruta = os.path.join(settings.INTRANET_DATA_DIR, nombre)
    if not os.path.exists(ruta):
        return None
    return datetime.fromtimestamp(os.path.getmtime(ruta), TZ).strftime('%Y-%m-%d %H:%M')


def cargar_intranet():
    usuarios = [{
        'id': str(u.get('id', '')),
        'username': str(u.get('username') or ''),
        'nombre': str(u.get('nombre') or u.get('username') or ''),
        'documento': str(u.get('documento') or ''),
        'cargo': str(u.get('cargo') or ''),
        'area': str(u.get('area') or ''),
    } for u in _leer('usuarios.json') if isinstance(u, dict)]
    return {
        'capacitaciones': [c for c in _leer('capacitaciones.json') if isinstance(c, dict)],
        'resultados': [r for r in _leer('resultados_capacitaciones.json', obligatorio=False) if isinstance(r, dict)],
        'usuarios': usuarios,
        'grupos': [g for g in _leer('grupos_capacitacion.json', obligatorio=False) if isinstance(g, dict)],
        'actualizado': _fecha_mod('resultados_capacitaciones.json') or _fecha_mod('capacitaciones.json'),
    }


# ── Reglas portadas de la intranet ─────────────────────────────────────────
def norm(s):
    s = unicodedata.normalize('NFD', str(s or '').lower())
    return ''.join(ch for ch in s if unicodedata.category(ch) != 'Mn').strip()


def parse_fecha(s):
    """Fechas de la intranet: 'YYYY-MM-DDTHH:MM' en hora Colombia, o ISO con zona."""
    s = str(s or '').strip()
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        try:
            d = datetime.strptime(s[:10], '%Y-%m-%d')
        except ValueError:
            return None
    return d.replace(tzinfo=TZ) if d.tzinfo is None else d.astimezone(TZ)


def esta_publicada(cap, ahora):
    pub = parse_fecha(cap.get('fechaPublicacion'))
    return pub is None or ahora >= pub


def _miembros(grupo):
    m = grupo.get('miembros')
    return m if isinstance(m, list) else []


def es_miembro_de_algun_grupo(u, grupos):
    u_name, u_id = norm(u['username']), u['id']
    return any((u_name and norm(m) == u_name) or (u_id and str(m) == u_id)
               for g in grupos for m in _miembros(g))


def destinos(cap):
    ad = cap.get('areasDestino')
    if isinstance(ad, list) and ad:
        raw = ad
    elif isinstance(ad, str) and ad.strip():
        raw = ad
    else:
        raw = cap.get('rolDestino') or 'Todos'
    if isinstance(raw, list):
        return [str(s).strip() for s in raw]
    return [s.strip() for s in str(raw).split(',')]


def esta_convocado(u, cap, grupos):
    """puedeUsuarioVerCapacitacion() de la intranet, sin el bypass de admin/creador."""
    dest = destinos(cap)
    para_todos = len(dest) == 0 or any(norm(d) in PARA_TODOS for d in dest)

    u_id, u_name = u['id'], u['username'].lower()
    excluidos = cap.get('usuariosExcluidos')
    if isinstance(excluidos, list) and any(
            (u_name and str(x).lower() == u_name) or (u_id and str(x) == u_id) for x in excluidos):
        return False

    if para_todos:
        return es_miembro_de_algun_grupo(u, grupos)

    ud = cap.get('usuariosDestino')
    if isinstance(ud, list) and any(str(x).lower() == u_name or str(x) == u_id for x in ud):
        return True

    u_area, u_cargo = norm(u['area']), norm(u['cargo'])
    for d in dest:
        t = norm(d)
        if not t:
            continue
        if t == u_name or t == u_id:
            return True
        grupo = next((g for g in grupos if norm(g.get('id')) == t or norm(g.get('nombre')) == t), None)
        if grupo:
            if any(norm(m) == u_name or str(m) == u_id for m in _miembros(grupo)):
                return True
            if u_area and (u_area == norm(grupo.get('nombre')) or u_area == norm(grupo.get('id'))):
                return True
        else:
            if u_area and u_area == t:
                return True
            if u_cargo and t in u_cargo:
                return True
    return False


# ── Cruce con nómina ───────────────────────────────────────────────────────
def doc_norm(v):
    return ''.join(ch for ch in str(v or '') if ch.isalnum()).upper().lstrip('0')


SQL_EMPLEADOS = """
SELECT LTRIM(RTRIM(e.Identificacion)), c.IDEN, ISNULL(cg.Nombre, 'Sin cargo'),
       CASE WHEN c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 THEN 1 ELSE 0 END
FROM dbo.Nm_Empleado e
JOIN dbo.Nm_Contrato c ON c.IDEN_Empleado = e.IDEN
LEFT JOIN dbo.Nm_Cargo cg ON cg.IDEN = c.IDEN_Cargo
WHERE ISNULL(LTRIM(RTRIM(e.Identificacion)), '') <> ''
ORDER BY CASE WHEN c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 THEN 0 ELSE 1 END, c.IDEN DESC
"""


def empleados_nomina():
    """{documento_normalizado: {cargo_nomina, activo_nomina}} priorizando el contrato activo."""
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_EMPLEADOS)
        filas = cur.fetchall()
    out = {}
    for doc, _iden, cargo, activo in filas:
        k = doc_norm(doc)
        if k and k not in out:
            out[k] = {'cargo_nomina': cargo, 'activo_nomina': bool(activo)}
    return out


# ── Cálculo ────────────────────────────────────────────────────────────────
def _anio(cap, resultados_cap):
    """La intranet solo guarda el mes: el año sale de la publicación o del límite.
    Un curso de diciembre con límite en enero es del año anterior al límite."""
    mes = (MESES.index(cap['mes']) + 1) if cap.get('mes') in MESES else None
    pub = parse_fecha(cap.get('fechaPublicacion'))
    if pub:
        return pub.year
    lim = parse_fecha(cap.get('fechaLimite'))
    if lim:
        return lim.year - 1 if mes and mes > lim.month else lim.year
    fechas = [parse_fecha(r.get('fecha_intento')) for r in resultados_cap]
    fechas = [f for f in fechas if f]
    return min(fechas).year if fechas else None


def _pct(a, b):
    return round(a / b, 4) if b else None


def adherencia_grupos(cap, grupos, usuarios, convocados_set, aprobados_set):
    """Por cada grupo al que va dirigido el curso (todos si es "Todos"): convocados del grupo y
    cuántos aprobaron. Igual que /api/capacitaciones/adherencia de la intranet, pero contando solo
    a los convocados (quita excluidos)."""
    dest = destinos(cap)
    if not dest or any(norm(d) in PARA_TODOS for d in dest):
        aplican = grupos
    else:
        claves = {norm(d) for d in dest}
        aplican = [g for g in grupos if norm(g.get('id')) in claves or norm(g.get('nombre')) in claves]
    por_clave = {}
    for u in usuarios:
        if u['username']:
            por_clave[norm(u['username'])] = u
        if u['id']:
            por_clave[u['id']] = u
    out = []
    for g in aplican:
        miembros = set()
        for m in _miembros(g):
            u = por_clave.get(str(m)) or por_clave.get(norm(m))
            if u and u['username'].lower() in convocados_set:
                miembros.add(u['username'].lower())
        if not miembros:
            continue
        apr = len(miembros & aprobados_set)
        out.append({'grupo': g.get('nombre') or str(g.get('id')), 'color': g.get('color') or None,
                    'convocados': len(miembros), 'aprobados': apr, 'pendientes': len(miembros) - apr,
                    'cumplimiento': _pct(apr, len(miembros))})
    return sorted(out, key=lambda x: x['grupo'])


def calcular(datos, nomina, ahora):
    usuarios, grupos = datos['usuarios'], datos['grupos']
    por_username = {u['username'].lower(): u for u in usuarios if u['username']}
    por_id = {u['id']: u for u in usuarios if u['id']}

    res_por_cap = {}
    for r in datos['resultados']:
        res_por_cap.setdefault(str(r.get('capacitacion_id')), []).append(r)

    def usuario_de(r):
        uid = str(r.get('usuario_id') or '')
        return por_username.get(uid.lower()) or por_id.get(uid)

    def info_nomina(u):
        n = nomina.get(doc_norm(u['documento'])) if u else None
        if n is None:
            return {'cargo_nomina': None, 'en_nomina': 'no_encontrado'}
        return {'cargo_nomina': n['cargo_nomina'], 'en_nomina': 'activo' if n['activo_nomina'] else 'retirado'}

    capacitaciones, detalle, por_usuario = [], {}, {}
    for cap in datos['capacitaciones']:
        cid = str(cap.get('id'))
        res_cap = res_por_cap.get(cid, [])
        res_por_user = {}
        for r in res_cap:
            u = usuario_de(r)
            clave = u['username'].lower() if u else str(r.get('usuario_id') or '').lower()
            res_por_user[clave] = r

        publicada = esta_publicada(cap, ahora)
        limite = parse_fecha(cap.get('fechaLimite'))
        limite_pasado = bool(limite and ahora > limite)
        nota_min = cap.get('notaMinima')
        try:
            nota_min = float(nota_min) if nota_min not in (None, '') else 85.0
        except (TypeError, ValueError):
            nota_min = 85.0

        convocados = [u for u in usuarios if esta_convocado(u, cap, grupos)]
        filas = []
        presentaron = aprobados = 0
        notas, notas_pre = [], []
        for u in convocados:
            r = res_por_user.get(u['username'].lower())
            if r:
                presentaron += 1
                aprobado = bool(r.get('completado'))
                aprobados += aprobado
                for campo, lista in (('nota_postest', notas), ('nota_pretest', notas_pre)):
                    try:
                        if r.get(campo) not in (None, ''):
                            lista.append(float(r.get(campo)))
                    except (TypeError, ValueError):
                        pass
                estado = 'aprobado' if aprobado else 'no_aprobado'
            else:
                estado = 'sin_presentar'
            if estado != 'aprobado' and limite_pasado:
                estado = 'vencido' if estado == 'sin_presentar' else 'no_aprobado'
            filas.append({
                'usuario': u['username'],
                'nombre': u['nombre'],
                'documento': u['documento'],
                'cargo_intranet': u['cargo'],
                'area': u['area'],
                **info_nomina(u),
                'estado': estado,
                'nota_pretest': r.get('nota_pretest') if r else None,
                'nota_postest': r.get('nota_postest') if r else None,
                'intentos': r.get('intentos_usados') if r else None,
                'max_intentos': r.get('max_intentos', cap.get('maxIntentos')) if r else cap.get('maxIntentos'),
                'fecha': r.get('fecha_intento') if r else None,
            })
            if publicada:
                pu = por_usuario.setdefault(u['username'].lower(), {
                    'usuario': u['username'], 'nombre': u['nombre'], 'documento': u['documento'],
                    'cargo_intranet': u['cargo'], 'area': u['area'], **info_nomina(u),
                    'convocadas': 0, 'aprobadas': 0, 'no_aprobadas': 0, 'sin_presentar': 0, 'vencidas': 0,
                })
                pu['convocadas'] += 1
                pu[{'aprobado': 'aprobadas', 'no_aprobado': 'no_aprobadas',
                    'sin_presentar': 'sin_presentar', 'vencido': 'vencidas'}[estado]] += 1

        convocados_set = {u['username'].lower() for u in convocados}
        aprobados_set = {f['usuario'].lower() for f in filas if f['estado'] == 'aprobado'}
        fuera = sum(1 for k in res_por_user if k not in convocados_set)
        n_conv = len(convocados)
        pendientes = n_conv - aprobados
        dias_limite = (limite.date() - ahora.date()).days if limite else None

        capacitaciones.append({
            'id': cap.get('id'),
            'titulo': cap.get('titulo') or '',
            'mes': cap.get('mes') or '',
            'mes_num': (MESES.index(cap.get('mes')) + 1) if cap.get('mes') in MESES else None,
            'anio': _anio(cap, res_cap),
            'categoria': cap.get('categoria') or '',
            'area': cap.get('area') or '',
            'modulo': cap.get('modulo') or 'general',
            'destino': ', '.join(destinos(cap)),
            'fecha_publicacion': cap.get('fechaPublicacion') or None,
            'fecha_limite': cap.get('fechaLimite') or None,
            'dias_para_limite': dias_limite,
            'publicada': publicada,
            'limite_pasado': limite_pasado,
            'por_vencer': bool(publicada and limite and not limite_pasado
                               and dias_limite is not None and dias_limite <= DIAS_POR_VENCER and pendientes > 0),
            'nota_minima': nota_min,
            'convocados': n_conv,
            'presentaron': presentaron,
            'aprobados': aprobados,
            'pendientes': pendientes,
            'resultados_fuera_convocatoria': fuera,
            'asistencia': _pct(presentaron, n_conv),
            'aprobacion': _pct(aprobados, presentaron),
            'cumplimiento': _pct(aprobados, n_conv),
            'nota_promedio': round(sum(notas) / len(notas), 1) if notas else None,
            'pretest_promedio': round(sum(notas_pre) / len(notas_pre), 1) if notas_pre else None,
            'reprobados': presentaron - aprobados,
            'intentos': len(res_cap),
            'adherencia_grupos': adherencia_grupos(cap, grupos, usuarios, convocados_set, aprobados_set),
        })
        orden = {'vencido': 0, 'no_aprobado': 1, 'sin_presentar': 2, 'aprobado': 3}
        detalle[cid] = sorted(filas, key=lambda f: (orden[f['estado']], f['nombre']))

    capacitaciones.sort(key=lambda c: (-(c['anio'] or 0), -(c['mes_num'] or 0), str(c['titulo'])))
    return capacitaciones, detalle, sorted(por_usuario.values(), key=lambda p: p['nombre'])


def _contexto():
    datos = cargar_intranet()
    nomina = empleados_nomina()
    return datos, nomina, datetime.now(TZ)


class CapacitacionesView(APIView):
    """GET /api/v2/gestion-humana/capacitaciones/ — resumen por curso y por colaborador."""
    permission_classes = [EsGestionHumana]

    def get(self, request):
        try:
            datos, nomina, ahora = _contexto()
        except IntranetNoDisponible as e:
            return Response({'error': str(e), 'sin_datos': True}, status=503)
        caps, _detalle, colaboradores = calcular(datos, nomina, ahora)

        # Colaboradores activos en nómina sin usuario en la intranet (no pueden recibir capacitaciones)
        docs_intranet = {doc_norm(u['documento']) for u in datos['usuarios'] if u['documento']}
        sin_usuario = sum(1 for k, v in nomina.items() if v['activo_nomina'] and k not in docs_intranet)

        return Response({
            'actualizado': datos['actualizado'],
            'generado': ahora.strftime('%Y-%m-%d %H:%M'),
            'dias_por_vencer': DIAS_POR_VENCER,
            'capacitaciones': caps,
            'colaboradores': colaboradores,
            'activos_nomina_sin_usuario_intranet': sin_usuario,
        })


class CapacitacionDetalleView(APIView):
    """GET /api/v2/gestion-humana/capacitaciones/<id>/ — convocados con su estado."""
    permission_classes = [EsGestionHumana]

    def get(self, request, cap_id):
        try:
            datos, nomina, ahora = _contexto()
        except IntranetNoDisponible as e:
            return Response({'error': str(e), 'sin_datos': True}, status=503)
        caps, detalle, _ = calcular(datos, nomina, ahora)
        cap = next((c for c in caps if str(c['id']) == str(cap_id)), None)
        if cap is None:
            return Response({'error': 'Capacitación no encontrada'}, status=404)
        return Response({'capacitacion': cap, 'convocados': detalle[str(cap_id)]})
