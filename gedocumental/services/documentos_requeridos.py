"""
Documentos que el admisionista debe cargar en cada admisión, según el contrato (regla única para la pestaña
"Documentos faltantes", la bandeja de Cuentas Médicas y Gestión de facturación).

  Capital Salud, Compensar, Ejército, FOMAG, Multisalud, Oncolife, Policía, Salud Total, Sanitas
  (y por defecto cualquier otro contrato) .......... ORDEN + AUTORIZACION + COMPROBANTE
  Colsanitas ....................................... AUTORIZACION + COMPROBANTE; ORDEN solo en consultas
  IPS Consultorio y Equipo Interdisciplinario
  (la orden viene en la autorización) .............. ORDEN o AUTORIZACION + COMPROBANTE
  MRC .............................................. ORDEN + COMPROBANTE (no lleva autorización)
  IPS Solimed ...................................... solo COMPROBANTE (orden y autorización no son obligatorias)
  Bolívar Póliza ................................... ORDEN + COMPROBANTE (no requiere autorización)
  Previsora SOAT, Mundial SOAT y AXA Colpatria ..... ORDEN + COMPROBANTE (no requiere autorización)
  Confianza IPS .................................... ORDEN + COMPROBANTE (no requiere autorización)
  Particular ....................................... no se validan documentos
  Admisión solo de anestesiología (890226, 890326,
  998701, 998702) ................................. no se exigen documentos (complemento de la resonancia)
  Admisión exonerada por directriz (tabla
  admision_sin_documentos, comando exonerar_documentos) no se exigen documentos (el RESULTADO sí)

El RESULTADO no está aquí: lo carga la coordinación médica.
"""

import logging
import unicodedata

from django.db import connections

from gedocumental.services.validacion_paciente import SQL_SOLO_SEDACION

ORDEN, AUTORIZACION, COMPROBANTE = 'ORDEN', 'AUTORIZACION', 'COMPROBANTE'
# Contratos en los que la orden viene en el mismo documento que la autorización: basta con cualquiera de los dos
CONTRATOS_ORDEN_O_AUTORIZACION = ('IPS CONSULTORIO', 'EQUIPO INTERDISCIPLINARIO')
# Contratos en los que la orden y la autorización NO son obligatorias: solo el comprobante (regla 2026-11-19)
CONTRATOS_SOLO_COMPROBANTE = ('SOLIMED',)
# Contratos que no requieren autorización (ni el documento ni el número en SIESA), como MRC (regla 2026-11-19)
# Previsora SOAT: no requiere autorización (regla 2026-12-02, caso 39020). Ojo: FOMAG se llama "...FIDUCIARIA LA
# PREVISORA" y sí la exige; Bolívar SOAT también la exige (solo Bolívar Póliza no)
CONTRATOS_SIN_AUTORIZACION = ('BOLIVAR POLIZA', 'COLMEDICA LINEA ZAFIRO', 'COLSANITAS PLAN INTEGRAL',
                              'AXA COLPATRIA', 'PREVISORA SOAT',
                              'MUNDIAL SOAT',    # Mundial SOAT: solo orden (regla 2026-12-30, caso 41339)
                              'CONFIANZA IPS')   # Confianza IPS: solo orden (regla 2026-12-28)
# Colsanitas: contratos en que la consulta de PRIMERA VEZ no requiere orden (el control sí)
COLSANITAS_SIN_ORDEN_PRIMERA_VEZ = ('COLSANITAS PLAN INTEGRAL',)
UFUNCIONAL_CONSULTA = 1   # CONSULTA EXTERNA en Zeus


def _plano(texto) -> str:
    return unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode().upper()


def es_particular(contrato: str) -> bool:
    """
    Contrato PARTICULAR (tarifa plena, descuentos, bono, liga): el paciente paga. Sus admisiones solo cargan
    documentos: no se revisan con IA, no pasan por Cuentas Médicas ni por la validación de resultados.
    """
    return 'PARTICULAR' in _plano(contrato)


