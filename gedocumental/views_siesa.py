"""
Generación de PDFs de resultados a partir del servidor de reportes SIESA.

Reemplaza el flujo anterior (Antares/Lumier) que leía XMLs de datosipsndx.

URL SIESA:
  http://192.168.1.209:8091/ZeusSalud/Reportes/CLIENTE//html/reporte_paraclinicoFormato.php
  ?formato=02&estudio={estudio}&id={id}&ImprimirImagenes=0

Endpoints:
  GET /api/v2/gedocumental/generar-pdf-siesa/?estudio=117&id=1219
      Genera y registra el PDF de un estudio individual.

  GET /api/v2/gedocumental/generar-pdfs-siesa/?fecha_inicio=2026-06-02&fecha_fin=2026-06-02
      Procesa en lote todos los estudios de imágenes de un rango de fechas.
"""

import base64
import html as html_lib
import hashlib
import os
import re
import shutil
import stat
from datetime import datetime, timedelta

import subprocess
import tempfile
import threading
import requests
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.db import connections
from django.views.decorators.http import require_GET
from rest_framework.decorators import api_view

from gedocumental.models import ArchivoFacturacion


class SinLecturaError(Exception):
    """El reporte de SIESA existe pero no tiene lectura dictada aún."""


def _destablar_lectura(html: str) -> str:
    """
    Reemplaza la tabla externa de LECTURA (única con <tr></tr> vacío inicial)
    por un <div>, y convierte la tabla interna (label + contenido) a divs.
    Esto permite que wkhtmltopdf corte el contenido entre páginas sin dejar
    un espacio vacío en la primera hoja.
    """
    outer_open_re = re.compile(
        r'<table\b[^>]+border=["\']1["\'][^>]+>\s*<tr></tr>\s*<tr>\s*'
        r'<td\b[^>]+border:solid[^>]*>',
        re.DOTALL | re.IGNORECASE,
    )
    m = outer_open_re.search(html)
    if not m:
        return html

    after_open = m.end()

    # Buscar el cierre de la tabla externa contando profundidad
    depth = 0
    pos = after_open
    outer_close_start = None
    while pos < len(html):
        next_open  = html.lower().find('<table',  pos)
        next_close = html.lower().find('</table>', pos)
        if next_open != -1 and (next_close == -1 or next_open < next_close):
            depth += 1
            pos = next_open + 1
        elif next_close != -1:
            if depth == 0:
                outer_close_start = next_close
                break
            depth -= 1
            pos = next_close + 1
        else:
            break

    if outer_close_start is None:
        return html

    outer_close_end = outer_close_start + len('</table>')

    # Extraer contenido interior (quitar el </td></tr> previo al </table> externo)
    inner = html[after_open:outer_close_start]
    inner = re.sub(r'\s*</td>\s*</tr>\s*$', '', inner.rstrip(), flags=re.IGNORECASE)

    # Convertir tabla interna (LECTURA label + párrafo) a divs
    inner = re.sub(r'<table\b[^>]*>', '<div style="width:100%;">', inner, flags=re.IGNORECASE)
    inner = re.sub(r'</table>', '</div>', inner, flags=re.IGNORECASE)
    inner = re.sub(r'<tr\b[^>]*>', '<div>', inner, flags=re.IGNORECASE)
    inner = re.sub(r'</tr>', '</div>', inner, flags=re.IGNORECASE)
    inner = re.sub(r'<td\b([^>]*)>', r'<div\1>', inner, flags=re.IGNORECASE)
    inner = re.sub(r'</td>', '</div>', inner, flags=re.IGNORECASE)

    replacement = (
        '<div style="border:1px solid #CECECE;margin:2px 0;padding:2px;">'
        + inner
        + '</div>'
    )
    return html[:m.start()] + replacement + html[outer_close_end:]

# ---------------------------------------------------------------------------
# Tablas de la lectura pegadas desde Word (doppler venoso)
# ---------------------------------------------------------------------------
# El radiólogo pega en SIESA una tabla de Word (Estructura | Diámetro | Dilatación | Incompetencia | Valsalva |
# Tromboflebitis) y SIESA la guarda como texto, una celda por renglón:
#     Estructura / Diámetro / ... / Tromboflebitis / Unión safeno femoral / (vacío) / 3.8 mm / (vacío) / Negativa ...
# El PDF salía con una celda por línea. Aquí se vuelve a armar la tabla: el encabezado son los renglones seguidos
# desde "Estructura" (el último ya es el nombre de la primera fila) y cada fila es el nombre + un valor por columna.
# Si algo no cuadra, el texto se deja como está.

_SALTO_LINEA = re.compile(r'<br\s*/?>[ \t]*\r?\n?|</p\s*>\s*|</div\s*>\s*|\r?\n', re.IGNORECASE)
_MAX_CELDA = 45   # una celda de la tabla es corta; un renglón más largo es texto del informe


def _texto_linea(fragmento: str) -> str:
    t = html_lib.unescape(re.sub(r'<[^>]+>', ' ', fragmento)).replace('\xa0', ' ')
    return re.sub(r'\s+', ' ', t).strip()


def _lineas_html(html: str) -> list:
    """[(inicio, fin_con_salto, texto)] de cada renglón del HTML (separados por <br>, </p>, </div> o salto)."""
    lineas, pos = [], 0
    for m in _SALTO_LINEA.finditer(html):
        lineas.append((pos, m.end(), _texto_linea(html[pos:m.start()])))
        pos = m.end()
    lineas.append((pos, len(html), _texto_linea(html[pos:])))
    return lineas


def _leer_tabla(lineas: list, i: int):
    """Tabla que empieza en lineas[i] ('Estructura'): (encabezado, filas, índice de la última línea usada) o None."""
    n = len(lineas)
    corrida = []
    j = i
    while j < n and lineas[j][2]:
        corrida.append(lineas[j][2])
        j += 1
    if len(corrida) < 4 or any(len(c) > _MAX_CELDA for c in corrida):
        return None
    encabezado, nombre = corrida[:-1], corrida[-1]
    columnas = len(encabezado)
    filas, fila, ultima = [], [nombre], j - 1
    while j < n:
        texto = lineas[j][2]
        if not texto:
            j += 1
            continue
        if len(fila) < columnas:                    # falta valor en la fila actual
            if len(texto) > _MAX_CELDA:
                return None
            fila.append(texto)
            ultima = j
            j += 1
            continue
        # Fila completa: sigue otra fila solo si el nombre viene pegado (sin renglón vacío) y es corto
        filas.append(fila)
        if lineas[j - 1][2] and len(texto) <= _MAX_CELDA:
            fila, ultima = [texto], j
            j += 1
            continue
        fila = None
        break
    if fila is not None:
        if len(fila) != columnas:
            return None
        filas.append(fila)
    if len(filas) < 2:
        return None
    return encabezado, filas, ultima


# Doppler arterial: DERECHA / IZQUIERDA / Velocidad / Cm/seg / Onda / Velocidad / Onda, luego cada arteria con
# velocidad y onda de cada lado, todo seguido (sin renglones vacíos).
_VALOR_VELOCIDAD = re.compile(r'^(?:\d+(?:[.,]\d+)?(?:\s*cm\s*/?\s*s(?:eg)?)?|-+|n/?a|no\s+valorable)$', re.IGNORECASE)


def _es_nombre(texto: str) -> bool:
    return 0 < len(texto) <= _MAX_CELDA and re.search(r'[A-Za-zÁÉÍÓÚáéíóúÑñ]', texto) and not _VALOR_VELOCIDAD.match(texto)


def _leer_tabla_arterial(lineas: list, i: int):
    """Tabla arterial que empieza en lineas[i] ('DERECHA'): (encabezado, filas, última línea) o None."""
    llenas = [(k, lineas[k][2]) for k in range(i + 1, len(lineas)) if lineas[k][2]]
    if not llenas or llenas[0][1].lower() != 'izquierda':
        return None

    def fila_en(p):
        if p + 4 >= len(llenas):
            return None
        nombre, v1, o1, v2, o2 = (llenas[p + d][1] for d in range(5))
        if (_es_nombre(nombre) and _VALOR_VELOCIDAD.match(v1) and _es_nombre(o1)
                and _VALOR_VELOCIDAD.match(v2) and _es_nombre(o2)):
            return [nombre, v1, o1, v2, o2]
        return None

    p = next((q for q in range(1, min(10, len(llenas))) if fila_en(q)), None)
    if p is None:
        return None
    filas = []
    while (fila := fila_en(p)) is not None:
        filas.append(fila)
        p += 5
    if len(filas) < 2:
        return None
    encabezado = ['Arteria', 'Velocidad (cm/seg)', 'Onda', 'Velocidad (cm/seg)', 'Onda']
    return encabezado, filas, llenas[p - 1][0]


def _tabla_html(encabezado, filas, grupos=None) -> str:
    celda = 'border:1px solid #999;padding:1px 6px;text-align:left;font-size:11px;font-family:Arial;'
    esc = html_lib.escape
    th = f'{celda}background:#EEE;font-weight:bold;'
    cab = ''
    if grupos:
        cab += '<tr>' + ''.join(f'<th colspan="{n}" style="{th}text-align:center;">{esc(t)}</th>' for t, n in grupos) + '</tr>'
    cab += '<tr>' + ''.join(f'<th style="{th}">{esc(c)}</th>' for c in encabezado) + '</tr>'
    cuerpo = ''.join(
        '<tr style="page-break-inside:avoid;">' + ''.join(f'<td style="{celda}">{esc(c)}</td>' for c in f) + '</tr>'
        for f in filas
    )
    return (f'<table style="border-collapse:collapse;margin:4px 0;">'
            f'<thead>{cab}</thead><tbody>{cuerpo}</tbody></table>')


def _insertar_tabla(html: str, inicio: int, fin: int, tabla: str) -> str:
    """
    Pone la tabla en lugar de html[inicio:fin]. La lectura de SIESA va dentro de <p style="white-space:pre-line">
    y una tabla no puede ir dentro de un <p>: el navegador lo cierra y el texto siguiente pierde los saltos de
    línea y la letra. Se cierra el <p> antes de la tabla y se abre otro igual después.
    """
    parrafo = None
    for m in re.finditer(r'<p\b[^>]*>', html[:inicio], re.IGNORECASE):
        parrafo = m
    if parrafo and html.lower().rfind('</p', 0, inicio) < parrafo.start():
        return html[:inicio] + '</p>' + tabla + parrafo.group(0) + html[fin:]
    return html[:inicio] + tabla + html[fin:]


def _rearmar_tablas_lectura(html: str) -> str:
    """
    Vuelve a armar como tabla los bloques que SIESA guarda una celda por renglón: 'Estructura | Diámetro | ...'
    (doppler venoso) y 'DERECHA | IZQUIERDA | Velocidad | Onda' (doppler arterial).
    """
    if not re.search(r'Estructura|DERECHA', html, re.IGNORECASE):
        return html
    for _ in range(10):                             # puede haber una tabla por miembro
        lineas = _lineas_html(html)
        hecho = False
        for i, (inicio, _fin, texto) in enumerate(lineas):
            clave = texto.lower()
            if clave == 'estructura':
                tabla, grupos = _leer_tabla(lineas, i), None
            elif clave == 'derecha':
                tabla, grupos = _leer_tabla_arterial(lineas, i), [('', 1), ('DERECHA', 2), ('IZQUIERDA', 2)]
            else:
                continue
            if not tabla:
                continue
            encabezado, filas, ultima = tabla
            html = _insertar_tabla(html, inicio, lineas[ultima][1], _tabla_html(encabezado, filas, grupos))
            hecho = True
            break
        if not hecho:
            break
    return html


