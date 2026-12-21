"""
Relojes biométricos ZKTeco → GE (tabla gh_marcacion_reloj). SOLO LECTURA del dispositivo.

- Se conecta por el protocolo ZKTeco (puerto 4370, librería pyzk), pide el historial de asistencia y se
  desconecta. No borra, no deshabilita ni modifica el reloj.
- El número de usuario del reloj es Nm_Empleado.CodDispositivoExterno en Zeus Nómina: así cada marcación
  queda asociada al contrato (prioriza el contrato activo).
- Respaldo: cargar el archivo exportado del reloj (.dat / .txt / .csv).
- Tipo de marca (punch ZKTeco): 0, 3, 4 = entrada; 1, 2, 5 = salida (mismo criterio del proyecto de TH).

Los relojes se configuran con variables de entorno (valores por defecto = red de la clínica):
  BIOMETRIC_IMAGENES_IP=192.168.1.179  BIOMETRIC_TORRE_IP=192.168.1.180  BIOMETRIC_PORT=4370
"""
import os
import re
from datetime import datetime

from django.db import connections

from gestionhumana.models import MarcacionReloj, SincronizacionReloj

PUERTO = int(os.environ.get('BIOMETRIC_PORT', '4370'))
DISPOSITIVOS = {
    'IMAGENES': {'nombre': 'Reloj sede Imágenes', 'ip': os.environ.get('BIOMETRIC_IMAGENES_IP', '192.168.1.179')},
    'TORRE':    {'nombre': 'Reloj sede Torre',    'ip': os.environ.get('BIOMETRIC_TORRE_IP', '192.168.1.180')},
}
ENTRADA, SALIDA = {'0', '3', '4'}, {'1', '2', '5'}

SQL_CODIGOS = """
SELECT e.CodDispositivoExterno, c.IDEN
FROM dbo.Nm_Empleado e
JOIN dbo.Nm_Contrato c ON c.IDEN_Empleado = e.IDEN
WHERE e.CodDispositivoExterno > 0
ORDER BY CASE WHEN c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0 THEN 0 ELSE 1 END, c.IDEN DESC
"""


def mapa_codigos():
    """{número en el reloj: IDEN del contrato}, priorizando el contrato activo."""
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_CODIGOS)
        filas = cur.fetchall()
    out = {}
    for cod, iden in filas:
        out.setdefault(int(cod), int(iden))
    return out


def tipo_marca(punch):
    p = str(punch if punch is not None else '').strip().upper()
    if p in SALIDA or p.startswith('S') or 'OUT' in p:
        return 'S'
    if p in ENTRADA or p.startswith('E') or 'IN' in p:
        return 'E'
    return ''


def leer_reloj(ip, puerto=PUERTO, timeout=8):
    """Lee el historial completo del reloj. Solo lectura: connect → get_attendance → disconnect."""
    try:
        from zk import ZK
    except ImportError as e:  # pragma: no cover
        raise RuntimeError('Falta la librería pyzk en el servidor (requirements.txt).') from e
    conn = None
    registros = []
    try:
        # ommit_ping: el contenedor no tiene el binario ping; la conexión TCP ya confirma que responde.
        conn = ZK(ip, port=puerto, timeout=timeout, password=0, force_udp=False, ommit_ping=True).connect()
        for att in conn.get_attendance() or []:
            uid = str(getattr(att, 'user_id', '')).strip()
            ts = getattr(att, 'timestamp', None)
            if not uid.isdigit() or not isinstance(ts, datetime):
                continue
            punch, status = getattr(att, 'punch', ''), getattr(att, 'status', '')
            registros.append({'id_number': int(uid), 'fecha_hora': ts.replace(microsecond=0),
                              'tipo': tipo_marca(punch), 'estado_crudo': f'punch={punch};status={status}'})
    finally:
        if conn is not None:
            try:
                conn.disconnect()
            except Exception:
                pass
    return registros


