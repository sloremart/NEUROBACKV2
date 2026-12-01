import os
import json
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta

from django.db import connections
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone

RPA_HUB_URL     = os.getenv("RPA_HUB_URL", "http://localhost:5055")
DEMANDA_WEB_URL = os.getenv("DEMANDA_WEB_URL", "http://192.168.1.211:5050")
PLAYGROUND_URL  = os.getenv("PLAYGROUND_URL",  "http://192.168.1.211:5070")


def _normalizar_fecha_iso(valor) -> str:
    """Convierte fechas en cualquier formato a YYYY-MM-DD. Devuelve '' si no reconoce."""
    import re as _re
    s = str(valor or "").strip()
    m = _re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = _re.search(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", s)
    if m:
        return f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    return ""


def _cruzar_resultado_bot_con_cups(res: dict, cups_solicitado: str, fecha_orden: str = "") -> dict:
    """
    Cruza el resultado del bot RPA contra el CUPS específico de la fila.
    Solo cuenta autorizaciones cuya fecha sea igual o posterior a la fecha de la orden.
    Autorizaciones/órdenes anteriores se ignoran.
    """
    import re as _re
    cups_req    = _re.sub(r"[^0-9A-Za-z]", "", str(cups_solicitado or "")).upper()
    f_orden     = _normalizar_fecha_iso(fecha_orden)
    status_bot  = res.get("status", "ERROR")
    procedimientos = res.get("procedimientos") or []

    estado_final = status_bot
    num_aut_final = ""
    cups_final    = ""
    vigencia_final = ""
    archivos_filtrados = []
    procs_coincidentes = []

    if status_bot == "AUTORIZADO":
        for p in procedimientos:
            c_item = _re.sub(r"[^0-9A-Za-z]", "", str(p.get("cups") or "")).upper()
            if cups_req and not (c_item and (cups_req == c_item or cups_req in c_item or c_item in cups_req)):
                continue
            f_p = _normalizar_fecha_iso(
                p.get("fecha_aprobacion") or p.get("fecha_creacion") or p.get("fecha_autorizacion") or ""
            )
            if f_orden and f_p and f_p < f_orden:
                continue
            procs_coincidentes.append(p)

        if procs_coincidentes:
            auts_match, vigs_match, seen_files = [], [], set()
            for pm in procs_coincidentes:
                aut_val = str(pm.get("num_autorizacion") or pm.get("codigo_autorizacion") or pm.get("consecutivo") or "").strip()
                if aut_val and aut_val not in auts_match:
                    auts_match.append(aut_val)
                vig_val = str(pm.get("fecha_vigencia") or pm.get("fecha_vencimiento") or "").strip()
                if vig_val and vig_val not in vigs_match:
                    vigs_match.append(vig_val)
                for arch in (pm.get("archivos") or []):
                    fname = arch.get("nombre_archivo") or arch.get("url_descarga")
                    if fname and fname not in seen_files:
                        seen_files.add(fname)
                        archivos_filtrados.append(arch)
            num_aut_final  = ", ".join(auts_match) or "AUTORIZADO EPS"
            cups_final     = cups_req
            vigencia_final = vigs_match[0] if vigs_match else ""
        else:
            estado_final = "SIN_VOLANTE"

    elif status_bot in ("SIN_VOLANTE", "SIN_ORDENES"):
        estado_final = "SIN_VOLANTE"

    mensaje = res.get("mensaje") or ""
    if status_bot == "AUTORIZADO" and not procs_coincidentes and cups_req:
        mensaje = (
            f"Sin autorización EPS para CUPS {cups_req}"
            + (f" con fecha ≥ {f_orden}" if f_orden else "")
            + ". Autorizaciones anteriores ignoradas."
        )

    return {
        "status":           estado_final,
        "num_autorizacion": num_aut_final,
        "cups":             cups_final or res.get("cups") or "",
        "fecha_vigencia":   vigencia_final or res.get("fecha_vigencia") or "",
        "servicio":         res.get("servicio") or "",
        "mensaje":          mensaje,
        "ValEpsArchivos":   archivos_filtrados,
        "procedimientos":   procs_coincidentes,
    }

# Mapa: fragmentos del nombre de entidad → código bot RPA
EPS_MAPA = {
    "SANITAS":               "colsanitas",
    "COLSANITAS":            "colsanitas",
    "CAPITAL SALUD":         "capital_salud",
    "CAPITALSALUD":          "capital_salud",
    "FOMAG":                 "fomag",
    "MAGISTERIO":            "fomag",
    "FIDUPREVISORA":         "fomag",
    "LA PREVISORA":          "fomag",
    "FIDEICOMISO":           "fomag",
    "PRESTACIONES SOCIALES": "fomag",
    "SALUD TOTAL":           "salud_total",
    "SALUDTOTAL":            "salud_total",
}


def detectar_eps_bot(nombre_entidad: str) -> str | None:
    """Retorna el código de bot RPA si la entidad está soportada, o None."""
    nombre_upper = (nombre_entidad or "").upper()
    for fragmento, codigo in EPS_MAPA.items():
        if fragmento in nombre_upper:
            return codigo
    return None


@require_GET
def demanda_inducida_view(request):
    """Proxy al servicio standalone de demanda inducida (appdemandainducida)."""
    try:
        req = urllib.request.Request(
            f"{DEMANDA_WEB_URL}/api/ordenes",
            headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = json.loads(resp.read().decode())
    except Exception as e:
        return JsonResponse({"error": f"No se pudo conectar con el servicio de demanda inducida: {e}"}, status=503)

    rows = raw.get("data") or []

    # Cargar observaciones de gestión guardadas localmente
    from gedocumental.models import GestionLlamadaDemanda
    orden_ids = [str(r.get("Id") or "") for r in rows if r.get("Id")]
    gestion_map = {
        g.orden_id: g
        for g in GestionLlamadaDemanda.objects.filter(orden_id__in=orden_ids)
    }

    data = []
    for r in rows:
        archivos = r.get("ValEpsArchivos") or []
        for arch in archivos:
            url = arch.get("url_descarga", "")
            if url.startswith("/api/"):
                arch["url_descarga"] = DEMANDA_WEB_URL + url

        estado_cita = (r.get("EstadoCita") or "").strip()
        fecha_cita  = (r.get("FechaCita") or "").strip()
        tiene_cita  = estado_cita == "CITA_AGENDADA" or bool(fecha_cita)

        id_zeus   = str(r.get("Id") or "")
        nro_orden = id_zeus.split("-")[0] if "-" in id_zeus else id_zeus

        data.append({
            "Id":                 id_zeus,
            "NroOrden":           nro_orden,
            "NroAdmision":        "",
            "Fecha":              (r.get("Fecha") or "").strip(),
            "Paciente":           (r.get("Paciente") or "").strip(),
            "Documento":          r.get("Documento") or "",
            "Telefono":           r.get("Telefono") or "",
            "Entidad":            r.get("Entidad") or "",
            "EpsBot":             r.get("EpsBotCodigo") or "",
            "Cups":               r.get("Cups") or "",
            "Orden":              r.get("Orden") or "",
            "Observacion":        r.get("Observacion") or "",
            "Medico":             (r.get("Medico") or "").strip(),
            "Estado":             r.get("Estado") or "PENDIENTE",
            "ValEpsEstado":       r.get("ValEpsEstado") or "",
            "ValEpsAutorizacion": r.get("ValEpsAutorizacion") or "",
            "ValEpsVigencia":     r.get("ValEpsVigencia") or "",
            "ValEpsMensaje":      r.get("ValEpsMensaje") or "",
            "ValEpsArchivos":     archivos,
            "TieneCita":          tiene_cita,
            "FechaCita":          fecha_cita,
            "EstadoCita":         estado_cita,
            "ObservacionGestion": r.get("ObservacionGestion") or "",
            # Gestión de llamada guardada localmente
            "GestionLlamada":     gestion_map[id_zeus].observacion if id_zeus in gestion_map else "",
            "NotaGestion":        gestion_map[id_zeus].nota        if id_zeus in gestion_map else "",
        })

    # Enriquecer NroAdmision (m.con_estudio) desde ZeusSalud para las filas que no lo traen
    try:
        nros_sin_admision = [item["NroOrden"] for item in data if not item["NroAdmision"] and item["NroOrden"]]
        nros_numericos = [n for n in nros_sin_admision if str(n).strip().isdigit()]
        if nros_numericos:
            nros_joined = ", ".join(nros_numericos)
            with connections['zeussalud'].cursor() as cur_a:
                cur_a.execute(f"""
                    SELECT CAST(o.numero AS VARCHAR) AS NroOrden,
                           CAST(m.con_estudio AS VARCHAR) AS NroAdmision
                    FROM ordenes o
                    JOIN sis_maes m ON o.ingreso = m.con_estudio
                    WHERE o.numero IN ({nros_joined})
                """)
                admision_map = {str(row[0]): str(row[1]) for row in cur_a.fetchall()}
            for item in data:
                if not item["NroAdmision"] and item["NroOrden"] in admision_map:
                    item["NroAdmision"] = admision_map[item["NroOrden"]]
    except Exception:
        pass

    # Enriquecer con citas de ZeusSalud:
    # - Excluir pacientes cuya cita ya fue atendida (fecha pasada, no cancelada)
    # - Marcar TieneCita=True para citas futuras pendientes
    try:
        doc_list_citas = list({str(item["Documento"] or "").replace(" ", "") for item in data if item["Documento"]})
        if doc_list_citas:
            placeholders_c = ", ".join(["%s"] * len(doc_list_citas))
            cups_subquery = """
                SELECT id_cita,
                    CASE WHEN CHARINDEX('-', LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR)))) > 0
                         THEN LEFT(LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR))),
                                   CHARINDEX('-', LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR)))) - 1)
                         ELSE LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR)))
                    END AS cups_norm
                FROM citas_procedimientos
                UNION ALL
                SELECT IdCita AS id_cita,
                    LTRIM(RTRIM(CodProcedimiento)) AS cups_norm
                FROM citas_procedimientos_asuntos
            """
            with connections['zeussalud'].cursor() as cur_c:
                # 1) Citas ya atendidas (fecha pasada, no canceladas) → excluir del listado
                cur_c.execute(f"""
                    SELECT DISTINCT
                        LTRIM(RTRIM(p.num_id)) AS doc_num,
                        cups_norm              AS cups
                    FROM citas c
                    JOIN sis_paci p ON p.autoid = c.autoid
                    JOIN ({cups_subquery}) cp ON cp.id_cita = c.id
                    WHERE LTRIM(RTRIM(p.num_id)) IN ({placeholders_c})
                      AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                      AND CONVERT(date, c.fecha) < CONVERT(date, GETDATE())
                """, doc_list_citas)
                atendidas_set = {
                    (str(r[0] or "").strip(), str(r[1] or "").strip())
                    for r in cur_c.fetchall()
                }

                # 2) Citas futuras → marcar TieneCita con fecha
                cur_c.execute(f"""
                    SELECT
                        LTRIM(RTRIM(p.num_id))  AS doc_num,
                        cups_norm               AS cups,
                        CONVERT(varchar, MIN(c.fecha), 23) AS proxima_cita
                    FROM citas c
                    JOIN sis_paci p ON p.autoid = c.autoid
                    JOIN ({cups_subquery}) cp ON cp.id_cita = c.id
                    WHERE LTRIM(RTRIM(p.num_id)) IN ({placeholders_c})
                      AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                      AND CONVERT(date, c.fecha) >= CONVERT(date, GETDATE())
                    GROUP BY LTRIM(RTRIM(p.num_id)), cups_norm
                """, doc_list_citas)
                citas_map = {
                    (str(r[0] or "").strip(), str(r[1] or "").strip()): str(r[2] or "").strip()
                    for r in cur_c.fetchall()
                }

            data_filtrada = []
            for item in data:
                doc  = str(item["Documento"] or "").replace(" ", "")
                cups = str(item["Cups"] or "").strip()
                if (doc, cups) in atendidas_set:
                    continue  # ya fue atendida → no mostrar
                fecha_c = citas_map.get((doc, cups))
                if fecha_c:
                    item["TieneCita"] = True
                    item["FechaCita"] = fecha_c
                data_filtrada.append(item)
            data = data_filtrada
    except Exception:
        pass  # Si falla la consulta de citas, devolver los datos sin ese filtro

    return JsonResponse({"data": data})


# ── Mantener el código legacy por si se necesita rollback ──────────────────────
def _demanda_inducida_view_legacy(request):

    try:
        with connections['zeussalud'].cursor() as cursor:
            if fecha_desde and fecha_hasta:
                filtro_fecha = "AND o.fecha >= %s AND o.fecha < %s"
                params = [fecha_desde, fecha_hasta]
            elif fecha_desde:
                filtro_fecha = "AND o.fecha >= %s"
                params = [fecha_desde]
            elif fecha_hasta:
                filtro_fecha = "AND o.fecha < %s"
                params = [fecha_hasta]
            else:
                filtro_fecha = "AND o.fecha >= DATEADD(day,-30,GETDATE())"
                params = []

            cursor.execute(f"""
                SELECT
                    CAST(o.numero AS VARCHAR) + '-' + CAST(i.codigo AS VARCHAR) AS IdUnico,
                    CAST(o.numero AS VARCHAR)                                    AS NroOrden,
                    CAST(m.con_estudio AS VARCHAR)                               AS NroAdmision,
                    CONVERT(varchar, o.fecha, 23) + ' ' + ISNULL(o.hora, '00:00')       AS FechaRegistro,
                    ISNULL(p.primer_nom,'') + ' ' + ISNULL(p.segundo_nom,'') + ' ' +
                        ISNULL(p.primer_ape,'') + ' ' + ISNULL(p.segundo_ape,'')        AS NombresPaciente,
                    p.num_id                                                             AS NumeroDocumento,
                    ISNULL(p.telefono, 'No registra')                                   AS TelefonosContacto,
                    e.nombre                                                             AS Entidad,
                    i.codigo                                                             AS Cups,
                    i.detalle                                                            AS DetalleOrden,
                    ISNULL(i.ObservacionItem, '')                                        AS ObservacionItem,
                    ISNULL(med.nombre, 'MÉDICO NO ASIGNADO')                             AS Medico
                FROM ordenes_detalle i
                JOIN ordenes o   ON i.numero_orden = o.numero
                JOIN sis_maes m  ON o.ingreso       = m.con_estudio
                JOIN sis_paci p  ON m.autoid         = p.autoid
                JOIN contratos c ON m.contrato       = c.codigo
                JOIN sis_empre e ON c.empresa        = e.codigo
                LEFT JOIN sis_medi med ON o.cod_med  = med.codigo
                WHERE c.codigo NOT IN (5, 6)
                  AND ISNULL(c.activo, 0) = 1
                  AND (c.fechaf IS NULL OR CAST(c.fechaf AS DATE) >= CAST(GETDATE() AS DATE))
                  AND LEFT(i.codigo, 2) IN ('87', '88', '89', '92')
                  AND EXISTS (
                      SELECT 1 FROM sis_proc_precios spp WITH (NOLOCK)
                      WHERE spp.Cod_manual = CAST(c.manual AS VARCHAR)
                        AND spp.Codigo_proc = i.codigo
                        AND spp.Tipo_proc IN ('256', '312')
                  )
                  AND (
                      UPPER(e.nombre) LIKE '%%SANITAS%%'
                      OR UPPER(e.nombre) LIKE '%%COLSANITAS%%'
                      OR UPPER(e.nombre) LIKE '%%CAPITAL SALUD%%'
                      OR UPPER(e.nombre) LIKE '%%CAPITALSALUD%%'
                      OR UPPER(e.nombre) LIKE '%%FOMAG%%'
                      OR UPPER(e.nombre) LIKE '%%FIDUPREVISORA%%'
                      OR UPPER(e.nombre) LIKE '%%MAGISTERIO%%'
                      OR UPPER(e.nombre) LIKE '%%LA PREVISORA%%'
                      OR UPPER(e.nombre) LIKE '%%FIDEICOMISO%%'
                      OR UPPER(e.nombre) LIKE '%%SALUD TOTAL%%'
                      OR UPPER(e.nombre) LIKE '%%SALUDTOTAL%%'
                  )
                  {filtro_fecha}
            """, params)
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()

        data = []
        for row in rows:
            record = dict(zip(columns, row))
            entidad = record["Entidad"] or ""
            eps_bot = detectar_eps_bot(entidad)
            data.append({
                "Id":          record["IdUnico"],
                "NroOrden":    record["NroOrden"],
                "NroAdmision": record["NroAdmision"],
                "Fecha":       (record["FechaRegistro"] or "").strip(),
                "Paciente":    (record["NombresPaciente"] or "").strip(),
                "Documento":   record["NumeroDocumento"],
                "Telefono":    record["TelefonosContacto"],
                "Entidad":     entidad,
                "EpsBot":      eps_bot,
                "Cups":        record["Cups"],
                "Orden":       record["DetalleOrden"],
                "Observacion": record["ObservacionItem"],
                "Medico":      (record["Medico"] or "").strip(),
                "Estado":      "PENDIENTE",
                # Campos de validación RPA — se enriquecen abajo
                "ValEpsEstado":       "",
                "ValEpsAutorizacion": "",
                "ValEpsVigencia":     "",
                "ValEpsMensaje":      "",
                "ValEpsArchivos":     [],
                # Cita agendada en ZeusSalud — se enriquece abajo
                "TieneCita":  False,
                "FechaCita":  "",
            })

        # Enriquecer con resultados de autorizaciones ya consultadas por los bots
        try:
            from gedocumental.models import AutorizacionRPA
            eps_doc_set = {
                (item["EpsBot"], str(item["Documento"] or "").replace(" ", ""))
                for item in data if item["EpsBot"]
            }
            if eps_doc_set:
                eps_list = list({p[0] for p in eps_doc_set})
                doc_list = list({p[1] for p in eps_doc_set})
                auths = AutorizacionRPA.objects.filter(eps__in=eps_list, doc_num__in=doc_list)
                aut_map = {(a.eps, a.doc_num): a for a in auths}
                for item in data:
                    if not item["EpsBot"]:
                        continue
                    key = (item["EpsBot"], str(item["Documento"] or "").replace(" ", ""))
                    aut = aut_map.get(key)
                    if aut:
                        item["ValEpsEstado"]       = aut.status or ""
                        item["ValEpsVigencia"]     = aut.fecha_vigencia or ""
                        item["ValEpsMensaje"]      = aut.mensaje or ""
                        dc = aut.datos_completos or {}
                        archivos_raw = dc.get("archivos") or dc.get("archivos_descargados", [])
                        # Rutas relativas /api/descarga_fomag/ y /api/adjunto_orden/ viven en Flask
                        for arch in archivos_raw:
                            url = arch.get("url_descarga", "")
                            if url.startswith("/api/"):
                                arch["url_descarga"] = DEMANDA_WEB_URL + url
                        # Cruzar por CUPS para mostrar la autorización específica de esta fila
                        cups_fila = str(item.get("Cups", "")).strip().split("-")[0].strip()
                        import re as _re_aux
                        cups_fila_norm = _re_aux.sub(r"[^0-9A-Za-z]", "", cups_fila).upper()
                        procedimientos_dc = dc.get("procedimientos") or []
                        aut_especifica = ""
                        vig_especifica = ""
                        if cups_fila_norm and procedimientos_dc:
                            for proc in procedimientos_dc:
                                c_proc = _re_aux.sub(r"[^0-9A-Za-z]", "", str(proc.get("cups") or "")).upper()
                                if c_proc and (cups_fila_norm == c_proc or cups_fila_norm in c_proc or c_proc in cups_fila_norm):
                                    raw_consec = str(proc.get("consecutivo") or "").strip()
                                    raw_orden  = str(proc.get("num_orden") or "").strip()
                                    if raw_consec:
                                        aut_especifica = f"#{raw_consec}" + (f" (Orden {raw_orden})" if raw_orden else "")
                                    vig_especifica = str(proc.get("fecha_vigencia") or proc.get("fecha_vencimiento") or "").strip()
                                    break
                        # Si hay procedimientos en caché pero ninguno coincide con este CUPS →
                        # este CUPS no fue autorizado para Neuro, mostrar vacío (no el número de otro CUPS)
                        if cups_fila_norm and procedimientos_dc:
                            item["ValEpsAutorizacion"] = aut_especifica
                        else:
                            item["ValEpsAutorizacion"] = aut_especifica or aut.num_autorizacion or ""
                        if vig_especifica:
                            item["ValEpsVigencia"] = vig_especifica
                        if cups_fila:
                            item["ValEpsArchivos"] = [
                                a for a in archivos_raw
                                if f"CUPS_{cups_fila}" in a.get("url_descarga", "")
                            ]
                        else:
                            item["ValEpsArchivos"] = archivos_raw
        except Exception:
            pass  # Si falla el enriquecimiento, devolver datos sin validación

        # Enriquecer con citas agendadas desde ZeusSalud (mismos CUPS, fecha >= hoy)
        try:
            doc_list_citas = list({str(item["Documento"] or "").replace(" ", "") for item in data if item["Documento"]})
            if doc_list_citas:
                placeholders_c = ", ".join(["%s"] * len(doc_list_citas))
                cups_subquery = """
                    SELECT id_cita,
                        CASE WHEN CHARINDEX('-', LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR)))) > 0
                             THEN LEFT(LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR))),
                                       CHARINDEX('-', LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR)))) - 1)
                             ELSE LTRIM(RTRIM(CAST(id_procedimiento AS VARCHAR)))
                        END AS cups_norm
                    FROM citas_procedimientos
                    UNION ALL
                    SELECT IdCita AS id_cita,
                        LTRIM(RTRIM(CodProcedimiento)) AS cups_norm
                    FROM citas_procedimientos_asuntos
                """
                with connections['zeussalud'].cursor() as cur_c:
                    # 1) Citas ya atendidas (fecha pasada, no canceladas) → excluir del listado
                    cur_c.execute(f"""
                        SELECT DISTINCT
                            LTRIM(RTRIM(p.num_id)) AS doc_num,
                            cups_norm              AS cups
                        FROM citas c
                        JOIN sis_paci p ON p.autoid = c.autoid
                        JOIN ({cups_subquery}) cp ON cp.id_cita = c.id
                        WHERE LTRIM(RTRIM(p.num_id)) IN ({placeholders_c})
                          AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                          AND CONVERT(date, c.fecha) < CONVERT(date, GETDATE())
                    """, doc_list_citas)
                    atendidas_set = {
                        (str(r[0] or "").strip(), str(r[1] or "").strip())
                        for r in cur_c.fetchall()
                    }

                    # 2) Citas futuras → marcar TieneCita con fecha
                    cur_c.execute(f"""
                        SELECT
                            LTRIM(RTRIM(p.num_id))  AS doc_num,
                            cups_norm               AS cups,
                            CONVERT(varchar, MIN(c.fecha), 23) AS proxima_cita
                        FROM citas c
                        JOIN sis_paci p ON p.autoid = c.autoid
                        JOIN ({cups_subquery}) cp ON cp.id_cita = c.id
                        WHERE LTRIM(RTRIM(p.num_id)) IN ({placeholders_c})
                          AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                          AND CONVERT(date, c.fecha) >= CONVERT(date, GETDATE())
                        GROUP BY LTRIM(RTRIM(p.num_id)), cups_norm
                    """, doc_list_citas)
                    citas_map = {
                        (str(r[0] or "").strip(), str(r[1] or "").strip()): str(r[2] or "").strip()
                        for r in cur_c.fetchall()
                    }

                # Excluir ya atendidas y marcar próximas citas
                data_filtrada = []
                for item in data:
                    doc  = str(item["Documento"] or "").replace(" ", "")
                    cups = str(item["Cups"] or "").strip()
                    if (doc, cups) in atendidas_set:
                        continue  # ya fue atendida → no mostrar
                    fecha_c = citas_map.get((doc, cups))
                    if fecha_c:
                        item["TieneCita"] = True
                        item["FechaCita"] = fecha_c
                    data_filtrada.append(item)
                data = data_filtrada
        except Exception:
            pass  # Si falla la consulta de citas, devolver sin ese dato

        return JsonResponse({"data": data})

    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


def _vigencia_expirada(fecha_vigencia_str: str) -> bool:
    """Retorna True si la fecha de vigencia ya pasó. Si no puede parsear, asume vigente."""
    if not fecha_vigencia_str:
        return False
    formatos = [
        "%d/%m/%Y", "%Y-%m-%d", "%m/%d/%Y",
        "%B/%d/%Y", "%b/%d/%Y",                     # enero/14/2027
        "%d-%m-%Y", "%Y/%m/%d",
    ]
    # Normalizar nombres de meses en español a inglés para strptime
    meses_es = {
        "enero": "January", "febrero": "February", "marzo": "March",
        "abril": "April", "mayo": "May", "junio": "June",
        "julio": "July", "agosto": "August", "septiembre": "September",
        "octubre": "October", "noviembre": "November", "diciembre": "December",
    }
    fecha_str = fecha_vigencia_str.strip().lower()
    for es, en in meses_es.items():
        fecha_str = fecha_str.replace(es, en)
    for fmt in formatos:
        try:
            fecha = datetime.strptime(fecha_str, fmt)
            return fecha.date() < datetime.now().date()
        except ValueError:
            continue
    return False


@csrf_exempt
@require_POST
def consultar_autorizacion_view(request):
    """
    Proxy al servicio standalone de demanda inducida para validar EPS.
    Requiere id_zeus en el body (= campo Id de la orden, formato {NroOrden}-{Cups}).
    """
    try:
        body    = json.loads(request.body)
        id_zeus = (body.get("id_zeus") or "").strip()

        if not id_zeus:
            return JsonResponse({"success": False, "error": "id_zeus es requerido"}, status=400)

        payload = json.dumps({"visual": False}).encode()
        req = urllib.request.Request(
            f"{DEMANDA_WEB_URL}/api/validar_eps/{id_zeus}",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            resultado = json.loads(resp.read().decode())

        archivos = resultado.get("archivos") or []
        for arch in archivos:
            url = arch.get("url_descarga", "")
            if url.startswith("/api/"):
                arch["url_descarga"] = DEMANDA_WEB_URL + url
        resultado["archivos"] = archivos

        return JsonResponse(resultado)

    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode())
            err_msg  = err_body.get("error") or err_body.get("message") or f"Error {e.code} del servicio"
        except Exception:
            err_msg = f"Error {e.code} del servicio"
        return JsonResponse({"success": False, "error": err_msg}, status=502)
    except urllib.error.URLError as e:
        return JsonResponse({"success": False, "error": f"Servicio no disponible: {e.reason}"}, status=503)
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)


@csrf_exempt
def guardar_gestion_llamada(request):
    """
    POST /api/v2/demanda-gestion/
    Body JSON: { "orden_id": "...", "observacion": "NO_CONTESTO", "nota": "..." }
    Guarda o actualiza la gestión de llamada para esa orden.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Método no permitido"}, status=405)
    try:
        body = json.loads(request.body)
    except Exception:
        return JsonResponse({"error": "JSON inválido"}, status=400)

    orden_id = (body.get("orden_id") or "").strip()
    if not orden_id:
        return JsonResponse({"error": "orden_id requerido"}, status=400)

    from gedocumental.models import GestionLlamadaDemanda
    usuario = request.user if request.user.is_authenticated else None

    obj, _ = GestionLlamadaDemanda.objects.get_or_create(orden_id=orden_id)
    obj.observacion = body.get("observacion", obj.observacion)
    obj.nota        = body.get("nota", obj.nota)
    obj.usuario     = usuario
    obj.save()

    return JsonResponse({
        "ok": True,
        "orden_id":    obj.orden_id,
        "observacion": obj.observacion,
        "nota":        obj.nota,
        "fecha":       obj.fecha.isoformat() if obj.fecha else None,
    })


# (capacidad_mensual, unidad_de_medida)
# Unidades según hoja GENERAL del Excel de Capacidad Instalada:
#   ESTUDIOS  = citas individuales (TAC, RX, EEG, Poli, Consultas, etc.)
#   ESPACIOS  = espacios de tiempo (cada espacio = slot de duración fija)
#   SERVICIOS = servicios continuos (Monitorizaciones)
_CAPACIDAD_EXCEL = {
    'Ecografías y Doppler':        (1680, 'estudios'),
    'Polisomnografías':             (270,  'estudios'),
    'TAC':                         (1440, 'estudios'),
    'RX':                          (3456, 'estudios'),
    'Aplicación de medicamentos':  (1080, 'estudios'),
    'Electroencefalograma':        (1440, 'estudios'),
    'Consultas':                   (6720, 'estudios'),
    'Bloqueos':                    (6720, 'estudios'),
    'Inyecciones':                 (6720, 'estudios'),
    'Infiltraciones':              (5040, 'estudios'),
    'Monitorizaciones':            (4320, 'servicios'),
    'Procedimientos de fisiatría': (1200, 'espacios'),
    'Potenciales':                  (200, 'estudios'),
    'RESONANCIAS':                 (1080, 'estudios'),
    'PET-CT':                       (280, 'estudios'),
}

def _mapear_servicio_excel(nombre_db):
    n = nombre_db.upper()
    if 'POLI' in n:                                                      return 'Polisomnografías'
    if 'ELECTRO' in n or 'EEG' in n:                                    return 'Electroencefalograma'
    if 'MONITOR' in n or 'VIDEOTELEMETR' in n or 'VIDEO TELEMET' in n:  return 'Monitorizaciones'
    if 'TAC' in n or 'TOMOGR' in n:                                      return 'TAC'
    if 'RX' == n.strip() or 'RAYOS' in n:                               return 'RX'
    if 'RESONAN' in n:                                                   return 'RESONANCIAS'
    if 'PET' in n:                                                       return 'PET-CT'
    if 'ECOGRAF' in n or 'DOPPLER' in n:                                 return 'Ecografías y Doppler'
    if 'POTENCIAL' in n:                                                 return 'Potenciales'
    # Consultas (neurología + fisiatría) → Consultas
    if 'CONSUL' in n:                                                    return 'Consultas'
    # Procedimientos de fisiatría (neuroconducciones, EMG, etc.)
    if 'FISIATR' in n or ('PROCEDIM' in n and 'FISIAT' in n):           return 'Procedimientos de fisiatría'
    if 'MEDIC' in n or 'APLICAC' in n:                                   return 'Aplicación de medicamentos'
    if 'INFILTR' in n:                                                   return 'Infiltraciones'
    if 'BLOQUEO' in n:                                                   return 'Bloqueos'
    if 'INYECC' in n:                                                    return 'Inyecciones'
    # PROCEDIMIENTOS NEUROLOGIA = bloqueos/inyecciones/infiltraciones mezclados sin distinción
    if 'PROCEDIM' in n and 'NEUROLOG' in n:                              return 'Bloqueos'
    return None


@require_GET
def capacidad_instalada_view(request):
    """
    GET /api/v2/gedocumental/capacidad-instalada/?mes=2026-11
    Capacidad real desde ZeusSalud: slots programados vs agendados por consultorio y servicio.
    """
    import calendar as _cal
    desde_param = request.GET.get("desde", "")
    hasta_param = request.GET.get("hasta", "")
    mes_param   = request.GET.get("mes", "")
    try:
        if desde_param and hasta_param and len(desde_param) == 10 and len(hasta_param) == 10:
            fecha_ini = desde_param
            fecha_fin = hasta_param
            year, month = int(fecha_ini[:4]), int(fecha_ini[5:7])
        elif mes_param and len(mes_param) >= 7:
            year, month = int(mes_param[:4]), int(mes_param[5:7])
            fecha_ini = date(year, month, 1).isoformat()
            fecha_fin = date(year, month, _cal.monthrange(year, month)[1]).isoformat()
        else:
            today = date.today()
            year, month = today.year, today.month
            fecha_ini = date(year, month, 1).isoformat()
            fecha_fin = date(year, month, _cal.monthrange(year, month)[1]).isoformat()
    except (ValueError, IndexError):
        today = date.today()
        year, month = today.year, today.month
        fecha_ini = date(year, month, 1).isoformat()
        fecha_fin = date(year, month, _cal.monthrange(year, month)[1]).isoformat()

    try:
        with connections['zeussalud'].cursor() as cur:
            # 1. Capacidad por consultorio
            cur.execute("""
                SELECT
                    con.id                          AS con_id,
                    LTRIM(RTRIM(con.nombre))         AS consultorio,
                    pm.id_sede,
                    COUNT(*)                         AS total_programado,
                    SUM(CASE WHEN pmd.IdCita IS NULL
                              AND ISNULL(pmd.Bloqueado,0)        = 0
                              AND ISNULL(pmd.SinProgramacion,0)  = 0
                         THEN 1 ELSE 0 END)          AS disponibles,
                    SUM(CASE WHEN pmd.IdCita IS NOT NULL
                         THEN 1 ELSE 0 END)          AS agendados,
                    SUM(CASE WHEN ISNULL(pmd.Bloqueado,0) = 1
                         THEN 1 ELSE 0 END)          AS bloqueados
                FROM programacion_medico_detalle pmd
                JOIN programacion_medico pm
                    ON pm.id = pmd.IdProgramacionMedico AND pm.activo = 1
                JOIN programacion_medico_relacion pmr
                    ON pmr.id_programacion = pm.id
                JOIN consultorios con
                    ON con.id = pmr.id_consultorio
                WHERE CAST(pmd.Fecha AS DATE) >= %s
                  AND CAST(pmd.Fecha AS DATE) <= %s
                GROUP BY con.id, con.nombre, pm.id_sede
                ORDER BY pm.id_sede, agendados DESC
            """, [fecha_ini, fecha_fin])
            cols = [c[0] for c in cur.description]
            consultorios = [dict(zip(cols, row)) for row in cur.fetchall()]

            # 2a. Citas activas por servicio (estado no cancelado)
            cur.execute("""
                SELECT
                    sa.id                                       AS asunto_id,
                    LTRIM(RTRIM(sa.nombre))                     AS servicio,
                    ISNULL(c.cod_medi, '')                      AS cod_medi,
                    LTRIM(RTRIM(ISNULL(m.nombre, c.cod_medi)))  AS medico,
                    pm.id_sede,
                    COUNT(*)                                    AS agendados,
                    SUM(CASE WHEN c.estudio IS NOT NULL THEN 1 ELSE 0 END) AS confirmadas
                FROM citas c
                JOIN sis_asunto sa ON sa.id = c.asunto
                JOIN programacion_medico pm
                    ON pm.id_programacion = c.id_programacion AND pm.activo = 1
                LEFT JOIN Medicos m ON m.codigo = c.cod_medi
                WHERE CAST(c.fecha AS DATE) >= %s
                  AND CAST(c.fecha AS DATE) <= %s
                  AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                GROUP BY sa.id, sa.nombre, c.cod_medi, m.nombre, pm.id_sede
                ORDER BY agendados DESC
            """, [fecha_ini, fecha_fin])
            cols2 = [c[0] for c in cur.description]
            servicios = [dict(zip(cols2, row)) for row in cur.fetchall()]

            # 2b. Citas canceladas/incumplidas por servicio
            cur.execute("""
                SELECT
                    LTRIM(RTRIM(sa.nombre)) AS servicio,
                    COUNT(*)               AS canceladas
                FROM citas c
                JOIN sis_asunto sa ON sa.id = c.asunto
                JOIN programacion_medico pm
                    ON pm.id_programacion = c.id_programacion AND pm.activo = 1
                WHERE CAST(c.fecha AS DATE) >= %s
                  AND CAST(c.fecha AS DATE) <= %s
                  AND ISNULL(c.estado, 'P') IN ('C', 'X')
                GROUP BY sa.nombre
            """, [fecha_ini, fecha_fin])
            _canceladas_map = {row[0]: row[1] for row in cur.fetchall()}

            def _cups_split(asunto_like, cups_patterns):
                """Cuenta citas con al menos un CUPS que coincida con los patrones dados."""
                like_clauses = ' OR '.join(
                    f"cp.id_procedimiento LIKE '{p}'" for p in cups_patterns
                )
                cur.execute(f"""
                    SELECT
                        COUNT(DISTINCT c.id),
                        COUNT(DISTINCT CASE WHEN c.estudio IS NOT NULL THEN c.id END)
                    FROM citas c
                    JOIN sis_asunto sa ON sa.id = c.asunto
                    WHERE CAST(c.fecha AS DATE) >= %s
                      AND CAST(c.fecha AS DATE) <= %s
                      AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                      AND sa.nombre LIKE %s
                      AND EXISTS (
                          SELECT 1 FROM citas_procedimientos cp
                          WHERE cp.id_cita = c.id AND ({like_clauses})
                      )
                """, [fecha_ini, fecha_fin, asunto_like])
                row = cur.fetchone()
                return (row[0] or 0, row[1] or 0)

            def _cups_sum_horas(asunto_like, cups_patterns):
                """Suma horas desde el sufijo del CUPS (ej. 891901-12 → 12h por cita)."""
                like_clauses = ' OR '.join(
                    f"cp.id_procedimiento LIKE '{p}'" for p in cups_patterns
                )
                cur.execute(f"""
                    SELECT
                        COUNT(DISTINCT sub.id),
                        ISNULL(SUM(sub.horas), 0),
                        COUNT(DISTINCT CASE WHEN sub.estudio IS NOT NULL THEN sub.id END),
                        ISNULL(SUM(CASE WHEN sub.estudio IS NOT NULL THEN sub.horas ELSE 0 END), 0)
                    FROM (
                        SELECT c.id, c.estudio,
                               MAX(CASE
                                   WHEN CHARINDEX('-', cp.id_procedimiento) > 0
                                   THEN TRY_CAST(SUBSTRING(cp.id_procedimiento,
                                        CHARINDEX('-', cp.id_procedimiento)+1, 10) AS INT)
                                   ELSE 1
                               END) AS horas
                        FROM citas c
                        JOIN sis_asunto sa ON sa.id = c.asunto
                        JOIN citas_procedimientos cp ON cp.id_cita = c.id
                        WHERE CAST(c.fecha AS DATE) >= %s
                          AND CAST(c.fecha AS DATE) <= %s
                          AND ISNULL(c.estado, 'P') NOT IN ('C', 'X')
                          AND sa.nombre LIKE %s
                          AND ({like_clauses})
                        GROUP BY c.id, c.estudio
                    ) sub
                """, [fecha_ini, fecha_fin, asunto_like])
                row = cur.fetchone()
                return (row[0] or 0, row[1] or 0, row[2] or 0, row[3] or 0)
                # (count_citas, horas_ag, count_conf, horas_conf)

            # 2c. Potenciales evocados (dentro de PROCEDIMIENTOS FISIATRIA)
            # 891530: Somatosensoriales | 952301-303: Visuales | 954621/622/626: Auditivos (BAEP)
            _potenciales_ag, _potenciales_conf = _cups_split('%%FISIATR%%', [
                '891530%%', '952301%%', '952302%%', '952303%%',
                '954621%%', '954622%%', '954626%%',
            ])
            # 2d. Infiltraciones (dentro de PROCEDIMIENTOS FISIATRIA)
            _infiltraciones_ag, _infiltraciones_conf = _cups_split('%%FISIATR%%', [
                '86140[1-2]%%',
            ])
            # 2e. Monitorizaciones — suma horas desde sufijo CUPS (891901-12 = 12h, etc.)
            _monitor_citas, _monitor_horas, _monitor_citas_conf, _monitor_horas_conf = _cups_sum_horas('%%ELECTRO%%', [
                '891901%%',
            ])
            # 2f. Inyecciones (toxina botulínica, dentro de PROCEDIMIENTOS NEUROLOGIA)
            _inyecciones_ag, _inyecciones_conf = _cups_split('%%NEUROLOG%%', [
                '861411%%',
            ])

            # Comparativo: capacidad Excel vs agenda sistema por servicio
            from collections import defaultdict
            _agenda       = defaultdict(int)
            _confirmadas  = defaultdict(int)
            _canceladas   = defaultdict(int)
            for s in servicios:
                _agenda[s['servicio']]      += s['agendados']
                _confirmadas[s['servicio']] += s['confirmadas']
            for svc, cnt in _canceladas_map.items():
                _canceladas[svc] += cnt

            _comp = {
                k: {'servicio': k, 'capacidad_excel': cap, 'unidad': unidad,
                    'agendados': 0, 'confirmadas': 0, 'canceladas': 0}
                for k, (cap, unidad) in _CAPACIDAD_EXCEL.items()
            }
            # merge activos con splits por CUPS
            for db_svc, ag in _agenda.items():
                key = _mapear_servicio_excel(db_svc)
                conf = _confirmadas[db_svc]

                if key == 'Procedimientos de fisiatría':
                    pot = min(_potenciales_ag, ag)
                    inf = min(_infiltraciones_ag, ag - pot)
                    rest = ag - pot - inf
                    _comp['Potenciales']['agendados']          += pot
                    _comp['Potenciales']['confirmadas']        += _potenciales_conf
                    _comp['Infiltraciones']['agendados']       += inf
                    _comp['Infiltraciones']['confirmadas']     += _infiltraciones_conf
                    _comp['Procedimientos de fisiatría']['agendados']   += rest
                    _comp['Procedimientos de fisiatría']['confirmadas'] += max(conf - _potenciales_conf - _infiltraciones_conf, 0)

                elif key == 'Electroencefalograma':
                    # Monitorizaciones: en HORAS; EEG residual: citas que no son monitorizaciones
                    _comp['Monitorizaciones']['agendados']       = _monitor_horas
                    _comp['Monitorizaciones']['confirmadas']     = _monitor_horas_conf
                    eeg = ag - min(_monitor_citas, ag)   # resta CITAS (no horas) de monitorizacion
                    _comp['Electroencefalograma']['agendados']   += eeg
                    _comp['Electroencefalograma']['confirmadas'] += max(conf - _monitor_citas_conf, 0)

                elif key == 'Bloqueos':
                    iny = min(_inyecciones_ag, ag)
                    blq = ag - iny
                    _comp['Inyecciones']['agendados']   += iny
                    _comp['Inyecciones']['confirmadas'] += _inyecciones_conf
                    _comp['Bloqueos']['agendados']      += blq
                    _comp['Bloqueos']['confirmadas']    += max(conf - _inyecciones_conf, 0)

                elif key:
                    _comp[key]['agendados']   += ag
                    _comp[key]['confirmadas'] += conf
                else:
                    _comp.setdefault(db_svc, {'servicio': db_svc, 'capacidad_excel': 0, 'unidad': 'estudios',
                                               'agendados': 0, 'confirmadas': 0, 'canceladas': 0})
                    _comp[db_svc]['agendados']   += ag
                    _comp[db_svc]['confirmadas'] += conf
            # merge cancelados
            for db_svc, cant in _canceladas.items():
                key = _mapear_servicio_excel(db_svc)
                dest = key if key else db_svc
                if dest not in _comp:
                    _comp[dest] = {'servicio': dest, 'capacidad_excel': 0, 'unidad': 'estudios',
                                   'agendados': 0, 'confirmadas': 0, 'canceladas': 0}
                _comp[dest]['canceladas'] += cant

            # Pool compartido: Consultas + Bloqueos + Inyecciones comparten agenda
            _POOL_COMPARTIDO = {'Consultas', 'Bloqueos', 'Inyecciones'}
            _CAP_POOL        = 6720
            _CAP_X_SVC       = _CAP_POOL // len(_POOL_COMPARTIDO)  # 2240 cada uno

            # Disponibles reales desde schedule (programacion_medico_detalle)
            # Solo servicios cuya agenda está completamente registrada en el sistema
            # TAC / RX / Resonancias se omiten: solo aparece SEDE 02 (incompleto)
            def _map_consultorio_svc(nombre):
                n = nombre.upper()
                if 'POLI' in n or 'SUENO' in n:          return 'Polisomnografías'
                if 'ELECTRO' in n or 'VIDEOTEL' in n:    return 'Electroencefalograma'
                if 'PET' in n:                            return 'PET-CT'
                if 'ECOGRAF' in n or 'ULTRA' in n:        return 'Ecografías y Doppler'
                if 'ANEST' in n:                          return 'Aplicación de medicamentos'
                if 'FISIAT' in n and 'PROCED' in n:       return 'Procedimientos de fisiatría'
                if 'FISIAT' in n and 'CONSUL' in n:       return '_pool'
                if 'NEUROLOG' in n and 'CONSUL' in n:     return '_pool'
                if 'PROCED' in n and 'NEUROLOG' in n:     return '_pool'
                return None

            _sched_disp = defaultdict(int)
            _sched_pool = 0
            for con in consultorios:
                d = con.get('disponibles') or 0
                k = _map_consultorio_svc(con['consultorio'])
                if k == '_pool':
                    _sched_pool += d
                elif k:
                    _sched_disp[k] += d
            _sched_pool_x_svc = _sched_pool // 3

            # Servicios para los que usamos disponibles reales del schedule
            _USA_SCHED_DISP = {
                'Polisomnografías', 'Ecografías y Doppler', 'PET-CT',
                'Electroencefalograma', 'Procedimientos de fisiatría',
                'Aplicación de medicamentos',
            }

            comparativo = []
            for item in _comp.values():
                svc = item['servicio']
                cap = item['capacidad_excel']
                ag  = item['agendados']
                if svc in _POOL_COMPARTIDO:
                    item['capacidad_excel'] = _CAP_X_SVC
                    item['disponibles']     = _sched_pool_x_svc
                    item['pct_ocupacion']   = round(ag / _CAP_X_SVC * 100, 1) if _CAP_X_SVC else None
                elif svc == 'Monitorizaciones':
                    item['disponibles']   = None   # unidad horas: no comparable con slots
                    item['pct_ocupacion'] = round(ag / cap * 100, 1) if cap else None
                elif svc in _USA_SCHED_DISP and svc in _sched_disp:
                    item['disponibles']   = _sched_disp[svc]
                    item['pct_ocupacion'] = round(ag / cap * 100, 1) if cap else None
                else:
                    item['disponibles']   = max(cap - ag, 0) if cap else None
                    item['pct_ocupacion'] = round(ag / cap * 100, 1) if cap else None
                comparativo.append(item)
            comparativo.sort(key=lambda x: (x['capacidad_excel'] == 0, -(x['agendados'] or 0)))

            # 3. Médicos — slots y citas por consultorio
            cur.execute("""
                SELECT
                    LTRIM(RTRIM(ISNULL(m.nombre, pmd.Medico)))  AS medico,
                    pmd.Medico                                   AS cod_medi,
                    pm.id_sede,
                    LTRIM(RTRIM(con.nombre))                     AS consultorio,
                    COUNT(*)                                     AS slots_totales,
                    SUM(CASE WHEN pmd.IdCita IS NOT NULL
                              AND ISNULL(c.estado,'P') NOT IN ('C','X')
                         THEN 1 ELSE 0 END)                     AS citas_agendadas,
                    SUM(CASE WHEN pmd.IdCita IS NULL
                              AND ISNULL(pmd.Bloqueado,0)       = 0
                              AND ISNULL(pmd.SinProgramacion,0) = 0
                         THEN 1 ELSE 0 END)                     AS slots_disponibles,
                    SUM(CASE WHEN ISNULL(pmd.Bloqueado,0) = 1
                         THEN 1 ELSE 0 END)                     AS slots_bloqueados
                FROM programacion_medico_detalle pmd
                JOIN programacion_medico pm
                    ON pm.id = pmd.IdProgramacionMedico AND pm.activo = 1
                JOIN programacion_medico_relacion pmr
                    ON pmr.id_programacion = pm.id
                JOIN consultorios con
                    ON con.id = pmr.id_consultorio
                LEFT JOIN citas c
                    ON c.id = pmd.IdCita
                LEFT JOIN Medicos m
                    ON m.codigo = pmd.Medico
                WHERE CAST(pmd.Fecha AS DATE) >= %s
                  AND CAST(pmd.Fecha AS DATE) <= %s
                GROUP BY pmd.Medico, m.nombre, pm.id_sede, con.nombre
                ORDER BY citas_agendadas DESC, slots_totales DESC
            """, [fecha_ini, fecha_fin])
            cols_m = [c[0] for c in cur.description]
            medicos = [dict(zip(cols_m, row)) for row in cur.fetchall()]

            # 4. Bloqueados por fecha + consultorio + médico
            cur.execute("""
                SELECT
                    CONVERT(VARCHAR(10), pmd.Fecha, 23)                       AS fecha,
                    LTRIM(RTRIM(con.nombre))                                   AS consultorio,
                    LTRIM(RTRIM(ISNULL(m.nombre, CAST(pmd.Medico AS VARCHAR)))) AS medico,
                    COUNT(*)                                                   AS bloqueados
                FROM programacion_medico_detalle pmd
                JOIN programacion_medico pm
                    ON pm.id = pmd.IdProgramacionMedico AND pm.activo = 1
                JOIN programacion_medico_relacion pmr
                    ON pmr.id_programacion = pm.id
                JOIN consultorios con
                    ON con.id = pmr.id_consultorio
                LEFT JOIN Medicos m
                    ON m.codigo = pmd.Medico
                WHERE CAST(pmd.Fecha AS DATE) >= %s
                  AND CAST(pmd.Fecha AS DATE) <= %s
                  AND ISNULL(pmd.Bloqueado, 0) = 1
                GROUP BY CONVERT(VARCHAR(10), pmd.Fecha, 23), con.nombre, pmd.Medico, m.nombre
                ORDER BY fecha, bloqueados DESC
            """, [fecha_ini, fecha_fin])
            cols3 = [c[0] for c in cur.description]
            bloqueados_detalle = [dict(zip(cols3, row)) for row in cur.fetchall()]

            # 5. Disponibles por fecha + consultorio (solo días con cupos libres)
            cur.execute("""
                SELECT
                    CONVERT(VARCHAR(10), pmd.Fecha, 23) AS fecha,
                    LTRIM(RTRIM(con.nombre))             AS consultorio,
                    pm.id_sede,
                    COUNT(*)                             AS disponibles
                FROM programacion_medico_detalle pmd
                JOIN programacion_medico pm
                    ON pm.id = pmd.IdProgramacionMedico AND pm.activo = 1
                JOIN programacion_medico_relacion pmr
                    ON pmr.id_programacion = pm.id
                JOIN consultorios con
                    ON con.id = pmr.id_consultorio
                WHERE CAST(pmd.Fecha AS DATE) >= %s
                  AND CAST(pmd.Fecha AS DATE) <= %s
                  AND pmd.IdCita IS NULL
                  AND ISNULL(pmd.Bloqueado, 0)       = 0
                  AND ISNULL(pmd.SinProgramacion, 0) = 0
                GROUP BY CONVERT(VARCHAR(10), pmd.Fecha, 23), con.nombre, pm.id_sede
                HAVING COUNT(*) > 0
                ORDER BY fecha, disponibles DESC
            """, [fecha_ini, fecha_fin])
            cols4 = [c[0] for c in cur.description]
            disponibles_detalle = [dict(zip(cols4, row)) for row in cur.fetchall()]

        total_programado = sum(c['total_programado'] for c in consultorios)
        total_agendados  = sum(c['agendados']        for c in consultorios)
        total_disponibles= sum(c['disponibles']      for c in consultorios)
        total_bloqueados = sum(c['bloqueados']        for c in consultorios)

        return JsonResponse({
            "ok":       True,
            "mes":      f"{year:04d}-{month:02d}",
            "fecha_ini": fecha_ini,
            "fecha_fin": fecha_fin,
            "resumen": {
                "total_programado": total_programado,
                "agendados":        total_agendados,
                "disponibles":      total_disponibles,
                "bloqueados":       total_bloqueados,
                "pct_ocupacion": round(total_agendados / total_programado * 100, 1) if total_programado else 0,
            },
            "consultorios":        consultorios,
            "servicios":           servicios,
            "comparativo":         comparativo,
            "medicos":             medicos,
            "bloqueados_detalle":  bloqueados_detalle,
            "disponibles_detalle": disponibles_detalle,
        })

    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


# Mapeo de nombres de especialidad de ZeusSalud al formato exacto que usa Horus2
_ESPEC_HORUS2 = [
    (r"FISICA.{0,10}REHABILIT|REHABILIT.{0,10}FISICA|FISIATR",  "Fisiatria"),
    (r"NEUROLOG.{0,5}PEDIAT|PEDIAT.{0,5}NEUROLOG",               "Neurologia Pediatrica"),
    (r"NEUROCIRUG",                                               "Neurocirugia"),
    (r"NEUROPSICOLOG",                                            "Neuropsicologia"),
    (r"NEUROLOG",                                                 "Neurologia"),
    (r"PEDIATR",                                                  "Pediatria"),
    (r"MEDICINA\s+GENERAL|MED\s*GRAL",                           "Medicina General"),
    (r"ORTOPED",                                                  "Ortopedia"),
    (r"REUMATOLOG",                                               "Reumatologia"),
    (r"ONCOLOG",                                                   "Oncologia"),
]

def _normalizar_especialidad_horus2(nombre: str) -> str:
    """Convierte el nombre de especialidad de ZeusSalud al formato de Horus2."""
    t = (nombre or "").upper().strip()
    import unicodedata
    t = "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")
    for patron, horus_nombre in _ESPEC_HORUS2:
        if re.search(patron, t):
            return horus_nombre
    return nombre  # si no hay match, devolver el original


@csrf_exempt
@require_POST
def fomag_datos_admision_view(request):
    """
    Consulta ZeusSalud para pre-llenar el formulario FOMAG Transcripción Externa.
    Body: { "nro_orden": "22065", "cups": "883512" }
    """
    try:
        body = json.loads(request.body)
    except Exception:
        return JsonResponse({"ok": False, "error": "JSON inválido"}, status=400)

    nro_orden = str(body.get("nro_orden") or "").strip()
    cups = str(body.get("cups") or "").strip().split("-")[0]

    if not nro_orden or not nro_orden.isdigit():
        return JsonResponse({"ok": False, "error": "nro_orden inválido"}, status=400)

    try:
        with connections['zeussalud'].cursor() as cur:
            cur.execute(f"""
                SELECT TOP 1
                    CONVERT(varchar, o.fecha, 23)                AS fecha_orden,
                    ISNULL(med.nombre, '')                       AS medico_nombre,
                    ISNULL(med.cedula, '')                       AS medico_documento,
                    ISNULL(med.registro, '')                     AS medico_registro,
                    ISNULL(CAST(i.cantidad AS INT), 1)           AS cantidad,
                    ISNULL(i.detalle, '')                        AS descripcion_cups,
                    o.cod_med                                    AS cod_med_raw,
                    ISNULL(CAST(o.ingreso AS VARCHAR), '')       AS nro_admision
                FROM ordenes o
                JOIN ordenes_detalle i ON i.numero_orden = o.numero
                JOIN sis_maes m ON o.ingreso = m.con_estudio
                LEFT JOIN sis_medi med ON o.cod_med = med.codigo
                WHERE o.numero = {nro_orden}
                  AND LEFT(LTRIM(RTRIM(CAST(i.codigo AS VARCHAR))), 6) = '{cups[:6]}'
            """)
            row = cur.fetchone()
            if not row:
                return JsonResponse({"ok": False, "error": "Orden no encontrada en ZeusSalud"})
            rec = dict(zip([c[0] for c in cur.description], row))

        # Buscar diagnósticos dinámicamente consultando columnas reales de ZeusSalud
        diagnosticos = []
        try:
            with connections['zeussalud'].cursor() as cur:
                # Detectar columnas que contengan 'diag' en las tablas ordenes y sis_maes
                cur.execute("""
                    SELECT TABLE_NAME, COLUMN_NAME
                    FROM INFORMATION_SCHEMA.COLUMNS
                    WHERE TABLE_NAME IN ('ordenes', 'sis_maes', 'ordenes_detalle')
                      AND LOWER(COLUMN_NAME) LIKE '%diag%'
                    ORDER BY TABLE_NAME, ORDINAL_POSITION
                """)
                cols_diag = [(r[0], r[1]) for r in cur.fetchall()]

            if cols_diag:
                # Construir SELECT dinámico con las columnas detectadas (hasta 3)
                selects = []
                joins_needed = set()
                for tabla, col in cols_diag[:3]:
                    alias = tabla[0].lower()  # 'o' para ordenes, 's' para sis_maes
                    if tabla == 'ordenes':
                        alias = 'o'
                    elif tabla == 'sis_maes':
                        alias = 'm'
                        joins_needed.add('sis_maes')
                    elif tabla == 'ordenes_detalle':
                        alias = 'i'
                        joins_needed.add('ordenes_detalle')
                    selects.append(f"ISNULL(CAST({alias}.{col} AS VARCHAR), '') AS {col}")

                join_clauses = ""
                if 'sis_maes' in joins_needed:
                    join_clauses += " JOIN sis_maes m ON o.ingreso = m.con_estudio"
                if 'ordenes_detalle' in joins_needed:
                    join_clauses += f" JOIN ordenes_detalle i ON i.numero_orden = o.numero AND LEFT(LTRIM(RTRIM(CAST(i.codigo AS VARCHAR))), 6) = '{cups[:6]}'"

                sql_diag = f"""
                    SELECT TOP 1 {', '.join(selects)}
                    FROM ordenes o
                    {join_clauses}
                    WHERE o.numero = {nro_orden}
                """
                with connections['zeussalud'].cursor() as cur:
                    cur.execute(sql_diag)
                    drow = cur.fetchone()
                    if drow:
                        drec = dict(zip([c[0] for c in cur.description], drow))
                        seen = set()
                        diagnosticos = [
                            str(v).strip() for v in drec.values()
                            if v and str(v).strip() and str(v).strip() not in seen and not seen.add(str(v).strip())
                        ]
        except Exception:
            pass  # diagnósticos opcionales; el usuario puede llenarlos manualmente

        # Resolver nombre de especialidad del médico via sis_especialidades
        especialidad = ""
        try:
            cod_med = str(rec.get("cod_med_raw") or "").strip()
            if cod_med:
                with connections['zeussalud'].cursor() as cur:
                    cur.execute(f"""
                        SELECT TOP 1 ISNULL(e.nombre, '')
                        FROM sis_medi m
                        JOIN sis_especialidades e ON CAST(e.codigo AS VARCHAR) = CAST(m.especialidad AS VARCHAR)
                        WHERE m.codigo = {cod_med}
                    """)
                    erow = cur.fetchone()
                    if erow and str(erow[0]).strip():
                        especialidad = _normalizar_especialidad_horus2(str(erow[0]).strip())
        except Exception:
            pass

        return JsonResponse({
            "ok": True,
            "nro_admision": str(rec.get("nro_admision") or "").strip(),
            "nro_orden":    nro_orden,
            "datos": {
                "fecha_orden":      rec.get("fecha_orden", ""),
                "medico_nombre":    rec.get("medico_nombre", ""),
                "medico_documento": rec.get("medico_documento", ""),
                "medico_registro":  rec.get("medico_registro", "").strip(),
                "especialidad":     especialidad,
                "diagnosticos":     diagnosticos,
                "cantidad":         int(rec.get("cantidad") or 1),
                "descripcion_cups": rec.get("descripcion_cups", ""),
            },
        })
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


def _proxy_playground(endpoint: str, body: dict) -> dict:
    payload = json.dumps(body).encode()
    req = urllib.request.Request(
        f"{PLAYGROUND_URL}{endpoint}",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode())


@csrf_exempt
@require_POST
def fomag_autogestion_extraer_view(request):
    """Proxy a playground.py /api/fomag/extraer_orden — extrae datos del PDF de la orden."""
    try:
        body = json.loads(request.body)
        return JsonResponse(_proxy_playground("/api/fomag/extraer_orden", body))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error", f"Error {e.code}")
        except Exception:
            err = f"Error {e.code} del servicio"
        return JsonResponse({"ok": False, "error": err}, status=502)
    except urllib.error.URLError as e:
        return JsonResponse({"ok": False, "error": f"Servicio no disponible: {e.reason}"}, status=503)
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@csrf_exempt
@require_POST
def fomag_autogestion_radicar_view(request):
    """Proxy a playground.py /api/fomag/radicar_transcripcion — radica Transcripción Externa FOMAG."""
    try:
        body = json.loads(request.body)
        result = _proxy_playground("/api/fomag/radicar_transcripcion", body)

        # Si el bot tuvo éxito, actualizar estado en el Flask app (SQLite demanda inducida)
        if result.get("ok"):
            try:
                nro_orden = str(body.get("nro_orden") or "").strip()
                cups = str(body.get("cups") or "").strip().split("-")[0]
                nro_aut = str(result.get("num_autorizacion") or "").strip()
                volante_url = str(result.get("volante_pdf_url") or "").strip()
                volante_nombre = str(result.get("volante_pdf_nombre") or "").strip()
                id_zeus = str(body.get("id_zeus") or "").strip()
                if not id_zeus and nro_orden and cups:
                    id_zeus = f"{nro_orden}-{cups}"
                if id_zeus:
                    archivos = []
                    if volante_url:
                        archivos = [{
                            "tipo": "ORDEN_PDF",
                            "nombre_archivo": volante_nombre or f"volante_fomag_{cups}.pdf",
                            "nombre_original": volante_nombre or f"Orden FOMAG {cups}.pdf",
                            "url_descarga": f"{PLAYGROUND_URL}{volante_url}",
                        }]
                    gestion_body = json.dumps({
                        "id_zeus": id_zeus,
                        "confirmar_autorizacion": True,
                        "num_autorizacion": nro_aut,
                        "estado_cita": "PENDIENTE_CITA_AUT_EPS",
                        "fecha_cita": "",
                        "val_eps_archivos": archivos,
                    }).encode()
                    gestion_req = urllib.request.Request(
                        f"{DEMANDA_WEB_URL}/api/guardar_seguimiento_cita",
                        data=gestion_body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(gestion_req, timeout=15):
                        pass
            except Exception:
                pass  # no bloquear la respuesta si falla el guardado

        return JsonResponse(result)
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error", f"Error {e.code}")
        except Exception:
            err = f"Error {e.code} del servicio"
        return JsonResponse({"ok": False, "error": err}, status=502)
    except urllib.error.URLError as e:
        return JsonResponse({"ok": False, "error": f"Servicio no disponible: {e.reason}"}, status=503)
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@csrf_exempt
def colsanitas_subir_sesion_view(request):
    """Proxy: recibe el storage_state JSON de Colsanitas y lo envía al servicio Flask."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Método no permitido"}, status=405)
    try:
        data = json.loads(request.body)
        payload = json.dumps(data).encode()
        req = urllib.request.Request(
            f"{DEMANDA_WEB_URL}/api/subir_sesion_colsanitas",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read().decode())
        return JsonResponse(result)
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)