SIESA_REPORT_URL = (
    "http://192.168.1.209:8091/ZeusSalud/Reportes/CLIENTE//html/"
    "reporte_paraclinicoFormato.php"
)
SIESA_LOGIN_BASE = "http://192.168.1.209:8091/ZeusSalud/ips/App/controlador/login/"
SIESA_LOGIN_URL  = SIESA_LOGIN_BASE + "login.php"
SIESA_ROOT_URL        = "http://192.168.1.209:8091/ZeusSalud/"
SIESA_CTRL_ACCESO_URL = "http://192.168.1.209:8091/ZeusSalud/ips/ctrl_acceso_2.php"
SIESA_SEDE_ID         = 2   # SEDE 01
SIESA_SEDE_NOMBRE     = "SEDE 01"

_siesa_session_cache: requests.Session | None = None

SIESA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Referer": "http://192.168.1.209:8091/ZeusSalud/ips/iniciando.php",
    "Origin":  "http://192.168.1.209:8091",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SIESA_APP_URL = "http://192.168.1.209:8091/ZeusSalud/ips/iniciando.php"


def _siesa_login() -> requests.Session:
    """Crea una sesión autenticada en ZeusSalud (tres pasos)."""
    session = requests.Session()
    session.headers.update(SIESA_HEADERS)

    usuario   = getattr(settings, "SIESA_USUARIO",    "")
    clave     = getattr(settings, "SIESA_CLAVE",      "")
    clave_md5 = hashlib.md5(clave.encode()).hexdigest()

    bd_servidor = getattr(settings, "SIESA_BD_SERVIDOR", "NEUROBACK")
    bd_nombre   = getattr(settings, "SIESA_BD_NOMBRE",   "ZeusSalud_Neuro")
    bd_usuario  = getattr(settings, "SIESA_BD_USUARIO",  "")
    bd_password = getattr(settings, "SIESA_BD_PASSWORD", "")

    # Paso 0a: visitar el root de ZeusSalud — puede establecer ASP.NET_SessionId
    session.get(SIESA_ROOT_URL, timeout=15)
    # Paso 0b: visitar iniciando.php para establecer PHPSESSID
    session.get(SIESA_APP_URL, timeout=15)

    # Paso 1: login con credenciales del usuario — responde con lista de sedes
    session.post(
        SIESA_LOGIN_URL,
        data={
            "operacion":       "Login",
            "BaseDato":        bd_nombre,
            "ServidorBD":      bd_servidor,
            "UsuarioBD":       bd_usuario,
            "PasswordBD":      bd_password,
            "NombreUsuario":   usuario,
            "PasswordUsuario": clave_md5,
        },
        timeout=60,
    )

    # Paso 2: seleccionar sede/punto de atención
    session.post(
        SIESA_LOGIN_URL,
        data={
            "operacion":           "SetSedePuntoAtencion",
            "IdPuntoAtencion":     SIESA_SEDE_ID,
            "NombrePuntoAtencion": SIESA_SEDE_NOMBRE,
            "IdSede":              SIESA_SEDE_ID,
        },
        timeout=30,
    )

    # Paso 3: ctrl_acceso_2.php — inicializa $_SESSION del IPS con datos completos de la clínica
    session.post(
        SIESA_CTRL_ACCESO_URL,
        data={
            "id_sede": "", "hostname": "SERVER", "existeCliente": "N",
            "manejaBdCentral": "N", "software_name": "ZeusSalud", "conexion": "0",
            "bd_0": bd_nombre, "servidor_0": bd_servidor,
            "usuario_0": bd_usuario, "password_0": bd_password,
            "file_bd_0": "", "file_servidor_0": "", "file_usuario_0": "", "file_password_0": "",
            "default_0": "1", "usuario": usuario, "password": clave,
        },
        timeout=30,
    )

    return session


def _get_siesa_session() -> requests.Session:
    """Devuelve la sesión activa o crea una nueva si no existe."""
    global _siesa_session_cache
    if _siesa_session_cache is None:
        _siesa_session_cache = _siesa_login()
    return _siesa_session_cache


def _ids_con_lectura(estudio: int) -> list:
    """
    sis_deta.id de los procedimientos de imagen de la admisión que tienen su propia lectura en SIESA
    (detalleshc.idSisDetaTemp). El reporte de SIESA imprime solo la lectura del id que recibe: una admisión
    con doppler venoso (882317) y arterial (882308) tiene dos lecturas y antes solo se imprimía la de
    MIN(sd.id). Los renglones sin lectura propia (ej. reconstrucción 3D 879910) no se imprimen.
    """
    with connections["zeussalud"].cursor() as cursor:
        cursor.execute(
            """
            SELECT sd.id
            FROM sis_deta sd
            WHERE sd.estudio = %s
              AND LEFT(sd.cups, 2) IN ('87', '88', '92')
              AND ISNULL(sd.ItemRevertido, 0) = 0
              AND EXISTS (SELECT 1 FROM detalleshc dh WHERE dh.idSisDetaTemp = sd.id)
            ORDER BY sd.id
            """,
            [estudio],
        )
        return [int(row[0]) for row in cursor.fetchall()]


def _unir_pdfs(partes: list) -> bytes:
    import io
    from PyPDF2 import PdfReader, PdfWriter
    escritor = PdfWriter()
    for parte in partes:
        for pagina in PdfReader(io.BytesIO(parte)).pages:
            escritor.add_page(pagina)
    salida = io.BytesIO()
    escritor.write(salida)
    return salida.getvalue()


def _fetch_pdf_siesa(estudio: int, id_admision: int) -> bytes:
    """
    PDF del RESULTADO de imagen: un informe de SIESA por cada procedimiento con lectura propia, unidos en un
    solo PDF (en el orden de sis_deta). Si la admisión no tiene lecturas ligadas, el informe de id_admision.
    Si alguna lectura aún no está dictada (SinLecturaError) no se genera nada: se espera a que estén todas,
    porque un RESULTADO ya guardado no se reemplaza.
    """
    try:
        ids = _ids_con_lectura(estudio)
    except Exception:
        ids = []
    if len(ids) <= 1:
        return _fetch_pdf_siesa_item(estudio, ids[0] if ids else id_admision)
    return _unir_pdfs([_fetch_pdf_siesa_item(estudio, i) for i in ids])


def _fetch_pdf_siesa_item(estudio: int, id_admision: int) -> bytes:
    """
    Descarga el reporte de SIESA de un procedimiento (id = sis_deta.id) como PDF pasando la cookie de sesión
    directamente a wkhtmltopdf — idéntico al navegador con sesión activa.
    Si la sesión expira (500), re-autentica y reintenta.
    """
    def _do_fetch(session: requests.Session) -> bytes:
        url = (
            f"{SIESA_REPORT_URL}"
            f"?formato=02&estudio={estudio}&id={id_admision}&ImprimirImagenes=0"
        )
        # El contenido del reporte es PHP-estático — no requiere JS
        resp = session.get(url, timeout=30)
        # SIESA devuelve ISO-8859-1; decodificar correctamente antes de escribir UTF-8
        html = resp.content.decode(resp.encoding or 'iso-8859-1', errors='replace')
        # Si el informe no tiene lectura dictada, no generar PDF
        # Quitar etiquetas HTML, convertir entidades (&nbsp; etc.) y buscar letra real
        html_texto = html_lib.unescape(re.sub(r'<[^>]+>', ' ', html))
        if not re.search(r'ATENDIDO POR:\s{0,20}[A-Za-záéíóúÁÉÍÓÚñÑ]', html_texto, re.IGNORECASE):
            raise SinLecturaError("El informe aún no tiene lectura dictada en SIESA.")
        # Actualizar declaración charset para que wkhtmltopdf lea el archivo como UTF-8
        html = re.sub(
            r'<meta[^>]+charset=["\']?[a-zA-Z0-9_-]+["\']?[^>]*/?>',
            '<meta charset="UTF-8">',
            html, count=1, flags=re.IGNORECASE
        )

        # Convertir tablas de LECTURA a divs para permitir saltos de página
        html = _destablar_lectura(html)
        # Tablas de Word que SIESA guarda una celda por renglón (doppler venoso): se vuelven a armar. Va después
        # de _destablar_lectura, que convierte en div todas las tablas de la lectura.
        try:
            html = _rearmar_tablas_lectura(html)
        except Exception:
            pass

        # Anclar URLs relativas al servidor SIESA
        html = html.replace(
            "</head>",
            '<base href="http://192.168.1.209:8091/ZeusSalud/">\n</head>',
            1,
        )

        # Inyectar logo de la clínica (el archivo en SIESA retorna 404)
        logo_path = "/app/siesa_logo.jpeg"
        if os.path.exists(logo_path):
            with open(logo_path, "rb") as lf:
                logo_b64 = base64.b64encode(lf.read()).decode()
            logo_tag = (
                f'<img src="data:image/jpeg;base64,{logo_b64}" '
                f'style="max-height:70px;max-width:130px;">'
            )
            html = re.sub(
                r'<img[^>]+PuntosDeAtencion[^>]*/?>',
                logo_tag,
                html,
                flags=re.IGNORECASE,
            )

        # Reemplazar nombre de sede
        html = html.replace("SEDE 01", "NEUROELECTRODIAGNOSTICO SH DEL LLANO S.A.S")

        tmp_html_path = None
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".html", delete=False, mode="w", encoding="utf-8"
            ) as tmp_html:
                tmp_html.write(html)
                tmp_html_path = tmp_html.name

            cmd = ["wkhtmltopdf", "--encoding", "UTF-8"]
            css_path = "/app/siesa_printable.css"
            if os.path.exists(css_path):
                cmd += ["--user-style-sheet", css_path]
            cmd += ["--quiet", tmp_html_path, tmp_path]
            result = subprocess.run(cmd, capture_output=True, timeout=90)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.decode(errors="replace"))
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            for p in (tmp_html_path, tmp_path):
                if p and os.path.exists(p):
                    os.remove(p)

    session = _get_siesa_session()
    try:
        return _do_fetch(session)
    except SinLecturaError:
        raise
    except Exception:
        global _siesa_session_cache
        _siesa_session_cache = None
        session = _get_siesa_session()
        return _do_fetch(session)


def _guardar_pdf(estudio: int, pdf_bytes: bytes) -> str:
    """Guarda el PDF en media y devuelve la ruta relativa."""
    carpeta = os.path.join(
        settings.MEDIA_ROOT, "gdocumental", "archivosFacturacion", str(estudio)
    )
    os.makedirs(carpeta, exist_ok=True)
    os.chmod(carpeta, stat.S_IRWXU | stat.S_IRWXG | stat.S_IRWXO)

    nombre = f"{estudio}R.pdf"
    ruta_absoluta = os.path.join(carpeta, nombre)
    with open(ruta_absoluta, "wb") as f:
        f.write(pdf_bytes)

    ruta_relativa = os.path.join(
        "gdocumental", "archivosFacturacion", str(estudio), nombre
    )
    return ruta_relativa, ruta_absoluta, nombre


def _copiar_a_examenes(ruta_absoluta: str, nombre: str) -> None:
    """Copia el PDF al directorio del portal de resultados (/media/disco1/examenes/)."""
    destino_dir = "/media/disco1/examenes"
    os.makedirs(destino_dir, exist_ok=True)
    shutil.copy2(ruta_absoluta, os.path.join(destino_dir, nombre))


def _ya_existe_resultado(estudio: int) -> bool:
    """Devuelve True si ya hay un archivo RESULTADO para este estudio."""
    return ArchivoFacturacion.objects.filter(
        Admision_id=estudio, Tipo="RESULTADO"
    ).exists()