def admisiones_particulares(admision_ids) -> set:
    """Admisiones (con_estudio) de un contrato particular, según ZeusSalud."""
    return {adm for adm, d in datos_admisiones(admision_ids).items() if es_particular(d['contrato'])}


def admisiones_excluidas(admision_ids) -> set:
    """Admisiones que solo cargan documentos o ya no aplican: particulares y anuladas en SIESA."""
    return {adm for adm, d in datos_admisiones(admision_ids).items() if d['anulada'] or es_particular(d['contrato'])}


def admisiones_sin_documentos(admision_ids) -> set:
    """Admisiones que por directriz se cargan sin orden, autorización ni comprobante (AdmisionSinDocumentos)."""
    from gedocumental.models import AdmisionSinDocumentos
    ids = [int(i) for i in admision_ids if i]
    salida = set()
    try:
        for i in range(0, len(ids), 1000):
            salida.update(AdmisionSinDocumentos.objects.filter(AdmisionId__in=ids[i:i + 1000])
                          .values_list('AdmisionId', flat=True))
    except Exception as exc:
        # Tabla aún no creada (falta el migrate 0014, o copia local de la base): nadie está exonerado
        logging.getLogger(__name__).warning("No se pudo leer admision_sin_documentos: %s", exc)
        return set()
    return salida


def requisitos(contrato: str, es_consulta: bool, primera_vez: bool = False, sedacion: bool = False) -> list[tuple[str, ...]]:
    """
    primera_vez: consulta de primera vez (CUPS 8902xx); Colsanitas Plan Integral no pide orden en ellas.
    sedacion: la admisión solo factura anestesiología (consulta, soporte anestésico o sedación): no exige documentos.
    Lista de requisitos; cada uno es una tupla de tipos alternativos (basta con tener uno de ellos).
    Ej. IPS Consultorio: [('ORDEN', 'AUTORIZACION'), ('COMPROBANTE',)].
    """
    c = _plano(contrato)
    if sedacion or es_particular(c):
        return []
    if any(n in c for n in CONTRATOS_SOLO_COMPROBANTE):
        return [(COMPROBANTE,)]
    sin_autorizacion = any(n in c for n in CONTRATOS_SIN_AUTORIZACION)
    if 'COLSANITAS' in c:
        # Plan Integral: la consulta de primera vez no requiere orden; el control sí (regla 2026-11-19)
        pide_orden = es_consulta and not (primera_vez and any(n in c for n in COLSANITAS_SIN_ORDEN_PRIMERA_VEZ))
        return (([(ORDEN,)] if pide_orden else []) + ([] if sin_autorizacion else [(AUTORIZACION,)])
                + [(COMPROBANTE,)])
    if any(n in c for n in CONTRATOS_ORDEN_O_AUTORIZACION):
        return [(ORDEN, AUTORIZACION), (COMPROBANTE,)]
    if 'MRC' in c or sin_autorizacion:
        return [(ORDEN,), (COMPROBANTE,)]
    return [(ORDEN,), (AUTORIZACION,), (COMPROBANTE,)]


def faltantes(contrato: str, es_consulta: bool, tipos_cargados, primera_vez: bool = False,
              sedacion: bool = False) -> list[str]:
    """Requisitos sin cumplir, para mostrar: ['ORDEN', 'ORDEN o AUTORIZACION', ...]."""
    tipos = {(t or '').upper() for t in tipos_cargados}
    return [' o '.join(r) for r in requisitos(contrato, es_consulta, primera_vez, sedacion) if not tipos & set(r)]


def cumple(contrato: str, es_consulta: bool, tipos, primera_vez: bool = False, sedacion: bool = False) -> bool:
    """True si los tipos dados (cargados, o aprobados por la IA) cubren todos los requisitos."""
    return not faltantes(contrato, es_consulta, tipos, primera_vez, sedacion)


