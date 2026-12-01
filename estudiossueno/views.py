from django.http import JsonResponse
from django.db import connections
from rest_framework import generics
from rest_framework.decorators import api_view

from .models import RegistroEstudioSueno, ESTUDIOS_CHOICES, EQUIPOS_CHOICES
from .serializers import RegistroEstudioSuenoSerializer

# CUPS de sueño registrados en ZeusSalud
CUPS_SUENO = ("891402", "891703", "891704", "891901")

# IDs de asunto de sueño en sis_tipo
ASUNTOS_SUENO = (14, 15, 16)


def _filtrar_registros(params):
    """Registros por rango de fechas y, opcionalmente, por especialista (nombre exacto guardado en el registro)."""
    qs = RegistroEstudioSueno.objects.all()
    fecha_inicio = params.get("fecha_inicio")
    fecha_fin    = params.get("fecha_fin")
    especialista = (params.get("especialista") or "").strip()
    if fecha_inicio:
        qs = qs.filter(fecha_realizacion__gte=fecha_inicio)
    if fecha_fin:
        qs = qs.filter(fecha_realizacion__lte=fecha_fin)
    if especialista:
        qs = qs.filter(especialista__iexact=especialista)
    return qs


class RegistroListCreateView(generics.ListCreateAPIView):
    serializer_class = RegistroEstudioSuenoSerializer

    def get_queryset(self):
        return _filtrar_registros(self.request.query_params)


@api_view(["GET"])
def registros_excel(request):
    """Consolidado en .xlsx con los mismos filtros de la tabla (fechas y especialista)."""
    from io import BytesIO
    from django.http import HttpResponse
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    columnas = [
        ("Fecha realización", 14), ("Equipo", 12), ("Paciente", 34), ("Fecha nacimiento", 14),
        ("Documento", 15), ("Estudio", 28), ("Especialista", 32), ("Entidad", 26), ("Técnico", 30),
        ("Lectura", 9), ("Observaciones", 40),
    ]
    wb = Workbook()
    ws = wb.active
    ws.title = "Consolidado sueño"
    ws.append([c for c, _ in columnas])
    for celda, (_, ancho) in zip(ws[1], columnas):
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="381A73")
        ws.column_dimensions[celda.column_letter].width = ancho
    for r in _filtrar_registros(request.query_params).order_by("fecha_realizacion", "id"):
        ws.append([
            r.fecha_realizacion, r.equipo, r.nombres_completos, r.fecha_nacimiento, r.numero_documento,
            r.estudio_realizado, r.especialista, r.entidad, r.tecnico, "SÍ" if r.lectura_examen else "NO",
            r.observaciones,
        ])
    for fila in ws.iter_rows(min_row=2):
        fila[0].number_format = fila[3].number_format = "dd/mm/yyyy"
        for celda in fila:
            celda.alignment = Alignment(vertical="top", wrap_text=celda.column == 11)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    salida = BytesIO()
    wb.save(salida)
    resp = HttpResponse(salida.getvalue(),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = 'attachment; filename="consolidado_sueno.xlsx"'
    return resp


class RegistroDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset         = RegistroEstudioSueno.objects.all()
    serializer_class = RegistroEstudioSuenoSerializer


@api_view(["GET"])
def get_estudios(request):
    """Lista normalizada de tipos de estudio."""
    data = [{"value": v, "label": l} for v, l in ESTUDIOS_CHOICES]
    return JsonResponse({"success": True, "data": data})


@api_view(["GET"])
def get_equipos(request):
    data = [{"value": v, "label": l} for v, l in EQUIPOS_CHOICES]
    return JsonResponse({"success": True, "data": data})


@api_view(["GET"])
def get_especialistas(request):
    """
    Especialistas de sueño: neurólogos y neuropediatras activos en ZeusSalud.
    """
    try:
        with connections["zeussalud"].cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT
                    m.codigo,
                    LTRIM(RTRIM(m.nombre))       AS nombre,
                    LTRIM(RTRIM(m.especialidad)) AS especialidad
                FROM Medicos m
                WHERE m.especialidad IN (
                    'NEUROLOGIA',
                    'NEUROLOGIA PEDIATRICA'
                )
                ORDER BY 2
                """
            )
            rows = cur.fetchall()

        data = [{"codigo": r[0], "nombre": r[1], "especialidad": r[2]} for r in rows]
        return JsonResponse({"success": True, "data": data})
    except Exception as e:
        return JsonResponse({"success": False, "detail": str(e)}, status=500)


# Códigos de técnicos de sueño confirmados en tabla Medicos de ZeusSalud
CODIGOS_TECNICOS_SUENO = (36, 47, 48, 55, 56, 70, 78)

@api_view(["GET"])
def get_tecnicos(request):
    """
    Técnicos de sueño — lista fija por código en Medicos +
    Yeimi Márquez (solo existe en usuario, no en Medicos).
    Para agregar un nuevo técnico: añadir su código a CODIGOS_TECNICOS_SUENO.
    """
    try:
        with connections["zeussalud"].cursor() as cur:
            codigos_str = ', '.join(str(c) for c in CODIGOS_TECNICOS_SUENO)
            cur.execute(
                f"""
                SELECT m.codigo, LTRIM(RTRIM(m.nombre)) AS nombre,
                       LTRIM(RTRIM(m.especialidad)) AS especialidad
                FROM Medicos m
                WHERE m.codigo IN ({codigos_str})
                UNION ALL
                SELECT 0, LTRIM(RTRIM(u.nombre)), 'AUXILIAR ENFERMERIA'
                FROM usuario u
                WHERE u.nombre LIKE '%YEIMI%MARQUEZ%'
                  AND u.status = '1'
                ORDER BY 2
                """
            )
            rows = cur.fetchall()

        data = [{"codigo": r[0], "nombre": r[1], "especialidad": r[2]} for r in rows]
        return JsonResponse({"success": True, "data": data})
    except Exception as e:
        return JsonResponse({"success": False, "detail": str(e)}, status=500)


@api_view(["GET"])
def get_entidades(request):
    """Lista de entidades/EPS desde sis_empre de ZeusSalud."""
    try:
        with connections["zeussalud"].cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT LTRIM(RTRIM(nombre)) AS nombre
                FROM sis_empre
                WHERE nombre IS NOT NULL AND nombre != ''
                ORDER BY 1
                """
            )
            rows = cur.fetchall()

        data = [{"nombre": r[0]} for r in rows]
        return JsonResponse({"success": True, "data": data})
    except Exception as e:
        return JsonResponse({"success": False, "detail": str(e)}, status=500)