def _registrar_en_bd(estudio: int, nombre: str, ruta_relativa: str):
    """
    Registra el PDF generado por el sistema en la tabla archivos.
    - Si ya existe el registro del sistema ({estudio}R.pdf), solo actualiza el archivo: NO toca la fecha de
      creación (si no, el resultado vuelve a entrar en la ventana de regeneración y se regenera sin fin) ni
      la aprobación de Cuentas Médicas ni el renombrado (Radicado).
    - Nunca reemplaza un RESULTADO con otro nombre (subido por una persona o importado de la carpeta de
      exámenes): en ese caso crea su propio registro.
    """
    archivo = (ArchivoFacturacion.objects
               .filter(Admision_id=estudio, Tipo="RESULTADO", NombreArchivo=nombre).order_by("IdArchivo").first())
    if archivo is None:
        ArchivoFacturacion.objects.create(
            Admision_id=estudio, Tipo="RESULTADO", NombreArchivo=nombre, RutaArchivo=ruta_relativa,
            NumeroAdmision=str(estudio), FechaCreacionArchivo=datetime.now(), FechaCreacionAntares=datetime.now(),
            RevisionPrimera=False, RevisionSegunda=False, RevisionTercera=False, Radicado=False,
        )
        return
    archivo.RutaArchivo = ruta_relativa
    archivo.FechaCreacionAntares = datetime.now()
    archivo.save(update_fields=["RutaArchivo", "FechaCreacionAntares"])


def _estudios_por_fecha(fecha_inicio: str, fecha_fin: str):
    """
    Devuelve lista de (con_estudio, siesa_id) donde siesa_id = sis_deta.id,
    que es el parámetro 'id' que requiere el URL de reporte de SIESA.
    id_sede=3 → SEDE 02 (TAC, Resonancia, RX, Mamografía, PET/CT)
    id_sede=2 → SEDE 01 (Ecografías y otros procedimientos imagen)
    """
    with connections["zeussalud"].cursor() as cursor:
        cursor.execute(
            """
            SELECT sm.con_estudio, MIN(sd.id) AS siesa_id
            FROM sis_maes sm
            JOIN sis_deta sd ON sd.estudio = sm.con_estudio
            WHERE CAST(sm.fecha_ing AS DATE) BETWEEN %s AND %s
              AND sm.id_sede IN (2, 3)
              AND ISNULL(sm.estado, '') <> 'N'   -- abiertas (A) y cerradas/facturadas (C); solo se excluyen anuladas
              AND LEFT(sd.cups, 2) IN ('87', '88', '92')
            GROUP BY sm.con_estudio
            ORDER BY sm.con_estudio
            """,
            [fecha_inicio, fecha_fin],
        )
        return cursor.fetchall()


# ---------------------------------------------------------------------------
# Vistas
# ---------------------------------------------------------------------------

@api_view(["GET"])
def generar_pdf_siesa(request):
    """
    Genera el PDF de un estudio individual desde SIESA.

    Query params:
      - estudio: número de estudio (con_estudio en Zeus)
      - id:      autoid de la admisión en Zeus
      - force:   1 para regenerar aunque ya exista (opcional)
    """
    estudio_str = request.GET.get("estudio")
    id_str = request.GET.get("id")
    force = request.GET.get("force", "0") == "1"

    if not estudio_str or not id_str:
        return JsonResponse(
            {"success": False, "detail": "Se requieren los parámetros 'estudio' e 'id'."},
            status=400,
        )

    try:
        estudio = int(estudio_str)
        id_admision = int(id_str)
    except ValueError:
        return JsonResponse(
            {"success": False, "detail": "Los parámetros deben ser numéricos."},
            status=400,
        )

    puede, motivo = _puede_generar_resultado(estudio, force)
    if not puede:
        return JsonResponse(
            {"success": True, "detail": f"Estudio {estudio}: {motivo}; no se generó.", "regenerado": False},
            status=200,
        )

    try:
        pdf_bytes = _fetch_pdf_siesa(estudio, id_admision)
    except Exception as e:
        return JsonResponse(
            {"success": False, "detail": f"Error al obtener/generar el PDF de SIESA: {e}"},
            status=502,
        )

    ruta_relativa, ruta_absoluta, nombre = _guardar_pdf(estudio, pdf_bytes)
    _registrar_en_bd(estudio, nombre, ruta_relativa)
    _copiar_a_examenes(ruta_absoluta, nombre)

    return JsonResponse(
        {
            "success": True,
            "detail": f"PDF del estudio {estudio} generado correctamente.",
            "archivo": nombre,
            "ruta": ruta_relativa,
            "regenerado": force,
        },
        status=201,
    )


@api_view(["GET"])
def debug_siesa_login(request):
    """
    Diagnóstico exhaustivo: prueba el flujo de login de SIESA paso a paso
    buscando en qué URL se establece el ASP.NET_SessionId.

    GET /api/v2/gedocumental/debug-siesa/?estudio=3039&id=7506
    """
    import hashlib as _hashlib
    import re as _re

    usuario     = getattr(settings, "SIESA_USUARIO",    "NO_CONFIGURADO")
    clave       = getattr(settings, "SIESA_CLAVE",      "")
    bd_usuario  = getattr(settings, "SIESA_BD_USUARIO",  "NO_CONFIGURADO")
    bd_password = getattr(settings, "SIESA_BD_PASSWORD", "")
    bd_servidor = getattr(settings, "SIESA_BD_SERVIDOR", "NEUROBACK")
    bd_nombre   = getattr(settings, "SIESA_BD_NOMBRE",   "ZeusSalud_Neuro")
    clave_md5   = _hashlib.md5(clave.encode()).hexdigest()

    estudio  = request.GET.get("estudio", "3039")
    id_param = request.GET.get("id", "7506")
    log = []

    def _step(label, fn):
        try:
            r = fn()
            cookies_now = dict(session.cookies)
            entry = {
                "paso": label,
                "status": r.status_code,
                "cookies_despues": cookies_now,
                "set_cookie_header": r.headers.get("Set-Cookie", ""),
                "tiene_aspnet": "ASP.NET_SessionId" in cookies_now,
            }
            if label in ("root", "iniciando"):
                entry["body_inicio"] = r.text[:800]
            else:
                entry["body"] = r.text[:400]
            return entry
        except Exception as e:
            return {"paso": label, "error": str(e)}

    session = requests.Session()
    session.headers.update(SIESA_HEADERS)

    # Paso 0: Root de ZeusSalud
    log.append(_step("root", lambda: session.get(SIESA_ROOT_URL, timeout=15)))

    # Paso 1: iniciando.php
    log.append(_step("iniciando", lambda: session.get(SIESA_APP_URL, timeout=15)))

    # Buscar en el HTML de iniciando.php URLs que puedan ser ASP.NET
    iniciando_html = log[-1].get("body_inicio", "")
    urls_encontradas = list(set(_re.findall(
        r'(?:src|href|action)\s*=\s*["\']([^"\']+\.(?:aspx|axd|ashx)[^"\']*)["\']',
        iniciando_html, _re.IGNORECASE
    )))

    # Paso 2: Login
    log.append(_step("login", lambda: session.post(SIESA_LOGIN_URL, data={
        "operacion": "Login", "BaseDato": bd_nombre, "ServidorBD": bd_servidor,
        "UsuarioBD": bd_usuario, "PasswordBD": bd_password,
        "NombreUsuario": usuario, "PasswordUsuario": clave_md5,
    }, timeout=30)))

    # Paso 3: Sede
    log.append(_step("sede", lambda: session.post(SIESA_LOGIN_URL, data={
        "operacion": "SetSedePuntoAtencion",
        "IdPuntoAtencion": SIESA_SEDE_ID,
        "NombrePuntoAtencion": SIESA_SEDE_NOMBRE,
        "IdSede": SIESA_SEDE_ID,
    }, timeout=15)))

    # Paso 4: ctrl_acceso_2.php — igual que producción
    log.append(_step("ctrl_acceso", lambda: session.post(SIESA_CTRL_ACCESO_URL, data={
        "id_sede": "", "hostname": "SERVER", "existeCliente": "N",
        "manejaBdCentral": "N", "software_name": "ZeusSalud", "conexion": "0",
        "bd_0": bd_nombre, "servidor_0": bd_servidor,
        "usuario_0": bd_usuario, "password_0": bd_password,
        "file_bd_0": "", "file_servidor_0": "", "file_usuario_0": "", "file_password_0": "",
        "default_0": "1", "usuario": usuario, "password": clave,
    }, timeout=30)))

    # Paso 5: Reporte — verifica si hay datos del paciente
    cookies_finales = dict(session.cookies)
    try:
        r5 = session.get(SIESA_REPORT_URL, params={
            "formato": "02", "estudio": estudio, "id": id_param, "ImprimirImagenes": "0",
        }, timeout=30)
        html = r5.text
        datos = _re.findall(r'<td[^>]*>([^<]{5,})</td>', html)[:20]
        log.append({
            "paso": "reporte",
            "status": r5.status_code,
            "content_length": len(html),
            "tiene_datos": len(datos) > 3,
            "muestra_celdas": datos[:10],
            "body_inicio": html[:600],
        })
    except Exception as e:
        log.append({"paso": "reporte", "error": str(e)})

    return JsonResponse({
        "config": {
            "usuario": usuario,
            "bd_usuario": bd_usuario,
            "bd_servidor": bd_servidor,
            "bd_nombre": bd_nombre,
        },
        "cookies_finales": cookies_finales,
        "aspnet_encontrado": "ASP.NET_SessionId" in cookies_finales,
        "urls_aspnet_en_iniciando": urls_encontradas,
        "pasos": log,
    })


@api_view(["GET"])
def generar_pdfs_siesa_lote(request):
    """
    Procesa en lote todos los estudios de imágenes de un rango de fechas.

    Query params:
      - fecha_inicio: YYYY-MM-DD
      - fecha_fin:    YYYY-MM-DD
      - force:        1 para regenerar aunque ya existan (opcional)
    """
    fecha_inicio = request.GET.get("fecha_inicio")
    fecha_fin = request.GET.get("fecha_fin")
    force = request.GET.get("force", "0") == "1"

    if not fecha_inicio or not fecha_fin:
        return JsonResponse(
            {"success": False, "detail": "Se requieren 'fecha_inicio' y 'fecha_fin'."},
            status=400,
        )

    try:
        estudios = _estudios_por_fecha(fecha_inicio, fecha_fin)
    except Exception as e:
        return JsonResponse(
            {"success": False, "detail": f"Error al consultar Zeus: {e}"},
            status=500,
        )

    resultados = {"generados": [], "omitidos": [], "errores": []}

    for con_estudio, autoid in estudios:
        # Nunca reemplaza un RESULTADO subido por una persona (ni con force)
        puede, _motivo = _puede_generar_resultado(con_estudio, force)
        if not puede:
            resultados["omitidos"].append(con_estudio)
            continue

        try:
            pdf_bytes = _fetch_pdf_siesa(con_estudio, autoid)
            ruta_relativa, ruta_absoluta, nombre = _guardar_pdf(con_estudio, pdf_bytes)
            _registrar_en_bd(con_estudio, nombre, ruta_relativa)
            _copiar_a_examenes(ruta_absoluta, nombre)
            resultados["generados"].append(con_estudio)
        except SinLecturaError:
            resultados["omitidos"].append(con_estudio)
        except Exception as e:
            resultados["errores"].append({"estudio": con_estudio, "error": str(e)})

    return JsonResponse(
        {
            "success": True,
            "total": len(estudios),
            "generados": len(resultados["generados"]),
            "omitidos": len(resultados["omitidos"]),
            "errores": len(resultados["errores"]),
            "detalle": resultados,
        },
        status=200,
    )


