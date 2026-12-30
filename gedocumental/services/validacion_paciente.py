"""
Validación de datos obligatorios del paciente en ZeusSalud (sis_paci).

No usa IA: compara cada campo contra los catálogos que usa Zeus para RIPS
(spFEVRIPS) y el Resumen Digital de Atención (spRDA_AtencionPaciente):
  - IdentidadGenero  (sismaelm GENERO):  1 Masculino, 2 Femenino, 3 Transgénero, 4 Neutro, 5 No lo declara
  - OrientacionSexual(sismaelm ORINSEX): 1..5  (0 / NULL = sin diligenciar) — NO se valida: no es obligatoria
  - PertenenciaEtnica(sismaelm ETNIA):   1..7  (7 = Ninguna de las anteriores)
  - discapacidad     (sismaelm DISCAP):  1..8  (8 = Sin discapacidad)
  - ZonaTerritorial:                     '01' Urbana, '02' Rural (RDA)
  - zona:                                'U' / 'R' (la que usan los RIPS de spFEVRIPS); basta con una de las dos
  - id_cargo (CIUO):  ocupación; 9998 = hogar/estudiante/jubilado... es válido, 9999 = "no se tiene información"
  - cargo:            texto de la ocupación; la pantalla de citas de SIESA lo guarda aquí y puede dejar id_cargo
                      vacío: basta con que uno de los dos esté diligenciado

Datos de la orden (VariablesDinamicasEntidades del formulario de admisión; Zeus guarda UN valor por
paciente en VariablesDinamicasEntidadesRegistros y lo sobrescribe en cada admisión):
  2 MEDICO QUE ORDENA, 3 IPS QUE ORDENA, 4 FECHA DE ORDENAMIENTO ('AAAA/MM/DD'),
  6 Nivel Educativo (VariablesDinamicasEntidadesOpciones: 1..13, 13 = Ninguno).

"No lo declara", "Ninguna" y "Sin discapacidad" son respuestas válidas: no se marcan.
"""

import logging
from datetime import datetime, timedelta

from django.db import connections

logger = logging.getLogger(__name__)

VARIABLE_MEDICO_ORDENA = 2
VARIABLE_IPS_ORDENA = 3
VARIABLE_FECHA_ORDENAMIENTO = 4
VARIABLE_NIVEL_EDUCATIVO = 6

TELEFONOS_FICTICIOS = {'', '0', '3000000000', '300000000', '30000000', '0000000000'}
DIRECCIONES_FICTICIAS = {'', 'SIN DIRECCION', 'NO TIENE', 'N/A', 'NA', 'NINGUNA'}


def _txt(valor) -> str:
    return (str(valor) if valor is not None else '').strip()


def _entero(valor):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


# Admisión que solo factura anestesiología: consulta de anestesiología (890226 primera vez, 890326 control) y
# soporte anestésico / de sedación (998701, 998702), complementos de la resonancia bajo sedación que se facturan
# aparte. No exige número de autorización ni documentos ni genera hallazgos (reglas 2026-11-20 caso 36991 y
# 2026-11-21 caso 15798)
CUPS_ANESTESIA = ('890226', '890326', '998701', '998702')
CUPS_SEDACION = CUPS_ANESTESIA
SQL_SOLO_SEDACION = (
    "(EXISTS (SELECT 1 FROM sis_deta d WHERE d.estudio = sm.con_estudio AND ISNULL(d.ItemRevertido, 0) = 0"
    " AND LEFT(LTRIM(d.cod_servicio), 6) IN (" + ', '.join(f"'{c}'" for c in CUPS_SEDACION) + "))"
    " AND NOT EXISTS (SELECT 1 FROM sis_deta d WHERE d.estudio = sm.con_estudio AND ISNULL(d.ItemRevertido, 0) = 0"
    " AND LEFT(LTRIM(d.cod_servicio), 6) NOT IN (" + ', '.join(f"'{c}'" for c in CUPS_SEDACION) + ")))")