@api_view(["GET"])
def get_pacientes_agenda(request):
    """
    Pacientes con cita agendada para estudios de sueño (CUPS 891703/891704/891901)
    en el rango de fecha indicado.
    fecha_inicio, fecha_fin: YYYY-MM-DD (ambos requeridos)
    """
    fecha_inicio = request.query_params.get("fecha_inicio")
    fecha_fin    = request.query_params.get("fecha_fin")
    if not fecha_inicio or not fecha_fin:
        return JsonResponse(
            {"success": False, "detail": "Se requieren fecha_inicio y fecha_fin"}, status=400
        )

    try:
        placeholders = ",".join(["%s"] * len(CUPS_SUENO))
        with connections["zeussalud"].cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT
                    sm.con_estudio AS admision,
                    LTRIM(RTRIM(
                        COALESCE(sp.primer_nom,'') + ' ' +
                        COALESCE(sp.segundo_nom,'') + ' ' +
                        COALESCE(sp.primer_ape,'') + ' ' +
                        COALESCE(sp.segundo_ape,'')
                    )) AS nombres_completos,
                    sp.fecha_naci                             AS fecha_nacimiento,
                    LTRIM(RTRIM(sp.num_id))                   AS numero_documento,
                    LTRIM(RTRIM(sm.EPSPaciente))              AS entidad,
                    LTRIM(RTRIM(sd.descripcion))              AS descripcion_cups,
                    sd.cups
                FROM sis_maes sm
                JOIN sis_deta sd ON sd.estudio = sm.con_estudio
                LEFT JOIN sis_paci sp ON sm.autoid = sp.autoid
                WHERE CAST(sm.fecha_ing AS DATE) BETWEEN %s AND %s
                  AND sm.estado = 'A'
                  AND sd.cups IN ({placeholders})
                ORDER BY sm.con_estudio
                """,
                [fecha_inicio, fecha_fin, *CUPS_SUENO],
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        return JsonResponse({"success": True, "data": rows})
    except Exception as e:
        return JsonResponse({"success": False, "detail": str(e)}, status=500)