# ---------------------------------------------------------------------------
# Notas de Enfermería — Administración de Medicamentos (ufuncional = 12)
# ---------------------------------------------------------------------------
#
# Flujo SIESA:
#   1. POST FormularioFastReport.php  → devuelve form HTML con parámetros
#   2. POST c_informe_view.aspx       → genera el PDF en FastReport, devuelve HTML
#   3. GET  FastReport.Export.aspx?frxprint=pdf&frxreport={hash} → PDF bytes
#
# Endpoint:
#   GET /api/v2/gedocumental/generar-pdfs-enfermeria/?fecha_inicio=YYYY-MM-DD&fecha_fin=YYYY-MM-DD
# ---------------------------------------------------------------------------

SIESA_FORMULARIO_URL  = "http://192.168.1.209:8091/ZeusSalud/ips/App/controlador/General/FormularioFastReport.php"
SIESA_REPORT_VIEW_URL = "http://192.168.1.209:8091/ZeusSalud/Reportes/FastReport/Pages/c_informe_view.aspx"
SIESA_EXPORT_BASE_URL = "http://192.168.1.209:8091/ZeusSalud/Reportes/FastReport/Pages/"
# SIESA guarda el PDF del informe en la carpeta Temp de la instalación NeuroZeusSalud y el navegador lo
# descarga con Pdf.php?n=<nombre en base64>&p=<carpeta en base64>. La URL /ZeusSalud/Archivos/CLIENTE/Temp/
# apunta a otra carpeta física (ahí quedó una copia vieja del PDF).
SIESA_PDF_PHP_URL = "http://192.168.1.209:8091/ZeusSalud/ips/App/Vistas/General/Pdf.php"
SIESA_RUTA_CARPETA_CLIENTE = getattr(settings, "SIESA_RUTA_CARPETA_CLIENTE",
                                     "http://192.168.1.209:8091/ZeusSalud/Archivos/Cliente/")

# Lo que envía el navegador de SIESA al imprimir la historia clínica de una consulta (captura del
# 2026-10-22): con esto el PDF sale igual al que descargan las admisionistas.
PARAMS_HC_CONSULTA = {
    "ImprimirLog": 0, "ImpOdontograma": 1, "ImpEvoluciones": 1, "ImprimirOrdenamiento": 1,
    "OrdenesExternas": 0, "ImpNotasPacienteBitacora": 0, "ImpGraficas": 1, "ImpFormatos": 1,
    "ImpRegistroAdministracion": 1, "ImpNovedades": 0, "ImpRecomendaciones": 0, "ImpDescripcionesQX": 0,
    "ImpSignosVitales": 0, "ImprimirEpicrisisSinHC": 0, "ImpSolIncapacidades": 1,
}


def _ajustar_campos_pdf(form_fields: dict) -> dict:
    """
    Con la sesión del sistema SIESA devuelve rutapdf="Temp/" (relativa) y RutaCarpeta vacía, y entonces
    guarda el PDF en otra carpeta del servidor: Pdf.php nunca lo encuentra. El navegador recibe la ruta
    absoluta de la carpeta Temp de NeuroZeusSalud; se usa esa.
    """
    campos = dict(form_fields)
    rutapdf = (campos.get("rutapdf") or "").strip()
    if not re.match(r"^[A-Za-z]:\\", rutapdf):
        campos["rutapdf"] = SIESA_CARPETA_TEMP_PDF
    if not (campos.get("RutaCarpeta") or "").strip():
        campos["RutaCarpeta"] = SIESA_RUTA_CARPETA_CLIENTE
    return campos
SIESA_CARPETA_TEMP_PDF = getattr(settings, "SIESA_CARPETA_TEMP_PDF",
                                 "C:\\inetpub\\NeuroZeusSalud\\ZeusSalud/Archivos/Cliente/Temp/")


def _parse_hidden_inputs(html: str) -> dict:
    """Extrae todos los campos type=hidden de un bloque HTML de formulario."""
    fields = {}
    for m in re.finditer(r"<input[^>]+>", html, re.IGNORECASE):
        tag = m.group(0)
        if not re.search(r'type=["\']?hidden["\']?', tag, re.IGNORECASE):
            continue
        name  = re.search(r"name=[\"']([^\"']+)[\"']", tag)
        value = re.search(r"value=[\"']([^\"']*)[\"']", tag)
        if name:
            fields[name.group(1)] = value.group(1) if value else ""
    return fields


# Una sola generación a la vez: SIESA guarda el PDF con un nombre fijo por usuario (HCE10083.pdf)
_LOCK_PDF_SIESA = threading.Lock()


def _fetch_pdf_enfermeria(estudio: int, verificar: bool = True, imp_hc: int = 0, imp_notas: int = 1,
                          permitir_conversion: bool = True, params_extra: dict = None) -> bytes:
    """
    Descarga de SIESA el informe "HistoriaClinicaGeneral" de un estudio:
      - por defecto, la nota de enfermería (administración de medicamentos, ufuncional = 12);
      - con imp_hc=1, imp_notas=0, la historia clínica de la consulta (ver _fetch_pdf_consulta).

    Cada estudio usa una sesión de SIESA propia (no la compartida con los resultados de imágenes)
    para que SIESA no mezcle el estado de otra petición y devuelva el PDF de otro paciente.
    Con permitir_conversion=False (historias de consulta) solo se acepta el PDF original de SIESA:
    si no se obtiene, se lanza error y el estudio se reintenta en la próxima corrida.
    """
    session = _siesa_login()
    usuario_session = getattr(settings, "SIESA_USUARIO_SESSION", "")

    def _do_fetch_enfermeria(s: requests.Session) -> bytes:
        import time

        # Paso 1: obtener parámetros del formulario FastReport
        r1 = s.post(
            SIESA_FORMULARIO_URL,
            data={
                "estudio":              estudio,
                **(params_extra or {}),
                "ImpHC":                imp_hc,
                "ImpNotasEnfermeria":   imp_notas,
                "UsuarioSession":       usuario_session,
                "pdf":                  1,
                "generarNombreArchivo": 1,
                "reportName":           "HistoriaClinicaGeneral",
            },
            timeout=30,
        )
        r1.raise_for_status()
        payload_html = r1.json().get("payload", "")
        form_fields  = _ajustar_campos_pdf(_parse_hidden_inputs(payload_html))

        if not form_fields:
            raise Exception("No se obtuvieron campos del formulario FastReport")

        nombre_pdf = form_fields.get("nombreArchivoPdf")
        if not nombre_pdf:
            raise Exception("SIESA no devolvió el nombre del archivo PDF — el estudio puede no tener "
                            + ("historia clínica" if imp_hc else "nota de enfermería"))

        # Paso 2: POST a c_informe_view.aspx — genera el informe en el visor de FastReport
        pedido_en = datetime.now()
        r2 = s.post(SIESA_REPORT_VIEW_URL, data=form_fields, timeout=60)
        r2.raise_for_status()

        # Paso 3: el PDF original que genera SIESA, descargado por Pdf.php (igual que el navegador).
        # Puede tardar unos segundos en escribirse; se verifica que sea de este estudio.
        url_pdf_php = (f"{SIESA_PDF_PHP_URL}?n={base64.b64encode(nombre_pdf.encode()).decode()}"
                       f"&p={base64.b64encode(SIESA_CARPETA_TEMP_PDF.encode()).decode()}")
        ultimo_php = "sin respuesta"
        for espera in (3, 4, 5, 5, 6, 7):
            time.sleep(espera)
            try:
                r_php = s.get(url_pdf_php, timeout=60)
            except requests.RequestException as exc:
                ultimo_php = f"error {exc}"
                continue
            if not (r_php.status_code == 200 and r_php.content.startswith(b"%PDF")):
                ultimo_php = f"HTTP {r_php.status_code}, no es PDF ({len(r_php.content)} bytes)"
                continue
            impreso = _fecha_impresion_pdf(r_php.content)
            if impreso is not None and impreso < pedido_en - timedelta(minutes=2):
                # PDF viejo (aunque sea del mismo estudio): SIESA no escribió uno nuevo
                ultimo_php = f"un PDF anterior ({_estudio_del_pdf(r_php.content)})"
                continue
            if not verificar or _pdf_corresponde_al_estudio(r_php.content, estudio) is True:
                return r_php.content
            ultimo_php = f"PDF de otro documento ({_estudio_del_pdf(r_php.content)})"
        if not permitir_conversion:
            raise Exception(f"SIESA no entregó el PDF original del estudio {estudio}: Pdf.php devolvió "
                            f"{ultimo_php}. Se reintenta en la próxima corrida.")

        # Paso 3a (respaldo): exportar a PDF desde el visor (el informe recién generado de ESTE estudio).
        # SIESA ya no siempre escribe el PDF en Temp: ahí queda el último que se imprimió con
        # ese usuario (puede ser otro paciente).
        pdf_visor = _exportar_pdf_visor(s, r2.text, form_fields)
        if pdf_visor and (not verificar or _pdf_corresponde_al_estudio(pdf_visor, estudio) is not False):
            return pdf_visor
        # El exportador PDF de SIESA puede devolver archivos vacíos: se convierte el HTML del
        # visor (que sí trae la nota de este estudio) a PDF con wkhtmltopdf
        try:
            pdf_html = _pdf_desde_html_visor(s, r2.text, form_fields)
        except Exception:
            pdf_html = None
        if pdf_html and (not verificar or _pdf_corresponde_al_estudio(pdf_html, estudio) is not False):
            return pdf_html
        for url in _urls_exportacion_pdf(r2.text):
            try:
                r_exp = s.get(url, timeout=60)
            except requests.RequestException:
                continue
            if r_exp.status_code != 200 or not r_exp.content.startswith(b"%PDF"):
                continue
            if not verificar or _pdf_corresponde_al_estudio(r_exp.content, estudio) is not False:
                return r_exp.content

        # Paso 3b: descargar el PDF desde la carpeta Temp de SIESA.
        # c_informe_view.aspx escribe el PDF en ZeusSalud/Archivos/CLIENTE/Temp/ y puede tardar:
        # si se descarga antes de que termine, queda el PDF del estudio ANTERIOR (otro paciente).
        # Por eso se verifica que el PDF sea del estudio pedido y se reintenta.
        pdf_url = f"http://192.168.1.209:8091/ZeusSalud/Archivos/CLIENTE/Temp/{nombre_pdf}"
        ultimo_error = ""
        for intento in range(4):
            time.sleep(5 if intento == 0 else 4)
            r3 = s.get(pdf_url, timeout=30)
            r3.raise_for_status()
            if not r3.content.startswith(b"%PDF"):
                ultimo_error = (f"El archivo descargado no es un PDF. URL: {pdf_url}. "
                                f"Content-Type: {r3.headers.get('Content-Type', '?')}. Inicio: {r3.content[:200]}")
                continue
            if not verificar:
                return r3.content
            corresponde = _pdf_corresponde_al_estudio(r3.content, estudio)
            if corresponde is not False:      # True, o None si no se puede verificar (sin texto)
                return r3.content
            ultimo_error = (f"El PDF descargado de SIESA no corresponde al estudio {estudio} "
                            f"(trae otro paciente; posible PDF del estudio anterior)")
        raise Exception(ultimo_error)

    with _LOCK_PDF_SIESA:
        try:
            return _do_fetch_enfermeria(session)
        except Exception:
            return _do_fetch_enfermeria(_siesa_login())