# Número de autorización completo: en el ENCABEZADO de la admisión (sis_maes.nro_autoriza) Y en CADA servicio
# (sis_deta.autorizacion, pestaña "Autorizaciones / MIPRES" de SIESA), porque la validación de la EPS toma las dos
# (regla del usuario 2026-11-27, caso 37951: encabezado con número y servicios en NULL). Solo los procedimientos
# vigentes: no los revertidos ni los cargos previos del admisionista (fact_externa = 1, SIESA los oculta)
# Solo para las admisiones que ingresan desde esta fecha; las anteriores siguen con la regla de antes (número en la
# admisión O en algún servicio): "las que pasaron así no importa" (usuario 2026-11-27)
FECHA_AUTORIZACION_POR_SERVICIO = '2026-11-27'
SQL_AUTORIZACION_COMPLETA = (
    "(CASE WHEN sm.fecha_ing >= '" + FECHA_AUTORIZACION_POR_SERVICIO + "' THEN"
    # Regla nueva: en el encabezado Y en cada procedimiento vigente
    " CASE WHEN ISNULL(LTRIM(RTRIM(sm.nro_autoriza)), '') NOT IN ('', '0')"
    " AND NOT EXISTS (SELECT 1 FROM sis_deta d WHERE d.estudio = sm.con_estudio AND ISNULL(d.ItemRevertido, 0) = 0"
    " AND ISNULL(d.fact_externa, 0) = 0"
    " AND ISNULL(LTRIM(RTRIM(d.TipoItem)), 'Procedimiento') IN ('Procedimiento', '')"
    " AND ISNULL(LTRIM(RTRIM(d.autorizacion)), '') IN ('', '0')) THEN 1 ELSE 0 END"
    " ELSE"
    # Regla anterior: en el encabezado O en algún servicio
    " CASE WHEN ISNULL(LTRIM(RTRIM(sm.nro_autoriza)), '') NOT IN ('', '0')"
    " OR EXISTS (SELECT 1 FROM sis_deta d WHERE d.estudio = sm.con_estudio AND ISNULL(d.ItemRevertido, 0) = 0"
    " AND ISNULL(LTRIM(RTRIM(d.autorizacion)), '') NOT IN ('', '0')) THEN 1 ELSE 0 END"
    " END = 1)")

CAMPOS_SQL = """
    sm.con_estudio,
    sp.tipo_id, sp.num_id, sp.primer_nom, sp.primer_ape, sp.fecha_naci, sp.sexo,
    sp.IdentidadGenero, sp.OrientacionSexual, sp.PertenenciaEtnica, sp.CodigoComunidadEtnica,
    sp.discapacidad,
    sp.cod_dep, sp.cod_muni, sp.codPaisResidencia, sp.IdPais,
    sp.direccion, sp.telefono, sp.celular,
    sp.ZonaTerritorial, sp.zona, sp.id_cargo, sp.cargo,
    sm.fecha_ing,
""" + ",\n".join(
    f"(SELECT TOP 1 v.Valor FROM VariablesDinamicasEntidadesRegistros v "
    f"WHERE v.IdPaciente = sm.autoid AND v.IdVariableDinamicaEntidad = {variable} ORDER BY v.Id DESC)"
    for variable in (VARIABLE_MEDICO_ORDENA, VARIABLE_IPS_ORDENA, VARIABLE_FECHA_ORDENAMIENTO,
                     VARIABLE_NIVEL_EDUCATIVO)) + """,
    sm.contrato,
    CASE WHEN """ + SQL_AUTORIZACION_COMPLETA + """
              OR """ + SQL_SOLO_SEDACION + """
         THEN 1 ELSE 0 END,
    ISNULL(sm.estado, ''), LTRIM(RTRIM(ISNULL(sm.MotivoAnulacion, '')))
"""

# Número de autorización: Zeus no marca qué contratos lo exigen (todos dicen "ControlNumero"), así que se
# decide con los datos: lo exigen los contratos en que casi todas las admisiones recientes lo tienen
# (Capital Salud, Sanitas Evento, Salud Total...). FOMAG, Sanitas MRC, particulares, convenios IPS o SOAT
# nunca lo llevan y no se marcan. Un contrato nuevo entra solo cuando sus admisiones empiezan a traerlo.
DIAS_CONTRATOS_AUTORIZACION = 90
PORCENTAJE_CONTRATO_CON_AUTORIZACION = 80
MINIMO_ADMISIONES_CONTRATO = 5
_contratos_autorizacion = {'hasta': 0.0, 'codigos': None}