def documento_no_exigido(admision_id, tipo_documento: str, datos: dict | None = None) -> bool:
    """
    True si la ORDEN o la AUTORIZACION no la exige el contrato para esa admisión (Colsanitas Plan Integral en consulta
    de primera vez sin orden, MRC o Bolívar Póliza sin autorización, exonerada por directriz...). Lo que se cargue en
    ese espacio no se valida: el hallazgo no aplica (caso 16218: "Acta Julio" cargada como orden de una consulta
    de primera vez de Plan Integral). datos: la fila de datos_admisiones si ya se tiene.
    """
    tipo = (tipo_documento or '').strip().upper()
    if tipo not in (ORDEN, AUTORIZACION) or not admision_id:
        return False
    try:
        d = datos if datos is not None else datos_admisiones([admision_id]).get(int(admision_id))
    except Exception as exc:
        logging.getLogger(__name__).warning("No se pudo consultar si %s es exigida en la admisión %s: %s", tipo,
                                            admision_id, exc)
        return False
    if not d:
        return False
    if d.get('sin_documentos'):
        return True
    exigidos = {t for grupo in requisitos(d['contrato'], d['es_consulta'], d['primera_vez'], d['sedacion'])
                for t in grupo}
    return tipo not in exigidos


def datos_admisiones(admision_ids) -> dict:
    """
    {admisión: {'contrato', 'es_consulta', 'primera_vez', 'sedacion', 'anulada', 'sin_documentos'}} desde ZeusSalud.
    sin_documentos: exonerada por directriz (no exige orden, autorización ni comprobante). primera_vez: tiene consulta
    de primera vez (CUPS 8902xx) y ninguna de control (8903xx), sin contar cargos revertidos. Una admisión ANULADA en SIESA (el paciente
    canceló y no se hizo el examen) no exige documentos ni pasa por Cuentas Médicas.
    """
    ids = [int(i) for i in admision_ids if i]
    resultado = {}
    with connections['zeussalud'].cursor() as cursor:
        for i in range(0, len(ids), 1000):
            bloque = ids[i:i + 1000]
            cursor.execute(
                f"""SELECT sm.con_estudio,
                           LTRIM(RTRIM(ISNULL(NULLIF(LTRIM(RTRIM(c.alias)), ''), ISNULL(c.nombre, '')))),
                           sm.ufuncional, ISNULL(sm.estado, ''),
                           CASE WHEN EXISTS (SELECT 1 FROM sis_deta d WHERE d.estudio = sm.con_estudio
                                             AND ISNULL(d.ItemRevertido, 0) = 0
                                             AND LEFT(LTRIM(d.cod_servicio), 4) = '8902')
                                 AND NOT EXISTS (SELECT 1 FROM sis_deta d WHERE d.estudio = sm.con_estudio
                                             AND ISNULL(d.ItemRevertido, 0) = 0
                                             AND LEFT(LTRIM(d.cod_servicio), 4) = '8903')
                                THEN 1 ELSE 0 END,
                           CASE WHEN {SQL_SOLO_SEDACION} THEN 1 ELSE 0 END
                    FROM sis_maes sm LEFT JOIN contratos c ON sm.contrato = c.codigo
                    WHERE sm.con_estudio IN ({', '.join(str(x) for x in bloque)})""")
            for estudio, contrato, ufuncional, estado, primera_vez, sedacion in cursor.fetchall():
                resultado[int(estudio)] = {'contrato': contrato or '', 'sedacion': bool(sedacion),
                                           'es_consulta': ufuncional == UFUNCIONAL_CONSULTA,
                                           'primera_vez': bool(primera_vez),
                                           'anulada': (estado or '').strip().upper() == 'N'}
    exoneradas = admisiones_sin_documentos(resultado)
    for adm, d in resultado.items():
        d['sin_documentos'] = adm in exoneradas
    return resultado