def _campos_formulario_visor(html: str):
    """
    Campos del formulario del visor FastReport (WebForms) para hacer el postback de exportación
    y el nombre del botón de exportar. Devuelve (campos, nombre_select_export, nombre_boton).
    """
    def attr(tag, nombre):
        m = re.search(rf"""\b{nombre}\s*=\s*["']([^"']*)["']""", tag, re.IGNORECASE)
        return m.group(1) if m else None

    campos = {}
    for m in re.finditer(r"<input\b[^>]*>", html, re.IGNORECASE):
        tag = m.group(0)
        tipo = (attr(tag, "type") or "text").lower()
        nombre = attr(tag, "name")
        if nombre and tipo in ("hidden", "text"):
            campos[nombre] = (attr(tag, "value") or "").replace("&amp;", "&")

    select_export, boton = None, None
    for m in re.finditer(r"<select\b[^>]*>(.*?)</select>", html, re.IGNORECASE | re.DOTALL):
        tag_select = m.group(0)[:m.group(0).find(">") + 1]
        nombre = attr(tag_select, "name")
        if not nombre:
            continue
        opciones = re.findall(r"""<option\b[^>]*value=["']([^"']*)["']""", m.group(1), re.IGNORECASE)
        elegida = re.search(r"""<option\b[^>]*selected[^>]*value=["']([^"']*)["']""", m.group(1), re.IGNORECASE)
        campos[nombre] = elegida.group(1) if elegida else (opciones[0] if opciones else "")
        if select_export is None and "pdf" in [o.lower() for o in opciones]:
            select_export = nombre
            # El botón de exportar es el primer botón-imagen después del menú de formatos
            despues = html[m.end():]
            for mb in re.finditer(r"<input\b[^>]*>", despues, re.IGNORECASE):
                if (attr(mb.group(0), "type") or "").lower() in ("image", "submit") and attr(mb.group(0), "name"):
                    boton = attr(mb.group(0), "name")
                    break
    return campos, select_export, boton


def _exportar_pdf_visor(s: requests.Session, html: str, campos_informe: dict = None):
    """
    Exporta a PDF el informe que muestra el visor FastReport de SIESA haciendo el mismo postback
    que el botón "Exportar" con "Adobe Acrobat" elegido. Devuelve los bytes del PDF o None.
    """
    from urllib.parse import urljoin
    campos, select_export, boton = _campos_formulario_visor(html)
    if not select_export or not boton:
        return None
    m = re.search(r"""<form\b[^>]*action=["']([^"']*)["']""", html, re.IGNORECASE)
    accion = urljoin(SIESA_REPORT_VIEW_URL, m.group(1).replace("&amp;", "&")) if m else SIESA_REPORT_VIEW_URL
    # La página del visor vuelve a leer en cada postback los parámetros del informe (estudio,
    # rptName, conexión...): sin ellos SIESA responde 500 "Referencia a objeto no establecida"
    datos = dict(campos_informe or {})
    datos.update(campos)
    datos[select_export] = "pdf"
    datos["__EVENTTARGET"] = ""
    datos["__EVENTARGUMENT"] = ""
    datos[f"{boton}.x"] = "8"
    datos[f"{boton}.y"] = "8"
    try:
        # Sin seguir la redirección: la exportación puede borrarse tras la primera descarga
        r = s.post(accion, data=datos, timeout=90, headers={"Referer": accion}, allow_redirects=False)
    except requests.RequestException:
        return None
    if r.content.startswith(b"%PDF"):
        return r.content
    # SIESA redirige a FastReport.Export.aspx?ID=...: se prueba esa URL y la misma en Pages/
    # (donde responde el manejador de exportación del visor), en descarga y en línea
    for url in _urls_descarga_exportacion(r):
        try:
            r_pdf = s.get(url, timeout=60, headers={"Referer": accion})
        except requests.RequestException:
            continue
        if r_pdf.content.startswith(b"%PDF"):
            return r_pdf.content
    # Algunas versiones responden con la página y un enlace/script hacia FastReport.Export.aspx
    texto = r.text.replace("&amp;", "&")
    for mu in re.finditer(r"""(FastReport\.Export\.aspx\?[^"'\s<>]*frxexport[^"'\s<>]*)""", texto, re.IGNORECASE):
        try:
            r_pdf = s.get(urljoin(accion, mu.group(1)), timeout=60)
        except requests.RequestException:
            continue
        if r_pdf.content.startswith(b"%PDF"):
            return r_pdf.content
    return None


def _quitar_tabla_que_contiene(html: str, pos: int) -> str:
    """Quita la <table> más interna que contiene la posición dada (p. ej. la barra del visor)."""
    bajo = html.lower()
    inicio = bajo.rfind("<table", 0, pos)
    if inicio == -1:
        return html
    profundidad, i = 0, inicio + 1
    while True:
        abre = bajo.find("<table", i)
        cierra = bajo.find("</table>", i)
        if cierra == -1:
            return html
        if abre != -1 and abre < cierra:
            profundidad += 1
            i = abre + 1
        elif profundidad:
            profundidad -= 1
            i = cierra + 1
        else:
            return html[:inicio] + html[cierra + len("</table>"):]


_firmas_cache: dict = {}


def _firma_profesional(cedula: str):
    """(tipo MIME, base64) de la firma del profesional en ZeusSalud (sis_medi), por cédula o registro, o None."""
    cedula = (cedula or "").strip()
    if cedula in _firmas_cache:
        return _firmas_cache[cedula]
    firma = None
    try:
        with connections["zeussalud"].cursor() as cursor:
            cursor.execute(
                "SELECT TOP 1 TipoFirmaMedicoBase64, FirmaMedicoBase64 FROM sis_medi "
                "WHERE (LTRIM(RTRIM(cedula)) = %s OR LTRIM(RTRIM(registro)) = %s "
                "       OR REPLACE(LTRIM(RTRIM(registro)), '-', '') = %s) AND LEN(FirmaMedicoBase64) > 100 "
                "ORDER BY CASE WHEN LTRIM(RTRIM(cedula)) = %s THEN 0 ELSE 1 END, codigo DESC",
                [cedula, cedula, cedula.replace("-", ""), cedula])
            fila = cursor.fetchone()
        if fila:
            datos = re.sub(r"^data:[^,]*,", "", (fila[1] or "").strip())
            datos = re.sub(r"\s+", "", datos)
            try:
                tipo = _tipo_imagen(base64.b64decode(datos[:64] + "=" * (-len(datos[:64]) % 4)))
            except Exception:
                tipo = None
            firma = (tipo or (fila[0] or "image/jpeg").strip(), datos)
    except Exception:
        firma = None
    if firma:
        _firmas_cache[cedula] = firma
    return firma