# Contratos que nunca llevan número de autorización, digan lo que digan los datos
CONTRATOS_SIN_AUTORIZACION = ('MRC', 'PARTICULAR')
# Solo admisiones recientes: las antiguas que reciben documentos (radicación) no se marcan
DIAS_ADMISION_AUTORIZACION = 60

SQL_CONTRATOS_CON_AUTORIZACION = """
    SELECT sm.contrato
    FROM sis_maes sm
    JOIN contratos co ON co.codigo = sm.contrato
    WHERE sm.fecha_ing >= DATEADD(day, -%s, GETDATE())
      AND UPPER(co.alias) NOT LIKE '%%MRC%%' AND UPPER(co.alias) NOT LIKE '%%PARTICULAR%%'
      -- IPS Solimed y Bolívar Póliza: no requieren autorización (reglas 2026-11-19)
      AND UPPER(co.alias) NOT LIKE '%%SOLIMED%%' AND UPPER(co.alias) NOT LIKE '%%BOLIVAR POLIZA%%'
      -- Colmédica Línea Zafiro y Colsanitas Plan Integral: tampoco (regla 2026-11-19)
      AND UPPER(co.alias) NOT LIKE '%%COLMEDICA LINEA ZAFIRO%%' AND UPPER(co.alias) NOT LIKE '%%COLSANITAS PLAN INTEGRAL%%'
      AND UPPER(co.alias) NOT LIKE '%%AXA COLPATRIA%%'   -- SOAT (regla 2026-11-19)
      AND UPPER(co.alias) NOT LIKE '%%PREVISORA SOAT%%'   -- no requiere autorización (regla 2026-12-02)
      AND UPPER(co.alias) NOT LIKE '%%CONFIANZA IPS%%'    -- solo orden (regla 2026-12-28)
      AND UPPER(co.alias) NOT LIKE '%%MUNDIAL SOAT%%'     -- solo orden (regla 2026-12-30)
    GROUP BY sm.contrato
    HAVING COUNT(*) >= %s
       AND 100.0 * SUM(CASE WHEN ISNULL(LTRIM(RTRIM(sm.nro_autoriza)), '') NOT IN ('', '0') THEN 1 ELSE 0 END)
           / COUNT(*) >= %s
"""


SIN_AUTORIZACION = "No cuenta con número de autorización en SIESA"
# sis_maes.estado de una admisión anulada en SIESA (ej. el paciente canceló y no se hizo el examen)
ESTADO_ANULADA = 'N'


def estado_autorizacion(consecutivos) -> dict:
    """
    {admisión: 'SIN' | 'CON' | 'NO_APLICA'}: SIN = contrato que exige número de autorización, admisión de los
    últimos DIAS_ADMISION_AUTORIZACION días y sin número en SIESA en el encabezado o en algún servicio
    (SQL_AUTORIZACION_COMPLETA); NO_APLICA = MRC, particular, contrato que no
    la usa, admisión antigua, anulada en SIESA o que solo factura anestesiología (CUPS_ANESTESIA).
    """
    ids = [int(c) for c in consecutivos]
    estados = {}
    limite = datetime.now() - timedelta(days=DIAS_ADMISION_AUTORIZACION)
    exoneradas = _exoneradas(ids)
    with connections['zeussalud'].cursor() as cursor:
        requieren = contratos_con_autorizacion(cursor)
        for i in range(0, len(ids), 500):
            bloque = ids[i:i + 500]
            cursor.execute(
                f"""SELECT sm.con_estudio, sm.contrato, sm.fecha_ing, ISNULL(sm.estado, ''),
                         CASE WHEN {SQL_AUTORIZACION_COMPLETA} THEN 1 ELSE 0 END,
                         CASE WHEN {SQL_SOLO_SEDACION} THEN 1 ELSE 0 END
                    FROM sis_maes sm WHERE sm.con_estudio IN ({', '.join(['%s'] * len(bloque))})""",
                bloque)
            for estudio, contrato, fecha_ing, estado, tiene, solo_sedacion in cursor.fetchall():
                if (contrato not in requieren or not fecha_ing or fecha_ing < limite or solo_sedacion
                        or (estado or '').strip().upper() == ESTADO_ANULADA or int(estudio) in exoneradas):
                    estados[int(estudio)] = 'NO_APLICA'
                else:
                    estados[int(estudio)] = 'CON' if tiene else 'SIN'
    return estados