@csrf_exempt
def fomag_reparar_archivos_view(request):
    """
    Repara val_eps_archivos en Flask para órdenes radicadas antes del fix.
    GET  ?documento=35493336&cups=890226  → busca el id_zeus y muestra info actual
    POST {documento, cups, volante_url, volante_nombre} → actualiza val_eps_archivos
    """
    try:
        if request.method == "GET":
            documento = request.GET.get("documento", "").strip()
            cups = request.GET.get("cups", "").strip().split("-")[0]
        else:
            body = json.loads(request.body)
            documento = str(body.get("documento") or "").strip()
            cups = str(body.get("cups") or "").strip().split("-")[0]

        if not documento or not cups:
            return JsonResponse({"ok": False, "error": "documento y cups son requeridos"}, status=400)

        # Buscar la orden en Flask
        ordenes_req = urllib.request.urlopen(f"{DEMANDA_WEB_URL}/api/ordenes", timeout=15)
        ordenes_data = json.loads(ordenes_req.read().decode())
        id_zeus = None
        fila_actual = None
        for row in (ordenes_data.get("data") or []):
            doc_row = str(row.get("Documento") or "").strip()
            cups_row = str(row.get("Cups") or "").strip().split("-")[0]
            if doc_row == documento and cups_row == cups:
                id_zeus = row.get("Id")
                fila_actual = row
                break

        if not id_zeus:
            return JsonResponse({"ok": False, "error": f"No se encontró orden doc={documento} cups={cups} en Flask"})

        if request.method == "GET":
            return JsonResponse({"ok": True, "id_zeus": id_zeus, "archivos_actuales": fila_actual.get("ValEpsArchivos"), "estado": fila_actual.get("ValEpsEstado")})

        # POST: actualizar archivos
        body = json.loads(request.body)
        volante_url = str(body.get("volante_url") or "").strip()
        volante_nombre = str(body.get("volante_nombre") or "").strip()
        if not volante_url:
            return JsonResponse({"ok": False, "error": "volante_url es requerido"}, status=400)

        archivos = [{
            "tipo": "ORDEN_PDF",
            "nombre_archivo": volante_nombre or f"volante_fomag_{cups}.pdf",
            "nombre_original": volante_nombre or f"Orden FOMAG {cups}.pdf",
            "url_descarga": f"{PLAYGROUND_URL}{volante_url}" if volante_url.startswith("/") else volante_url,
        }]
        gestion_body = json.dumps({"id_zeus": id_zeus, "val_eps_archivos": archivos}).encode()
        gestion_req = urllib.request.Request(
            f"{DEMANDA_WEB_URL}/api/guardar_seguimiento_cita",
            data=gestion_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(gestion_req, timeout=15) as resp:
            flask_result = json.loads(resp.read().decode())
        return JsonResponse({"ok": True, "id_zeus": id_zeus, "archivos_guardados": archivos, "flask_response": flask_result})

    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=500)