def _tipo_imagen(contenido: bytes):
    """Tipo MIME de una imagen según sus primeros bytes (None si no es imagen)."""
    if not contenido:
        return None
    firmas = ((b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg"), (b"GIF8", "image/gif"),
              (b"BM", "image/bmp"), (b"II*\x00", "image/tiff"), (b"MM\x00*", "image/tiff"))
    for inicio, tipo in firmas:
        if contenido.startswith(inicio):
            return tipo
    if contenido[:4] == b"RIFF" and contenido[8:12] == b"WEBP":
        return "image/webp"
    if contenido.lstrip()[:5].lower() in (b"<svg ", b"<?xml"):
        return "image/svg+xml"
    return None


def _pagina_visor_html(s: requests.Session, html: str) -> tuple:
    """(estilos del <head>, cuerpo de la página sin barra ni scripts, con imágenes incrustadas)."""
    from urllib.parse import urljoin
    cabeza = re.search(r"<head\b[^>]*>(.*?)</head>", html, re.IGNORECASE | re.DOTALL)
    estilos = "".join(re.findall(r"<style\b.*?</style>", cabeza.group(1) if cabeza else "",
                                 re.IGNORECASE | re.DOTALL))
    cuerpo_m = re.search(r"<body\b[^>]*>(.*)</body>", html, re.IGNORECASE | re.DOTALL)
    cuerpo = cuerpo_m.group(1) if cuerpo_m else html
    # Quitar la barra de herramientas (tabla que contiene el menú Export)
    m = re.search(r"<select\b[^>]*title=[\"']Export", cuerpo, re.IGNORECASE)
    if m:
        cuerpo = _quitar_tabla_que_contiene(cuerpo, m.start())
    cuerpo = re.sub(r"<script\b.*?</script>", "", cuerpo, flags=re.IGNORECASE | re.DOTALL)
    cuerpo = re.sub(r"<input\b[^>]*>|<select\b.*?</select>", "", cuerpo, flags=re.IGNORECASE | re.DOTALL)
    cuerpo = re.sub(r"</?form\b[^>]*>", "", cuerpo, flags=re.IGNORECASE)

    # Incrustar las imágenes del informe (requieren la sesión de SIESA). La primera es el logo:
    # si SIESA no la entrega se usa el logo de la clínica; las demás que no carguen se quitan
    # para que no queden recuadros de imagen rota.
    logo_b64 = None
    if os.path.exists("/app/siesa_logo.jpeg"):
        with open("/app/siesa_logo.jpeg", "rb") as lf:
            logo_b64 = base64.b64encode(lf.read()).decode()
    contador = {"n": 0}

    def incrustar(mi):
        contador["n"] += 1
        etiqueta = mi.group(0)
        # Firma del profesional: la imagen va justo encima de "CC <cédula> <nombre>"; SIESA puede
        # entregarla vacía, así que se toma de Zeus (sis_medi.FirmaMedicoBase64)
        # En la historia clínica de consulta va "Atendido Por: NOMBRE / Reg. Medico: 72199429"
        patron_prof = re.compile(r"\b(?:CC|C\.C\.|CE|Reg\.?\s*M[eé]dico)\s*:?\s*(\d[\d\-]{4,14}\d)\b", re.IGNORECASE)
        siguiente = html_lib.unescape(re.sub(r"<[^>]+>", " ", cuerpo[mi.end():mi.end() + 3000]))
        anterior = html_lib.unescape(re.sub(r"<[^>]+>", " ", cuerpo[max(0, mi.start() - 3000):mi.start()]))
        m_cc = patron_prof.search(siguiente[:400])
        if not m_cc:
            previos = list(patron_prof.finditer(anterior[-300:]))
            m_cc = previos[-1] if previos else None
        src = mi.group(1).replace("&amp;", "&")
        if src.startswith("data:"):
            return etiqueta
        try:
            ri = s.get(urljoin(SIESA_REPORT_VIEW_URL, src), timeout=30)
            # SIESA puede responder sin Content-Type: el tipo se deduce del contenido
            tipo = _tipo_imagen(ri.content) if ri.status_code == 200 else None
            if tipo:
                return etiqueta.replace(mi.group(1), f"data:{tipo};base64,{base64.b64encode(ri.content).decode()}")
        except requests.RequestException:
            pass
        # La primera imagen de la hoja es el logo, nunca una firma
        firma = _firma_profesional(m_cc.group(1)) if (m_cc and contador["n"] > 1) else None
        if firma:
            tipo_firma, datos_firma = firma
            return (f'<img src="data:{tipo_firma};base64,{datos_firma}" '
                    f'style="max-width:100%;max-height:100%;">')
        if contador["n"] == 1 and logo_b64:
            return (f'<img src="data:image/jpeg;base64,{logo_b64}" '
                    f'style="max-height:70px;max-width:130px;">')
        return ""
    cuerpo = re.sub(r"""<img\b[^>]*\bsrc=["']([^"']+)["'][^>]*>""", incrustar, cuerpo, flags=re.IGNORECASE)
    return estilos, cuerpo


def _pdf_desde_html_visor(s: requests.Session, html: str, campos_informe: dict = None):
    """
    Convierte a PDF (wkhtmltopdf) el informe que muestra el visor FastReport, recorriendo sus
    páginas con el mismo postback del campo "página". Devuelve bytes del PDF o None.
    """
    texto = re.sub(r"<[^>]+>", " ", html)
    m_total = re.search(r"\bof\s+(\d+)\b", html_lib.unescape(texto))
    total = min(int(m_total.group(1)), 30) if m_total else 1

    _guardar_html_diagnostico("visor_p1.html", html)
    paginas = [_pagina_visor_html(s, html)]
    actual = html
    for pagina in range(2, total + 1):
        campos, _, _ = _campos_formulario_visor(actual)
        campo_pagina = next((k for k, v in campos.items()
                             if not k.startswith("__") and v.strip() == str(pagina - 1)), None)
        if not campo_pagina:
            break
        datos = dict(campos_informe or {})
        datos.update(campos)
        datos[campo_pagina] = str(pagina)
        datos["__EVENTTARGET"] = campo_pagina
        datos["__EVENTARGUMENT"] = ""
        r = s.post(SIESA_REPORT_VIEW_URL, data=datos, timeout=60, headers={"Referer": SIESA_REPORT_VIEW_URL})
        if r.status_code != 200:
            break
        actual = r.text
        _guardar_html_diagnostico(f"visor_p{pagina}.html", actual)
        paginas.append(_pagina_visor_html(s, actual))

    # Cada página se convierte por separado: FastReport repite los nombres de clase (.s0, .s1…) con
    # estilos distintos en cada página, y juntas se pisan. Luego se unen en un solo PDF.
    pdfs = [_hoja_visor_a_pdf(estilos, cuerpo) for estilos, cuerpo in paginas]
    pdfs = [p for p in pdfs if p]
    if not pdfs:
        return None
    if len(pdfs) == 1:
        return pdfs[0]
    import io
    from PyPDF2 import PdfReader, PdfWriter
    escritor = PdfWriter()
    for p in pdfs:
        for hoja in PdfReader(io.BytesIO(p)).pages:
            escritor.add_page(hoja)
    salida = io.BytesIO()
    escritor.write(salida)
    return salida.getvalue()


# Carpeta donde el diagnóstico guarda los HTML del visor (None = no guardar)
_CARPETA_HTML_DIAGNOSTICO = None


def _guardar_html_diagnostico(nombre: str, contenido: str, numerar: bool = False):
    if not _CARPETA_HTML_DIAGNOSTICO:
        return
    try:
        os.makedirs(_CARPETA_HTML_DIAGNOSTICO, exist_ok=True)
        if numerar:
            n = len([f for f in os.listdir(_CARPETA_HTML_DIAGNOSTICO) if f.startswith(nombre[:-5])]) + 1
            nombre = f"{nombre[:-5]}_{n}.html"
        with open(os.path.join(_CARPETA_HTML_DIAGNOSTICO, nombre), "w", encoding="utf-8") as f:
            f.write(contenido)
    except OSError:
        pass


def _cierre_balanceado(html: str, inicio: int, etiqueta: str) -> int:
    """Posición justo después del cierre de la etiqueta que abre en `inicio` (o -1)."""
    bajo = html.lower()
    abre_tag, cierra_tag = f"<{etiqueta}", f"</{etiqueta}>"
    profundidad, i = 0, bajo.find(">", inicio) + 1
    while True:
        abre = bajo.find(abre_tag, i)
        cierra = bajo.find(cierra_tag, i)
        if cierra == -1:
            return -1
        if abre != -1 and abre < cierra:
            profundidad += 1
            i = abre + len(abre_tag)
        elif profundidad:
            profundidad -= 1
            i = cierra + len(cierra_tag)
        else:
            return cierra + len(cierra_tag)


def _extraer_hoja_visor(cuerpo: str):
    """
    El folio del informe dentro del visor FastReport. En SIESA es una tabla de ancho fijo
    (<a name="PageN1"><table width="718px;" style="table-layout: fixed;">) cuyas filas tienen la
    altura en px. Devuelve (html del folio, ancho_px, alto_px) o (None, None, None).
    """
    for m in re.finditer(r"<table\b[^>]*>", cuerpo, re.IGNORECASE):
        mw = re.search(r"""\bwidth\s*=\s*["']?\s*(\d+(?:\.\d+)?)\s*px""", m.group(0), re.IGNORECASE)
        if not mw or not (400 <= float(mw.group(1)) <= 1400):
            continue
        fin = _cierre_balanceado(cuerpo, m.start(), "table")
        if fin == -1:
            continue
        tabla = _normalizar_tabla_fastreport(cuerpo[m.start():fin])
        alto = sum(float(h) for h in re.findall(
            r"""<tr\b[^>]*style\s*=\s*["'][^"']*height\s*:\s*(\d+(?:\.\d+)?)px""", tabla, re.IGNORECASE))
        return tabla, float(mw.group(1)), (alto or None)
    return None, None, None


def _normalizar_tabla_fastreport(tabla: str) -> str:
    """
    FastReport escribe los anchos como width="4px;" y define las columnas con una primera fila de
    <td/> vacíos. Chrome lo tolera, pero el motor de wkhtmltopdf ignora esos anchos y reparte las
    columnas a su manera: en las historias de neurología (examen físico en dos columnas) una columna
    queda de pocos px y el texto sale letra por letra ("C A R D I O..."). Se dejan los anchos como
    números y se agrega un <colgroup> con el ancho exacto de cada columna.
    """
    tabla = re.sub(r"""\bwidth\s*=\s*["']\s*(\d+(?:\.\d+)?)\s*px\s*;?\s*["']""", r'width="\1"', tabla,
                   flags=re.IGNORECASE)
    m_fila = re.search(r"<tr\b[^>]*>(.*?)</tr>", tabla, re.IGNORECASE | re.DOTALL)
    if not m_fila:
        return tabla
    anchos = re.findall(r"""<td\b[^>]*\bwidth="(\d+(?:\.\d+)?)"[^>]*>""", m_fila.group(1), re.IGNORECASE)
    if len(anchos) < 2:
        return tabla
    colgroup = "<colgroup>" + "".join(f'<col width="{a}" style="width:{a}px">' for a in anchos) + "</colgroup>"
    fin_apertura = tabla.find(">") + 1
    return tabla[:fin_apertura] + colgroup + tabla[fin_apertura:]


# Hoja carta a 96 px por pulgada
_CARTA_ANCHO_PX, _CARTA_ALTO_PX, _MARGEN_PX = 816, 1056, 38


def _hoja_visor_a_pdf(estilos: str, cuerpo: str):
    """
    Convierte UNA página del visor a una hoja PDF: solo el folio del informe con sus propios estilos
    (sin los del visor, que agregan el marco gris, la sombra y márgenes), centrado en hoja carta.
    """
    estilos_cuerpo = "".join(re.findall(r"<style\b.*?</style>", cuerpo, re.IGNORECASE | re.DOTALL))
    hoja, ancho, alto = _extraer_hoja_visor(cuerpo)
    base = "<style>html,body{margin:0;padding:0;background:#fff;}</style>"
    opciones = ["wkhtmltopdf", "--encoding", "UTF-8", "--quiet"]
    if hoja:
        alto = alto or (_CARTA_ALTO_PX - 2 * _MARGEN_PX)
        ancho_hoja = max(_CARTA_ANCHO_PX, ancho + 2 * _MARGEN_PX)
        alto_hoja = max(_CARTA_ALTO_PX, alto + 2 * _MARGEN_PX)
        izquierda = (ancho_hoja - ancho) / 2
        contenido = (f'<div style="position:absolute;left:{izquierda:.0f}px;top:{_MARGEN_PX}px;'
                     f'width:{ancho:.0f}px;">{hoja}</div>')
        documento = ('<html><head><meta charset="UTF-8">' + estilos_cuerpo + base
                     + "</head><body>" + contenido + "</body></html>")
        # El alto declarado por las filas es el de SIESA (Tahoma); con otra fuente el folio puede
        # crecer. Se usa una hoja con espacio de sobra y luego se recorta al contenido real.
        opciones += ["--disable-smart-shrinking", "-T", "0", "-B", "0", "-L", "0", "-R", "0",
                     "--page-width", f"{ancho_hoja * 25.4 / 96:.2f}mm",
                     "--page-height", f"{alto_hoja * 2 * 25.4 / 96:.2f}mm"]
    else:
        documento = ('<html><head><meta charset="UTF-8">' + estilos + estilos_cuerpo + base
                     + "</head><body>" + cuerpo + "</body></html>")
    _guardar_html_diagnostico("hoja.html", documento, numerar=True)
    tmp_html_path = tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode="w", encoding="utf-8") as th:
            th.write(documento)
            tmp_html_path = th.name
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tp:
            tmp_path = tp.name
        subprocess.run(opciones + [tmp_html_path, tmp_path], capture_output=True, timeout=90)
        # wkhtmltopdf puede terminar con código 1 por un recurso que no cargó y aun así generar el PDF
        with open(tmp_path, "rb") as f:
            datos_pdf = f.read()
        if not datos_pdf.startswith(b"%PDF"):
            return None
        return _recortar_al_contenido(datos_pdf) if hoja else datos_pdf
    finally:
        for p in (tmp_html_path, tmp_path):
            if p and os.path.exists(p):
                os.remove(p)


def _recortar_al_contenido(datos_pdf: bytes) -> bytes:
    """
    Deja cada hoja del PDF en tamaño carta: la recorta hasta donde termina el contenido (más el margen)
    y, si el folio creció más que la carta (otra fuente que la de SIESA), lo reduce para que quepa.
    """
    import io
    try:
        import pdfplumber
        from PyPDF2 import PdfReader, PdfWriter
        margen_pt = _MARGEN_PX * 72 / 96
        carta_pt = _CARTA_ALTO_PX * 72 / 96
        with pdfplumber.open(io.BytesIO(datos_pdf)) as doc:
            fondos = []
            for pag in doc.pages:
                # Se ignoran los rectángulos/curvas que ocupan media hoja o más (el fondo blanco
                # que pinta wkhtmltopdf cubre toda la página y haría creer que no hay espacio vacío)
                objetos = pag.chars + pag.lines + pag.images + [
                    o for o in pag.rects + pag.curves if (o["bottom"] - o["top"]) < pag.height * 0.5]
                fondos.append(max((o["bottom"] for o in objetos), default=0))
        lector, escritor = PdfReader(io.BytesIO(datos_pdf)), PdfWriter()
        for pag, fondo in zip(lector.pages, fondos):
            alto = float(pag.mediabox.height)
            nuevo = min(alto, max(carta_pt, fondo + margen_pt))
            arriba = float(pag.mediabox.top)
            for caja in (pag.mediabox, pag.cropbox):
                caja.lower_left = (float(caja.left), arriba - nuevo)
                caja.upper_right = (float(caja.right), arriba)
            if nuevo > carta_pt + 1:
                # Folio más largo que una carta: se reduce proporcionalmente para que quepa en la
                # hoja (como "ajustar a la página" al imprimir) y se centra a lo ancho
                ancho_original = float(pag.mediabox.width)
                pag.scale_by(carta_pt / nuevo)
                sobra = (ancho_original - float(pag.mediabox.width)) / 2
                izquierda, abajo = float(pag.mediabox.left) - sobra, float(pag.mediabox.bottom)
                derecha, tope = float(pag.mediabox.right) + sobra, float(pag.mediabox.top)
                for caja in (pag.mediabox, pag.cropbox):
                    caja.lower_left = (izquierda, abajo)
                    caja.upper_right = (derecha, tope)
            escritor.add_page(pag)
        salida = io.BytesIO()
        escritor.write(salida)
        return salida.getvalue()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("No se pudo recortar el PDF de SIESA; se deja sin recortar")
        return datos_pdf