def _exoneradas(ids) -> set:
    """
    Admisiones exoneradas por directriz (exonerar_documentos): tampoco se les exige el número de autorización en
    SIESA (caso 41619, EEG de Colmédica Línea Esmeralda sin autorización, usuario 2026-12-18).
    """
    from gedocumental.services.documentos_requeridos import admisiones_sin_documentos
    return admisiones_sin_documentos(ids)


def contratos_con_autorizacion(cursor) -> set:
    """Códigos de contrato que exigen número de autorización (se recalcula cada hora)."""
    import time
    if _contratos_autorizacion['codigos'] is None or time.time() > _contratos_autorizacion['hasta']:
        cursor.execute(SQL_CONTRATOS_CON_AUTORIZACION, [DIAS_CONTRATOS_AUTORIZACION, MINIMO_ADMISIONES_CONTRATO,
                                                        PORCENTAJE_CONTRATO_CON_AUTORIZACION])
        _contratos_autorizacion.update(codigos={fila[0] for fila in cursor.fetchall()}, hasta=time.time() + 3600)
    return _contratos_autorizacion['codigos']


def _fecha(valor):
    """'2026/10/21' (formato del formulario de Zeus) o '2026-10-21' → date; None si no es una fecha."""
    for formato in ('%Y/%m/%d', '%Y-%m-%d', '%d/%m/%Y'):
        try:
            return datetime.strptime(_txt(valor)[:10], formato).date()
        except ValueError:
            pass
    return None


def validar_datos_paciente(consecutivo) -> dict | None:
    """
    Devuelve {"completo": bool, "faltantes": [{"campo", "motivo", "obligatorio"}]}
    o None si no se pudo consultar la admisión.
    """
    return validar_datos_pacientes_bulk([consecutivo]).get(int(consecutivo))


def validar_datos_pacientes_bulk(consecutivos) -> dict:
    """{consecutivo: resultado} para varias admisiones (consultas por bloques de 500)."""
    ids = [int(c) for c in consecutivos]
    resultados = {}
    exoneradas = _exoneradas(ids)
    try:
        with connections['zeussalud'].cursor() as cursor:
            requieren = contratos_con_autorizacion(cursor)
            for i in range(0, len(ids), 500):
                bloque = ids[i:i + 500]
                marcadores = ', '.join(['%s'] * len(bloque))
                cursor.execute(
                    f"SELECT {CAMPOS_SQL} FROM sis_maes sm JOIN sis_paci sp ON sp.autoid = sm.autoid "
                    f"WHERE sm.con_estudio IN ({marcadores})",
                    bloque,
                )
                for fila in cursor.fetchall():
                    estado, motivo = fila[-2], fila[-1]
                    if (estado or '').strip().upper() == ESTADO_ANULADA:
                        # Admisión anulada en SIESA (el paciente no se hizo el examen): no se exige nada
                        resultados[int(fila[0])] = {"completo": True, "faltantes": [], "anulada": True,
                                                    "motivo_anulacion": motivo or ''}
                    else:
                        resultados[int(fila[0])] = _evaluar(
                            fila[1:-2], frozenset() if int(fila[0]) in exoneradas else requieren)
    except Exception as exc:
        logger.warning("No se pudo validar datos de pacientes: %s", exc)
    return resultados