_FECHA = re.compile(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?')
_FECHA_DMY = re.compile(r'(\d{1,2})[-/](\d{1,2})[-/](\d{4})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?')


def leer_archivo(contenido):
    """Archivo exportado del reloj. Formato típico ZKTeco attlog: ID<TAB>AAAA-MM-DD HH:MM:SS<TAB>verif<TAB>punch...
    También acepta CSV con columnas ID y fecha/hora (dd/mm/aaaa o aaaa-mm-dd)."""
    texto = contenido.decode('utf-8-sig', errors='ignore') if isinstance(contenido, bytes) else str(contenido)
    registros = []
    for linea in texto.splitlines():
        partes = [p.strip() for p in re.split(r'[\t;,]', linea) if p.strip()]
        if len(partes) < 2 or not partes[0].isdigit():
            continue
        resto = ' '.join(partes[1:])
        m = _FECHA.search(resto)
        if m:
            y, mo, d, h, mi, s = m.groups()
        else:
            m = _FECHA_DMY.search(resto)
            if not m:
                continue
            d, mo, y, h, mi, s = m.groups()
        try:
            fh = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0))
        except ValueError:
            continue
        # attlog: [id, fecha hora, verificación, punch, ...] → el punch va dos columnas después de la hora
        hora = f'{h}:{mi}'
        j = next((i for i, p in enumerate(partes) if i and hora in p), 1)
        punch = partes[j + 2] if len(partes) > j + 2 else ''
        registros.append({'id_number': int(partes[0]), 'fecha_hora': fh, 'tipo': tipo_marca(punch),
                          'estado_crudo': f'archivo;punch={punch}'})
    return registros


def guardar(dispositivo, registros, fuente, usuario=''):
    """Guarda sin duplicar (dispositivo + número + fecha_hora) y deja la bitácora."""
    codigos = mapa_codigos()
    validos = [r for r in registros if r['id_number'] > 1]   # 1 = usuario técnico (root) del reloj
    if validos:
        desde = min(r['fecha_hora'] for r in validos)
        hasta = max(r['fecha_hora'] for r in validos)
        existentes = set(MarcacionReloj.objects.filter(
            dispositivo=dispositivo, fecha_hora__range=(desde, hasta)).values_list('id_number', 'fecha_hora'))
    else:
        desde = hasta = None
        existentes = set()
    nuevos, vistos, sin_contrato = [], set(), set()
    for r in validos:
        k = (r['id_number'], r['fecha_hora'])
        if k in existentes or k in vistos:
            continue
        vistos.add(k)
        iden = codigos.get(r['id_number'])
        if iden is None:
            sin_contrato.add(r['id_number'])
        nuevos.append(MarcacionReloj(dispositivo=dispositivo, id_number=r['id_number'], iden_contrato=iden,
                                     fecha=r['fecha_hora'].date(), fecha_hora=r['fecha_hora'], tipo=r['tipo'],
                                     estado_crudo=r['estado_crudo'][:40], fuente=fuente))
    MarcacionReloj.objects.bulk_create(nuevos, batch_size=1000, ignore_conflicts=True)
    # Marcaciones viejas que quedaron sin contrato: reintentar el cruce (p. ej. se grabó el código en Zeus después)
    for mc in MarcacionReloj.objects.filter(dispositivo=dispositivo, iden_contrato__isnull=True) \
            .values_list('id_number', flat=True).distinct():
        if mc in codigos:
            MarcacionReloj.objects.filter(dispositivo=dispositivo, id_number=mc, iden_contrato__isnull=True) \
                .update(iden_contrato=codigos[mc])
    log = SincronizacionReloj.objects.create(
        dispositivo=dispositivo, fuente=fuente, leidos=len(validos), nuevos=len(nuevos),
        duplicados=len(validos) - len(nuevos), sin_contrato=len(sin_contrato),
        desde=desde.date() if desde else None, hasta=hasta.date() if hasta else None,
        estado='OK', usuario=usuario[:150],
        detalle=(f'Números del reloj sin contrato en Zeus: {", ".join(map(str, sorted(sin_contrato)))}'
                 if sin_contrato else ''))
    return log


def sincronizar(usuario='', dispositivos=None):
    """Lee cada reloj y guarda lo nuevo. Un reloj que no responde no detiene al otro."""
    resultados = []
    for clave in dispositivos or DISPOSITIVOS:
        cfg = DISPOSITIVOS[clave]
        try:
            log = guardar(clave, leer_reloj(cfg['ip']), 'ZK_4370', usuario)
        except Exception as e:
            log = SincronizacionReloj.objects.create(dispositivo=clave, fuente='ZK_4370', estado='ERROR',
                                                     detalle=f'{type(e).__name__}: {e}'[:2000], usuario=usuario[:150])
        resultados.append(log)
    return resultados


def serializar_log(log):
    return {
        'dispositivo': log.dispositivo, 'nombre': DISPOSITIVOS.get(log.dispositivo, {}).get('nombre', log.dispositivo),
        'fuente': log.fuente, 'fecha': log.fecha.strftime('%Y-%m-%d %H:%M') if log.fecha else None,
        'leidos': log.leidos, 'nuevos': log.nuevos, 'duplicados': log.duplicados, 'sin_contrato': log.sin_contrato,
        'desde': log.desde.isoformat() if log.desde else None, 'hasta': log.hasta.isoformat() if log.hasta else None,
        'estado': log.estado, 'detalle': log.detalle, 'usuario': log.usuario,
    }