def _urls_descarga_exportacion(r) -> list:
    """URLs para descargar la exportación a la que redirige el postback del visor (…Export.aspx?ID=…)."""
    destinos = [h.headers.get("Location") or "" for h in r.history] + [r.headers.get("Location") or "", r.url]
    urls = []
    for destino in destinos:
        m = re.search(r"FastReport\.Export\.aspx\?(?:[^#]*&)?ID=([\w-]+)", destino, re.IGNORECASE)
        if not m:
            continue
        rid = m.group(1)
        for base in ("http://192.168.1.209:8091/ZeusSalud/Reportes/FastReport/Pages/",
                     "http://192.168.1.209:8091/ZeusSalud/Reportes/FastReport/"):
            for inline in ("False", "True"):
                u = f"{base}FastReport.Export.aspx?ID={rid}&displayinline={inline}"
                if u not in urls:
                    urls.append(u)
    return urls


def _urls_exportacion_pdf(html: str) -> list:
    """
    URLs candidatas para exportar a PDF el informe que muestra el visor de FastReport
    (c_informe_view.aspx). Se buscan en el HTML los enlaces de exportación y el id del informe.
    """
    from urllib.parse import urljoin
    html = html.replace("&amp;", "&")
    urls = []

    def agregar(u):
        u = urljoin(SIESA_REPORT_VIEW_URL, u)
        if u not in urls:
            urls.append(u)

    # Enlaces explícitos de exportación a PDF
    for m in re.finditer(r"""["']([^"'\s<>]*Export[^"'\s<>]*)["']""", html, re.IGNORECASE):
        u = m.group(1)
        if re.search(r"pdf", u, re.IGNORECASE):
            agregar(u)
    # Id del informe (frxreport / previewobject) → URL de exportación a PDF
    ids = []
    for patron in (r"frxreport=([\w-]+)", r"previewobject=([\w-]+)", r"ExportPDF=([\w-]+)"):
        for m in re.finditer(patron, html, re.IGNORECASE):
            if m.group(1) not in ids:
                ids.append(m.group(1))
    for rid in ids:
        agregar(f"{SIESA_EXPORT_BASE_URL}FastReport.Export.aspx?frxprint=pdf&frxreport={rid}")
        agregar(f"{SIESA_EXPORT_BASE_URL}FastReport.Export.aspx?frxexport=pdf&frxreport={rid}")
        agregar(f"{SIESA_EXPORT_BASE_URL}FastReport.Export.axd?ExportPDF={rid}")
        agregar(f"{SIESA_EXPORT_BASE_URL}FastReport.Export.axd?previewobject={rid}&export_pdf=1")
    return urls


def _fecha_impresion_pdf(pdf_bytes: bytes):
    """Fecha y hora de impresión que trae el PDF de SIESA ('2026/10/21 9:25:04 p. m.'), o None."""
    import io
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            texto = pdf.pages[0].extract_text() or ""
    except Exception:
        return None
    m = re.search(r"(\d{4})/(\d{1,2})/\s*(\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})\s*([ap])\.?\s*m", texto,
                  re.IGNORECASE)
    if not m:
        return None
    anio, mes, dia, hora, minuto, segundo, ampm = m.groups()
    hora = int(hora) % 12 + (12 if ampm.lower() == "p" else 0)
    try:
        return datetime(int(anio), int(mes), int(dia), hora, int(minuto), int(segundo))
    except ValueError:
        return None


def _estudio_del_pdf(pdf_bytes: bytes) -> str:
    """'Estudio: 32086, impreso 2026/10/21 3:15:26 p. m.' según el texto del PDF (para diagnóstico)."""
    import io
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            texto = pdf.pages[0].extract_text() or ""
    except Exception:
        return "no se pudo leer"
    est = re.search(r"Estudio:\s*(\d+)", texto)
    imp = re.search(r"impresi[oó]n:\s*([\d/]+\s+[\d:]+\s*[ap]?\.?\s*m?\.?)", texto, re.IGNORECASE)
    return (f"estudio {est.group(1) if est else '?'}"
            + (f", impreso {imp.group(1).strip()}" if imp else ""))


def _pdf_corresponde_al_estudio(pdf_bytes: bytes, estudio: int):
    """
    True si el texto del PDF contiene el número de estudio o el documento del paciente de ese
    estudio (según ZeusSalud); False si tiene texto pero no los contiene (es de otro paciente);
    None si no se puede verificar (PDF sin texto o error de lectura).
    """
    import io
    import re
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            texto = " ".join((p.extract_text() or "") for p in pdf.pages[:2])
    except Exception:
        return None
    if len(texto.strip()) < 30:
        return None
    numeros = set(re.findall(r"\d+", re.sub(r"[.,](?=\d{3})", "", texto)))
    if str(estudio) in numeros:
        return True
    try:
        with connections["zeussalud"].cursor() as cursor:
            cursor.execute(
                "SELECT LTRIM(RTRIM(sp.num_id)) FROM sis_maes sm JOIN sis_paci sp ON sp.autoid = sm.autoid "
                "WHERE sm.con_estudio = %s", [estudio])
            fila = cursor.fetchone()
    except Exception:
        return None
    num_id = re.sub(r"\D", "", (fila[0] if fila else "") or "")
    if num_id and num_id in numeros:
        return True
    return False


def _estudios_enfermeria_por_fecha(fecha_inicio: str, fecha_fin: str) -> list:
    """
    Devuelve lista de con_estudio para estudios de administración de
    medicamentos (ufuncional = 12) en el rango de fechas dado.
    Solo los que tienen nota de enfermería: sin nota, SIESA no genera un PDF nuevo y en su
    carpeta Temp queda el último generado (de otro paciente).
    """
    with connections["zeussalud"].cursor() as cursor:
        cursor.execute(
            """
            SELECT DISTINCT sm.con_estudio
            FROM sis_maes sm
            JOIN sis_deta sd ON sd.estudio = sm.con_estudio
            WHERE CAST(sm.fecha_ing AS DATE) BETWEEN %s AND %s
              AND sm.id_sede = 2
              AND ISNULL(sm.estado, '') <> 'N'   -- abiertas (A) y cerradas/facturadas (C); solo se excluyen anuladas
              AND sm.ufuncional = 12
              AND EXISTS (SELECT 1 FROM notas_enfermeria ne WHERE ne.ingreso = sm.con_estudio)
            ORDER BY sm.con_estudio
            """,
            [fecha_inicio, fecha_fin],
        )
        return [row[0] for row in cursor.fetchall()]


@api_view(["GET"])
def generar_pdf_enfermeria(request):
    """
    Genera o regenera el PDF de nota de enfermería para UN estudio puntual.

    GET /api/v2/gedocumental/generar-pdf-enfermeria/?estudio=11012
    GET /api/v2/gedocumental/generar-pdf-enfermeria/?estudio=11012&force=1
    """
    estudio_str = request.GET.get("estudio", "").strip()
    force       = request.GET.get("force", "0") == "1"

    if not estudio_str:
        return JsonResponse({"success": False, "detail": "Falta el parámetro 'estudio'."}, status=400)

    try:
        estudio = int(estudio_str)
    except ValueError:
        return JsonResponse({"success": False, "detail": "El parámetro 'estudio' debe ser numérico."}, status=400)

    if not _puede_generar_resultado(estudio, force)[0]:
        return JsonResponse(
            {"success": True, "detail": f"El estudio {estudio} ya tiene RESULTADO; no se generó.", "regenerado": False},
            status=200,
        )

    try:
        pdf_bytes = _fetch_pdf_enfermeria(estudio)
    except Exception as e:
        return JsonResponse(
            {"success": False, "detail": f"Error al obtener el PDF de SIESA: {e}"},
            status=502,
        )

    ruta_relativa, _, nombre = _guardar_pdf(estudio, pdf_bytes)
    _registrar_en_bd(estudio, nombre, ruta_relativa)

    return JsonResponse(
        {
            "success": True,
            "detail":     f"PDF del estudio {estudio} generado correctamente.",
            "archivo":    nombre,
            "ruta":       ruta_relativa,
            "regenerado": force,
        },
        status=201,
    )


@api_view(["GET"])
def generar_pdfs_enfermeria_lote(request):
    """
    Procesa en lote las notas de enfermería de administración de medicamentos.

    Query params:
      - fecha_inicio: YYYY-MM-DD
      - fecha_fin:    YYYY-MM-DD
      - force:        1 para regenerar aunque ya existan (opcional)
    """
    fecha_inicio = request.GET.get("fecha_inicio")
    fecha_fin    = request.GET.get("fecha_fin")
    force        = request.GET.get("force", "0") == "1"

    if not fecha_inicio or not fecha_fin:
        return JsonResponse(
            {"success": False, "detail": "Se requieren 'fecha_inicio' y 'fecha_fin'."},
            status=400,
        )

    try:
        estudios = _estudios_enfermeria_por_fecha(fecha_inicio, fecha_fin)
    except Exception as e:
        return JsonResponse(
            {"success": False, "detail": f"Error al consultar Zeus: {e}"},
            status=500,
        )

    resultados = {"generados": [], "omitidos": [], "errores": []}

    for con_estudio in estudios:
        if not _puede_generar_resultado(con_estudio, force)[0]:
            resultados["omitidos"].append(con_estudio)
            continue
        try:
            pdf_bytes     = _fetch_pdf_enfermeria(con_estudio)
            ruta_relativa, _, nombre = _guardar_pdf(con_estudio, pdf_bytes)
            _registrar_en_bd(con_estudio, nombre, ruta_relativa)
            resultados["generados"].append(con_estudio)
        except Exception as e:
            resultados["errores"].append({"estudio": con_estudio, "error": str(e)})

    return JsonResponse(
        {
            "success": True,
            "total":     len(estudios),
            "generados": len(resultados["generados"]),
            "omitidos":  len(resultados["omitidos"]),
            "errores":   len(resultados["errores"]),
            "detalle":   resultados,
        },
        status=200,
    )


# ---------------------------------------------------------------------------
# Historias clínicas de CONSULTA (neurología y fisiatría) — ufuncional = 1
# ---------------------------------------------------------------------------
#
# Mismo informe de SIESA que la nota de enfermería ("HistoriaClinicaGeneral") pero con
# ImpHC=1. Se guarda como RESULTADO ({estudio}R.pdf) solo si la admisión no tiene RESULTADO:
# nunca reemplaza un RESULTADO subido por una persona.
#
# Endpoints:
#   GET /api/v2/gedocumental/generar-pdf-consulta/?estudio=21058[&force=1]
#   GET /api/v2/gedocumental/generar-pdfs-consultas/?fecha_inicio=YYYY-MM-DD&fecha_fin=YYYY-MM-DD
#       [&especialidad=neurologia|fisiatria|todas][&force=1]
# ---------------------------------------------------------------------------

# hcingres.tipo_histo → especialidad
TIPOS_HC_CONSULTA = {
    "neurologia": ("01", "13", "06", "08"),   # historia/control neurología y neuropediatría
    "fisiatria":  ("21", "11"),               # historia/control medicina física y rehabilitación
}


def _fetch_pdf_consulta(estudio: int, verificar: bool = True) -> bytes:
    """PDF de la historia clínica de la consulta (sin notas de enfermería)."""
    # Sin conversión del HTML del visor: en neurología viene roto desde SIESA (texto letra por letra)
    return _fetch_pdf_enfermeria(estudio, verificar=verificar, imp_hc=1, imp_notas=0, permitir_conversion=False,
                                 params_extra=PARAMS_HC_CONSULTA)


# Parámetros capturados del navegador al imprimir una orden desde inicial.php (2026-10-23)
PARAMS_ORDEN_MEDICA = {
    "ImpProcedimientos":       "1",
    "ImpConsultaEspecializada": "1",
    "OrdenesExternas":         "1",
    "CodGrupo":                "1",
}


def _fetch_pdf_orden(estudio: int, numero_orden: int) -> bytes:
    """
    Descarga desde SIESA el PDF de una orden médica (procedimientos de diagnóstico).
    No guarda en disco; devuelve los bytes para streaming inmediato.
    Parámetros capturados del visor inicial.php → FormularioFastReport.php.
    """
    return _fetch_pdf_enfermeria(
        estudio,
        imp_hc=0,
        imp_notas=0,
        params_extra={**PARAMS_ORDEN_MEDICA, "numero": str(numero_orden)},
    )