def _evaluar(fila, contratos_autorizacion=frozenset()) -> dict:
    (tipo_id, num_id, nombre, apellido, fecha_naci, sexo,
     identidad, orientacion, etnia, comunidad,
     discapacidad,
     cod_dep, cod_muni, pais_res, nacionalidad,
     direccion, telefono, celular,
     zona, zona_rips_raw, id_cargo, cargo,
     fecha_ing, medico_ordena, ips_ordena, fecha_ordenamiento, nivel_educativo,
     contrato, tiene_autorizacion) = fila

    faltantes = []

    def falta(campo, motivo, obligatorio=True):
        faltantes.append({"campo": campo, "motivo": motivo, "obligatorio": obligatorio})

    # Identificación básica
    if not _txt(tipo_id):
        falta("Tipo de documento", "Sin diligenciar")
    if not _txt(num_id):
        falta("Número de documento", "Sin diligenciar")
    if not _txt(nombre):
        falta("Primer nombre", "Sin diligenciar")
    if not _txt(apellido):
        falta("Primer apellido", "Sin diligenciar")
    if fecha_naci is None:
        falta("Fecha de nacimiento", "Sin diligenciar")
    if _txt(sexo).upper() not in ('F', 'M', 'I'):
        falta("Sexo", "Sin diligenciar")

    # Variables sociodemográficas (RIPS / RDA)
    if _entero(identidad) not in (1, 2, 3, 4, 5):
        falta("Identidad de género", "Sin diligenciar")
    if _entero(etnia) not in (1, 2, 3, 4, 5, 6, 7):
        falta("Pertenencia étnica", "Sin diligenciar")
    elif _entero(etnia) == 1 and not _txt(comunidad):
        falta("Comunidad étnica", "Paciente indígena sin comunidad étnica")
    # Zona: basta con cualquiera de los dos campos diligenciado (no se compara si coinciden)
    if _txt(zona) not in ('01', '02') and _txt(zona_rips_raw).upper() not in ('U', 'R'):
        falta("Zona territorial", "Sin diligenciar (Urbana / Rural)")
    if _entero(discapacidad) not in range(1, 9):
        falta("Discapacidad", "Sin diligenciar")
    # Ocupación: el código (id_cargo) o el texto (cargo, el que guarda la pantalla de citas)
    sin_informacion = _txt(id_cargo) == '9999' or 'NO SE TIENE' in _txt(cargo).upper()
    if sin_informacion:
        falta("Ocupación", "Registrada como 'no se tiene información'")
    elif not _txt(id_cargo) and not _txt(cargo):
        falta("Ocupación", "Sin diligenciar")
    if _entero(nivel_educativo) not in range(1, 14):
        falta("Nivel educativo", "Sin diligenciar")

    # Número de autorización (en la admisión Y en cada servicio), en los contratos que lo exigen
    reciente = fecha_ing is None or fecha_ing >= datetime.now() - timedelta(days=DIAS_ADMISION_AUTORIZACION)
    if contrato in contratos_autorizacion and not tiene_autorizacion and reciente:
        falta(SIN_AUTORIZACION, "Diligenciar el número de autorización de la EPS en la admisión y en cada servicio "
                                "(Autorizaciones / MIPRES)")

    # Datos de la orden (formulario de la admisión)
    if not _txt(medico_ordena):
        falta("Médico que ordena", "Sin diligenciar")
    if not _txt(ips_ordena):
        falta("IPS que ordena", "Sin diligenciar")
    fecha_orden = _fecha(fecha_ordenamiento)
    if fecha_orden is None:
        falta("Fecha de ordenamiento", "Sin diligenciar" if not _txt(fecha_ordenamiento) else "Fecha no válida")
    elif fecha_ing and fecha_orden > fecha_ing.date():
        falta("Fecha de ordenamiento", f"Posterior al ingreso ({fecha_orden:%Y/%m/%d})")

    # Residencia
    if not _txt(cod_dep):
        falta("Departamento de residencia", "Sin diligenciar")
    if not _txt(cod_muni):
        falta("Municipio de residencia", "Sin diligenciar")
    if not _txt(pais_res):
        falta("País de residencia", "Sin diligenciar")
    if nacionalidad is None:
        falta("Nacionalidad", "Sin diligenciar")

    # Contacto (recomendado)
    if _txt(direccion).upper() in DIRECCIONES_FICTICIAS:
        falta("Dirección", "Vacía o genérica ('SIN DIRECCION')", obligatorio=False)
    if _txt(telefono) in TELEFONOS_FICTICIOS and not _txt(celular):
        falta("Teléfono", "Vacío o ficticio (3000000000)", obligatorio=False)

    return {"completo": not faltantes, "faltantes": faltantes}