@require_GET
def ver_pdf_orden(request):
    """
    Descarga en streaming el PDF de una orden médica desde SIESA.
    No almacena nada; abre el PDF directamente en el navegador.

    GET /api/v2/gedocumental/ver-pdf-orden/?estudio=20135&numero=5298
    """
    try:
        estudio      = int(request.GET.get("estudio", "").strip())
        numero_orden = int(request.GET.get("numero", "").strip())
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Parámetros 'estudio' y 'numero' deben ser numéricos."}, status=400)

    try:
        pdf_bytes = _fetch_pdf_orden(estudio, numero_orden)
    except Exception as e:
        return JsonResponse({"error": f"No se pudo obtener el PDF de SIESA: {e}"}, status=502)

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="Orden_{estudio}_{numero_orden}.pdf"'
    return response


def _tipos_hc(especialidad: str) -> tuple:
    especialidad = (especialidad or "todas").strip().lower()
    if especialidad in TIPOS_HC_CONSULTA:
        return TIPOS_HC_CONSULTA[especialidad]
    return tuple(t for tipos in TIPOS_HC_CONSULTA.values() for t in tipos)


def _estudios_consulta_por_fecha(fecha_inicio: str, fecha_fin: str, especialidad: str = "todas") -> list:
    """
    con_estudio de las consultas (ufuncional = 1, SEDE 01) del rango de fechas con historia
    clínica CERRADA (hcingres.estado = 'C') del tipo de la especialidad pedida.
    """
    tipos = _tipos_hc(especialidad)
    marcadores = ", ".join(["%s"] * len(tipos))
    with connections["zeussalud"].cursor() as cursor:
        cursor.execute(
            f"""
            SELECT DISTINCT sm.con_estudio
            FROM sis_maes sm
            JOIN hcingres h ON h.con_estudio = sm.con_estudio
            WHERE CAST(sm.fecha_ing AS DATE) BETWEEN %s AND %s
              AND sm.id_sede = 2
              AND ISNULL(sm.estado, '') <> 'N'   -- abiertas (A) y cerradas/facturadas (C); solo se excluyen anuladas
              AND sm.ufuncional = 1
              AND h.estado = 'C'
              AND LTRIM(RTRIM(h.tipo_histo)) IN ({marcadores})
            ORDER BY sm.con_estudio
            """,
            [fecha_inicio, fecha_fin, *tipos],
        )
        return [row[0] for row in cursor.fetchall()]


def _puede_generar_resultado(estudio: int, force: bool):
    """
    (True, "") si se puede guardar el RESULTADO generado por el sistema; si no, (False, motivo).
    Sin force: solo si la admisión no tiene RESULTADO. Con force: además puede reemplazar el que
    generó el sistema ({estudio}R.pdf sin usuario), nunca uno subido por una persona.
    """
    # Un RESULTADO ya cargado (por una persona o por el sistema) NUNCA se reemplaza, ni con force: el
    # 17/11/2026 la regeneración reemplazó ~100 resultados ya auditados por Cuentas Médicas. Si hay que
    # cambiarlo, se usa el botón Reemplazar de GE Documental.
    if ArchivoFacturacion.objects.filter(Admision_id=estudio, Tipo="RESULTADO").exists():
        return False, "ya tiene RESULTADO (no se reemplaza)"
    return True, ""


@api_view(["GET"])
def generar_pdf_consulta(request):
    """Genera (o regenera con force=1) la historia clínica de UNA consulta como RESULTADO."""
    try:
        estudio = int(request.GET.get("estudio", "").strip())
    except ValueError:
        return JsonResponse({"success": False, "detail": "El parámetro 'estudio' debe ser numérico."}, status=400)
    force = request.GET.get("force", "0") == "1"

    puede, motivo = _puede_generar_resultado(estudio, force)
    if not puede:
        return JsonResponse({"success": True, "detail": f"Estudio {estudio}: {motivo}; no se generó.",
                             "regenerado": False}, status=200)
    try:
        pdf_bytes = _fetch_pdf_consulta(estudio)
    except Exception as e:
        return JsonResponse({"success": False, "detail": f"Error al obtener el PDF de SIESA: {e}"}, status=502)

    ruta_relativa, _, nombre = _guardar_pdf(estudio, pdf_bytes)
    _registrar_en_bd(estudio, nombre, ruta_relativa)
    return JsonResponse({"success": True, "detail": f"Historia clínica del estudio {estudio} generada.",
                         "archivo": nombre, "ruta": ruta_relativa, "regenerado": force}, status=201)


@api_view(["GET"])
def generar_pdfs_consultas_lote(request):
    """Genera en lote las historias clínicas de consultas de neurología y/o fisiatría."""
    fecha_inicio = request.GET.get("fecha_inicio")
    fecha_fin    = request.GET.get("fecha_fin")
    especialidad = request.GET.get("especialidad", "todas")
    force        = request.GET.get("force", "0") == "1"
    if not fecha_inicio or not fecha_fin:
        return JsonResponse({"success": False, "detail": "Se requieren 'fecha_inicio' y 'fecha_fin'."}, status=400)

    try:
        estudios = _estudios_consulta_por_fecha(fecha_inicio, fecha_fin, especialidad)
    except Exception as e:
        return JsonResponse({"success": False, "detail": f"Error al consultar Zeus: {e}"}, status=500)

    resultados = {"generados": [], "omitidos": [], "errores": []}
    for con_estudio in estudios:
        puede, motivo = _puede_generar_resultado(con_estudio, force)
        if not puede:
            resultados["omitidos"].append({"estudio": con_estudio, "motivo": motivo})
            continue
        try:
            pdf_bytes = _fetch_pdf_consulta(con_estudio)
            ruta_relativa, _, nombre = _guardar_pdf(con_estudio, pdf_bytes)
            _registrar_en_bd(con_estudio, nombre, ruta_relativa)
            resultados["generados"].append(con_estudio)
        except Exception as e:
            resultados["errores"].append({"estudio": con_estudio, "error": str(e)})

    return JsonResponse({
        "success": True, "especialidad": especialidad, "total": len(estudios),
        "generados": len(resultados["generados"]), "omitidos": len(resultados["omitidos"]),
        "errores": len(resultados["errores"]), "detalle": resultados,
    }, status=200)


# Historias clínicas de PROCEDIMIENTOS (neurología) — ufuncional = 10
# ---------------------------------------------------------------------------
# Mismo mecanismo que las consultas: HistoriaClinicaGeneral con ImpHC=1.
# hcingres.tipo_histo = '07' identifica los procedimientos neurológicos.
#
# Endpoints:
#   GET /api/v2/gedocumental/generar-pdf-procedimiento/?estudio=34633[&force=1]
#   GET /api/v2/gedocumental/generar-pdfs-procedimientos/?fecha_inicio=YYYY-MM-DD&fecha_fin=YYYY-MM-DD[&force=1]
# ---------------------------------------------------------------------------

TIPOS_HC_PROCEDIMIENTO = ("07",)


def _estudios_procedimiento_por_fecha(fecha_inicio: str, fecha_fin: str) -> list:
    """
    con_estudio de los procedimientos neurológicos (ufuncional = 10, SEDE 01) del rango
    de fechas con historia clínica CERRADA (hcingres.estado = 'C', tipo_histo = '07').
    """
    marcadores = ", ".join(["%s"] * len(TIPOS_HC_PROCEDIMIENTO))
    with connections["zeussalud"].cursor() as cursor:
        cursor.execute(
            f"""
            SELECT DISTINCT sm.con_estudio
            FROM sis_maes sm
            JOIN hcingres h ON h.con_estudio = sm.con_estudio
            WHERE CAST(sm.fecha_ing AS DATE) BETWEEN %s AND %s
              AND sm.id_sede = 2
              AND ISNULL(sm.estado, '') <> 'N'   -- abiertas (A) y cerradas/facturadas (C); solo se excluyen anuladas
              AND sm.ufuncional = 10
              AND h.estado = 'C'
              AND LTRIM(RTRIM(h.tipo_histo)) IN ({marcadores})
            ORDER BY sm.con_estudio
            """,
            [fecha_inicio, fecha_fin, *TIPOS_HC_PROCEDIMIENTO],
        )
        return [row[0] for row in cursor.fetchall()]


@api_view(["GET"])
def generar_pdf_procedimiento(request):
    """
    Genera (o regenera con force=1) la historia clínica de UN procedimiento neurológico como RESULTADO.

    GET /api/v2/gedocumental/generar-pdf-procedimiento/?estudio=34633
    GET /api/v2/gedocumental/generar-pdf-procedimiento/?estudio=34633&force=1
    """
    try:
        estudio = int(request.GET.get("estudio", "").strip())
    except (ValueError, AttributeError):
        return JsonResponse({"success": False, "detail": "El parámetro 'estudio' debe ser numérico."}, status=400)
    force = request.GET.get("force", "0") == "1"

    puede, motivo = _puede_generar_resultado(estudio, force)
    if not puede:
        return JsonResponse({"success": True, "detail": f"Estudio {estudio}: {motivo}; no se generó.",
                             "regenerado": False}, status=200)
    try:
        pdf_bytes = _fetch_pdf_consulta(estudio)
    except Exception as e:
        return JsonResponse({"success": False, "detail": f"Error al obtener el PDF de SIESA: {e}"}, status=502)

    ruta_relativa, _, nombre = _guardar_pdf(estudio, pdf_bytes)
    _registrar_en_bd(estudio, nombre, ruta_relativa)
    return JsonResponse({"success": True, "detail": f"Procedimiento {estudio} generado.",
                         "archivo": nombre, "ruta": ruta_relativa, "regenerado": force}, status=201)


@api_view(["GET"])
def generar_pdfs_procedimientos_lote(request):
    """
    Genera en lote las historias clínicas de procedimientos neurológicos (ufuncional = 10).

    Query params:
      - fecha_inicio: YYYY-MM-DD
      - fecha_fin:    YYYY-MM-DD
      - force:        1 para regenerar los que ya tienen RESULTADO del sistema
    """
    fecha_inicio = request.GET.get("fecha_inicio")
    fecha_fin    = request.GET.get("fecha_fin")
    force        = request.GET.get("force", "0") == "1"
    if not fecha_inicio or not fecha_fin:
        return JsonResponse({"success": False, "detail": "Se requieren 'fecha_inicio' y 'fecha_fin'."}, status=400)

    try:
        estudios = _estudios_procedimiento_por_fecha(fecha_inicio, fecha_fin)
    except Exception as e:
        return JsonResponse({"success": False, "detail": f"Error al consultar Zeus: {e}"}, status=500)

    resultados = {"generados": [], "omitidos": [], "errores": []}
    for con_estudio in estudios:
        puede, motivo = _puede_generar_resultado(con_estudio, force)
        if not puede:
            resultados["omitidos"].append({"estudio": con_estudio, "motivo": motivo})
            continue
        try:
            pdf_bytes = _fetch_pdf_consulta(con_estudio)
            ruta_relativa, _, nombre = _guardar_pdf(con_estudio, pdf_bytes)
            _registrar_en_bd(con_estudio, nombre, ruta_relativa)
            resultados["generados"].append(con_estudio)
        except Exception as e:
            resultados["errores"].append({"estudio": con_estudio, "error": str(e)})

    return JsonResponse({
        "success": True, "total": len(estudios),
        "generados": len(resultados["generados"]), "omitidos": len(resultados["omitidos"]),
        "errores": len(resultados["errores"]), "detalle": resultados,
    }, status=200)
