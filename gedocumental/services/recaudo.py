"""
Verificación del recaudo (cuota moderadora / copago) de una admisión.

La IA lee de la AUTORIZACIÓN (o del validador de derechos de la EPS) las condiciones de pago:
si requiere pago, el tipo de cobro, el valor o porcentaje, la categoría, el tipo de afiliado y si
alguna alerta lo exonera. El sistema lo compara con lo recaudado en SIESA (tabla `pagos`) y, para
Sanitas, con las reglas del contrato.

Reglas Sanitas (EPS005):
  Subsidiado: solo paga el nivel Z (10 % del valor de los servicios).
  Contributivo:
    - Consultas: cuota moderadora según categoría (cotizantes y beneficiarios).
    - Exámenes/estudios: beneficiario → copago (% según categoría);
                         cotizante → cuota moderadora según categoría.
    - Alerta con "EXONERACION PRESTACION": no se cobra.
"""

import logging
import re

from django.db import connections

logger = logging.getLogger(__name__)

EMPRESAS_SANITAS = ('EPS005',)
REGIMEN_CONTRIBUTIVO, REGIMEN_SUBSIDIADO = 1, 2

CUOTA_MODERADORA_SANITAS = {'A': 5000, 'B': 20100, 'C': 52800}
COPAGO_SANITAS = {'A': 11.5, 'B': 17.3, 'C': 23.0}
COPAGO_NIVEL_Z = 10.0
PORCENTAJE_COPAGO_MAXIMO = 50.0

# Zeus TipoAfiliado: 1 Cotizante, 2 Beneficiario, 3 Sustituto de pensión, 4 Pensionado
AFILIADO_ZEUS = {1: 'COTIZANTE', 2: 'BENEFICIARIO', 3: 'COTIZANTE', 4: 'COTIZANTE'}

VALIDAR_TIPO_AFILIADO = False
# Sedación de resonancia/imágenes: siempre va en una admisión aparte de la del estudio, y el copago se cobra
# sobre los dos servicios en una sola de ellas; en esas admisiones no se valida el recaudo (regla 2026-11-19)
# Regla 2026-12-30 (caso 41916): todo lo que tenga que ver con sedación no es hallazgo de recaudo: soporte
# anestésico (998701), cita de SOPORTE SEDACION (asunto 17) aunque no se haya admitido, o autorización que la nombra
CUPS_SEDACION = ('998702', '998701')
ASUNTO_SEDACION = 17
DIAS_PAREJA_SEDACION = 3
_SEDACION_TEXTO = re.compile(r'SEDACI[OÓ]N|SEDAD[OA]\b|ANESTESI', re.IGNORECASE)


def menciona_sedacion(texto) -> bool:
    """El documento (autorización, validador) nombra una sedación o anestesia ('S-SEDACIÓN', 'BAJO SEDACION')."""
    return bool(_SEDACION_TEXTO.search(str(texto or '')))
TOLERANCIA_PESOS = 100   # SIESA redondea el copago a la centena


def _pesos(valor) -> str:
    return f"${int(round(valor)):,}".replace(",", ".")


def _numero(valor):
    """'20.100', '$ 5,000', '11.5', 11.5 → float; '' o texto → None."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    t = str(valor).strip().replace('$', '').replace(' ', '')
    if not t or not re.search(r'\d', t):
        return None
    if re.fullmatch(r'[1-9]\d{0,2}([.,]\d{3})+', t):     # separador de miles ('0.115' no lo es)
        t = re.sub(r'[.,]', '', t)
    t = t.replace(',', '.')
    try:
        return float(re.sub(r'[^\d.]', '', t))
    except ValueError:
        return None


def _opcion(valor) -> str:
    return str(valor or '').upper().strip().replace(' ', '_')


_HORAS_SUFIJO = re.compile(r'^8919\d\d-(\d{1,2})$')          # 891901-12 = videotelemetría de 12 horas
_HORAS_TEXTO = re.compile(r'\b(\d{1,2})\s*HORAS?\b')


def _horas_cups(codigo: str, descripcion: str) -> int | None:
    """Horas de una videotelemetría/monitorización (891901-12, '... 12 HORAS'); None si el CUPS no las indica."""
    codigo, descripcion = (codigo or '').strip().upper(), (descripcion or '').upper()
    m = _HORAS_SUFIJO.match(codigo)
    if not m and codigo.startswith('8919'):
        m = _HORAS_TEXTO.search(descripcion)
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def resumen_servicios(filas) -> tuple[list, int]:
    """
    filas: (descripción, total, cantidad, cups) de los procedimientos de sis_deta.
    Devuelve ([(descripción, total)], sesiones). La videotelemetría en Sanitas Evento se cobra POR HORA: si el
    cargo quedó con menos cantidad que las horas del CUPS (p. ej. cantidad 1 al regenerarse con la de la cita),
    el total y las sesiones se toman por las horas del CUPS (caso 43403: 891901 12 horas, 60.199 la hora,
    copago 17,3 % = 124.973; se esperaba el de una hora, 10.414).
    """
    servicios, sesiones = [], 0
    for fila in filas:
        desc, total, cantidad = fila[0] or '', float(fila[1] or 0), float(fila[2] or 1) or 1.0
        horas = _horas_cups(fila[3] if len(fila) > 3 else '', desc)
        if horas and horas > cantidad:
            total = total / cantidad * horas
            cantidad = float(horas)
        servicios.append((desc, total))
        sesiones += cantidad
    return servicios, int(sesiones)


def datos_recaudo_zeus(estudio: int) -> dict | None:
    """Contrato, régimen, tipo de afiliado, servicios y recaudos válidos de la admisión en Zeus."""
    try:
        with connections['zeussalud'].cursor() as cursor:
            cursor.execute(
                "SELECT c.empresa, c.regimen, c.alias, sp.tipo_afilia "
                "FROM sis_maes sm JOIN contratos c ON c.codigo = sm.contrato "
                "LEFT JOIN sis_paci sp ON sp.autoid = sm.autoid WHERE sm.con_estudio = %s", [estudio])
            fila = cursor.fetchone()
            if not fila:
                return None
            # Solo los PROCEDIMIENTOS: SIESA liquida el copago sobre ellos, no sobre los artículos (medio de
            # contraste, jeringas, catéter...). Caso 34368: 11.5 % de 494.400 + 571.468 = 122.600 cobrado
            cursor.execute(
                "SELECT LTRIM(RTRIM(descripcion)), ISNULL(total, 0), ISNULL(cantidad, 1), "
                "LTRIM(RTRIM(cod_servicio)) FROM sis_deta "
                "WHERE estudio = %s AND ISNULL(LTRIM(RTRIM(TipoItem)), 'Procedimiento') IN ('Procedimiento', '')",
                [estudio])
            servicios, sesiones = resumen_servicios(cursor.fetchall())
            cursor.execute(
                "SELECT UPPER(LTRIM(RTRIM(descripcion))), SUM(valor) FROM pagos "
                "WHERE con_estudio = %s AND activo = 1 GROUP BY UPPER(LTRIM(RTRIM(descripcion)))", [estudio])
            cobros = {d: float(v or 0) for d, v in cursor.fetchall()}
    except Exception as exc:
        logger.warning("No se pudo leer el recaudo de la admisión %s: %s", estudio, exc)
        return None
    return {
        "empresa": (fila[0] or '').strip(),
        "regimen": fila[1],
        "contrato": (fila[2] or '').strip(),
        "afiliado_zeus": AFILIADO_ZEUS.get(fila[3]),
        "servicios": servicios,
        "valor_servicios": sum(t for _, t in servicios),
        "sesiones": sesiones,
        "consultas": [('CONSULTA' in d.upper()) for d, _ in servicios],
        "cuota_moderadora": cobros.get('CUOTA MODERADORA', 0.0),
        "copago": cobros.get('COPAGO', 0.0),
    }


def valores_cuota_moderadora(empresa: str) -> set | None:
    """
    Valores de cuota moderadora que existen para la EPS: en Sanitas los de la categoría; en las demás, los que ya
    se han recaudado como CUOTA MODERADORA en Zeus. None si no se pudo consultar (no se decide nada).
    """
    if empresa in EMPRESAS_SANITAS:
        return {float(v) for v in CUOTA_MODERADORA_SANITAS.values()}
    try:
        with connections['zeussalud'].cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT p.valor FROM pagos p JOIN sis_maes sm ON sm.con_estudio = p.con_estudio "
                "JOIN contratos c ON c.codigo = sm.contrato "
                "WHERE p.activo = 1 AND UPPER(LTRIM(RTRIM(p.descripcion))) = 'CUOTA MODERADORA' AND c.empresa = %s",
                [empresa])
            return {float(v or 0) for (v,) in cursor.fetchall() if v}
    except Exception as exc:
        logger.warning("No se pudieron leer las cuotas moderadoras de %s: %s", empresa, exc)
        return None


def _tipo_por_servicio(z: dict):
    """CUOTA_MODERADORA si todos los servicios son consultas, COPAGO si ninguno lo es; None si hay de ambos."""
    consultas = z["consultas"]
    if consultas and all(consultas):
        return 'CUOTA_MODERADORA'
    if consultas and not any(consultas):
        return 'COPAGO'
    return None


def _esperado_sanitas(z: dict, categoria: str, afiliado: str):
    """(tipo, valor) que debía recaudarse según las reglas de Sanitas, o None si no se puede calcular."""
    if z["regimen"] == REGIMEN_SUBSIDIADO:
        if categoria == 'Z':
            return 'COPAGO', z["valor_servicios"] * COPAGO_NIVEL_Z / 100
        return ('NINGUNO', 0.0) if categoria in ('A', 'B', 'C', '1', '2', '3') else None
    if z["regimen"] != REGIMEN_CONTRIBUTIVO or categoria not in CUOTA_MODERADORA_SANITAS:
        return None
    consultas = z["consultas"]
    if consultas and all(consultas):
        return 'CUOTA_MODERADORA', CUOTA_MODERADORA_SANITAS[categoria]
    if consultas and not any(consultas):
        if afiliado == 'BENEFICIARIO':
            return 'COPAGO', z["valor_servicios"] * COPAGO_SANITAS[categoria] / 100
        if afiliado == 'COTIZANTE':
            return 'CUOTA_MODERADORA', CUOTA_MODERADORA_SANITAS[categoria]
    return None   # consulta y estudio en la misma admisión, o afiliado desconocido


def con_sedacion(estudio) -> bool:
    """
    True si la admisión es de una pareja estudio + sedación (998702/998701): la propia admisión tiene la sedación,
    otra admisión del mismo paciente (no anulada, ±3 días) la tiene, o el paciente tiene una cita de sedación
    (no cancelada ni incumplida, ±3 días). Caso 36888 (resonancia) / 36889 (sedación); 41916 (cita sin admitir).
    """
    try:
        marcas = ', '.join(['%s'] * len(CUPS_SEDACION))
        with connections['zeussalud'].cursor() as cursor:
            cursor.execute(
                "SELECT TOP 1 1 FROM sis_maes actual "
                "JOIN sis_maes m ON m.autoid = actual.autoid AND ISNULL(m.estado, '') <> 'N' "
                "JOIN sis_deta d ON d.estudio = m.con_estudio AND ISNULL(d.ItemRevertido, 0) = 0 "
                f"WHERE actual.con_estudio = %s AND LEFT(LTRIM(d.cod_servicio), 6) IN ({marcas}) "
                "AND ABS(DATEDIFF(day, d.fecha_servicio, "
                "    (SELECT MIN(fecha_servicio) FROM sis_deta WHERE estudio = actual.con_estudio))) <= %s "
                # Cita de sedación del paciente (asunto SOPORTE SEDACION o CUPS de sedación), aunque no se haya
                # admitido ni facturado (caso 41916: la cita de sedación quedó pendiente)
                "UNION ALL "
                "SELECT TOP 1 1 FROM sis_maes actual "
                "JOIN citas c ON c.autoid = actual.autoid AND ISNULL(c.estado, '') NOT IN ('C', 'I') "
                f"WHERE actual.con_estudio = %s AND (c.asunto = %s OR EXISTS (SELECT 1 FROM citas_procedimientos cp "
                f"    WHERE cp.id_cita = c.id AND LEFT(LTRIM(cp.id_procedimiento), 6) IN ({marcas}))) "
                "AND ABS(DATEDIFF(day, c.fecha, actual.fecha_ing)) <= %s",
                [int(estudio), *CUPS_SEDACION, DIAS_PAREJA_SEDACION,
                 int(estudio), ASUNTO_SEDACION, *CUPS_SEDACION, DIAS_PAREJA_SEDACION])
            return cursor.fetchone() is not None
    except Exception as exc:
        logger.warning("No se pudo verificar si %s tiene sedación: %s", estudio, exc)
        return False


def verificar_recaudo(recaudo_doc: dict, estudio) -> tuple[str, str] | None:
    """
    Compara las condiciones de pago leídas del documento con lo recaudado en SIESA.
    Devuelve (tipo_hallazgo, descripción) o None si está bien o no hay datos para decidir.
    """
    if not isinstance(recaudo_doc, dict) or not estudio:
        return None
    if _opcion(recaudo_doc.get('sedacion')) == 'SI' or con_sedacion(estudio):
        return None   # todo lo que tenga que ver con sedación: el copago no se valida (regla 2026-12-30)
    requiere = _opcion(recaudo_doc.get('requiere_pago'))
    tipo_doc = _opcion(recaudo_doc.get('tipo_cobro'))
    valor_doc = _numero(recaudo_doc.get('valor'))
    porcentaje_doc = _numero(recaudo_doc.get('porcentaje'))
    categoria = _opcion(recaudo_doc.get('categoria'))
    afiliado_doc = _opcion(recaudo_doc.get('tipo_afiliado'))
    exonerado = _opcion(recaudo_doc.get('exoneracion')) == 'SI'
    # Fracción en lugar de porcentaje o de pesos ("Recaudo de pago: 0.115" = 11,5 %)
    if valor_doc and valor_doc < 1:
        porcentaje_doc, valor_doc = porcentaje_doc or valor_doc, None
    if porcentaje_doc and porcentaje_doc < 1:
        porcentaje_doc *= 100
    # Un copago nunca es la mitad o más del servicio: "Porcentaje: 100%" con "Valor: 0" (Salud Total) es la
    # cobertura, no el copago
    cobertura = bool(porcentaje_doc and porcentaje_doc >= PORCENTAJE_COPAGO_MAXIMO)
    if cobertura:
        porcentaje_doc = None
    if porcentaje_doc and tipo_doc not in ('CUOTA_MODERADORA', 'COPAGO'):
        tipo_doc = 'COPAGO'
    if (requiere in ('', 'NO_INDICA') and categoria in ('', 'NO_INDICA') and not exonerado
            and valor_doc is None and porcentaje_doc is None):
        return None   # el documento no dice nada del pago

    z = datos_recaudo_zeus(int(estudio))
    if not z or z["regimen"] not in (REGIMEN_CONTRIBUTIVO, REGIMEN_SUBSIDIADO):
        return None
    cm, cp = z["cuota_moderadora"], z["copago"]
    cobrado = cm + cp
    cobrado_txt = " y ".join(t for t in (f"cuota moderadora {_pesos(cm)}" if cm else '',
                                          f"copago {_pesos(cp)}" if cp else '') if t) or "nada"
    if (z["empresa"] in EMPRESAS_SANITAS and z["regimen"] == REGIMEN_CONTRIBUTIVO and tipo_doc == 'CUOTA_MODERADORA'
            and valor_doc and not any(abs(valor_doc - v) <= TOLERANCIA_PESOS for v in CUOTA_MODERADORA_SANITAS.values())):
        # Sanitas contributivo: la cuota moderadora solo puede ser 5.000 / 20.100 / 52.800. Otro valor es mala
        # lectura del pantallazo escaneado (caso 37167: "Recaudo de pago: 5000.0" leído como 600); no se usa
        logger.info("Admisión %s: cuota moderadora Sanitas leída %s no es válida; se ignora", estudio, valor_doc)
        valor_doc = None
    if z["empresa"] in EMPRESAS_SANITAS or 'SANITAS' in z["contrato"].upper():
        # Sanitas (todos los contratos): el tipo de afiliado está en la pestaña MP de la plataforma, que no
        # sale en el pantallazo de la autorización; lo que lea la IA no es confiable y vale lo de Zeus
        afiliado_doc = ''
    afiliado = afiliado_doc if afiliado_doc in ('COTIZANTE', 'BENEFICIARIO') else z["afiliado_zeus"]
    notas = []
    # Por ahora no se marca como hallazgo la diferencia de tipo de afiliado (cotizante/beneficiario) entre la
    # autorización y Zeus en ninguna EPS (VALIDAR_TIPO_AFILIADO = True para volver a activarlo)
    if (VALIDAR_TIPO_AFILIADO and afiliado_doc in ('COTIZANTE', 'BENEFICIARIO') and z["afiliado_zeus"]
            and afiliado_doc != z["afiliado_zeus"]):
        notas.append(f"Tipo de afiliado en Zeus {z['afiliado_zeus'].lower()}, la autorización dice "
                     f"{afiliado_doc.lower()}")

    # 1. No requiere pago (dice "no requiere pago", recaudo 0, o alerta de exoneración).
    # Un porcentaje o valor mayor a 0 prevalece sobre otro campo en 0
    # (ej. "Valor pesos pago compartido: 0.0" con "Porcentaje Copago: 11.5").
    con_cobro = bool(porcentaje_doc or valor_doc)
    if exonerado and con_cobro:
        # "Exoneración" con condición de pago Copago y porcentaje (caso 39088, Sanitas: "Copago", "Recaudo de pago:
        # 0.100", "Porcentaje Copago: 10.0"): la IA marcó una exoneración que el pantallazo contradice; vale el cobro
        logger.info("Admisión %s: exoneración leída con porcentaje/valor de cobro (%s / %s); se ignora la exoneración",
                    estudio, porcentaje_doc, valor_doc)
        exonerado = False
    # Recaudo 0 y porcentaje 0 (Sanitas: "Cuota Moderadora", "Recaudo de pago: 0", "Porcentaje Copago: 0.0"):
    # no se cobra, aunque la IA diga requiere_pago SI por el nombre de la condición de pago
    sin_pago = exonerado or (not con_cobro and (requiere == 'NO'
                                                or (valor_doc == 0 and (requiere != 'SI' or cobertura
                                                                        or porcentaje_doc == 0))))
    if sin_pago:
        if (not exonerado and z["empresa"] in EMPRESAS_SANITAS and tipo_doc == 'COPAGO' and cp > TOLERANCIA_PESOS
                and any(abs(cp - z["valor_servicios"] * p / 100) <= TOLERANCIA_PESOS for p in COPAGO_SANITAS.values())):
            # La autorización dice "Copago" y lo cobrado es justo un porcentaje de Sanitas (11.5/17.3/23 %) del
            # valor de los servicios: la IA leyó mal el pantallazo ("Recaudo de pago: 0.173" partido por el
            # salto de página), no es un cobro indebido
            return ('INFORMACION', notas[0]) if notas else None
        if cobrado > TOLERANCIA_PESOS:
            motivo = "una alerta de exoneración" if exonerado else "que no requiere pago"
            return 'RECAUDO', "; ".join([f"Se recaudó {cobrado_txt}, pero la autorización indica {motivo}"] + notas)
        return ('INFORMACION', notas[0]) if notas else None

    # 2. Lo que debía cobrarse: lo que dice el documento o, en Sanitas, las reglas del contrato
    esperado_tipo, esperado_valor = None, None
    if tipo_doc in ('CUOTA_MODERADORA', 'COPAGO'):
        esperado_tipo = tipo_doc
        if valor_doc:
            esperado_valor = valor_doc
        elif porcentaje_doc and tipo_doc == 'COPAGO':
            esperado_valor = z["valor_servicios"] * porcentaje_doc / 100
    if z["empresa"] in EMPRESAS_SANITAS:
        regla = _esperado_sanitas(z, categoria, afiliado)
        if regla:
            if esperado_tipo is None:
                esperado_tipo = regla[0]
            if esperado_valor is None and regla[0] == esperado_tipo:
                esperado_valor = regla[1]
    if esperado_tipo is None:
        return ('INFORMACION', notas[0]) if notas else None

    nombre = {'CUOTA_MODERADORA': 'cuota moderadora', 'COPAGO': 'copago'}
    cat_txt = f" (categoría {categoria})" if categoria in ('A', 'B', 'C', 'Z') else ''
    debia = nombre.get(esperado_tipo, '') + (f" de {_pesos(esperado_valor)}" if esperado_valor else '') + cat_txt

    if esperado_tipo == 'NINGUNO':
        if cobrado > TOLERANCIA_PESOS:
            return 'RECAUDO', "; ".join([f"Se recaudó {cobrado_txt}; según la categoría{cat_txt} no "
                                         f"corresponde cobro"] + notas)
        return ('INFORMACION', notas[0]) if notas else None
    if cobrado <= TOLERANCIA_PESOS:
        return 'RECAUDO', "; ".join([f"No se recaudó; debía cobrarse {debia}"] + notas)
    cobrado_tipo = 'CUOTA_MODERADORA' if cm >= cp else 'COPAGO'
    # En todas las EPS (también Sanitas) el tipo lo da el servicio: la cuota moderadora es solo para
    # consultas; procedimientos (RX, RM, TAC, electro…) → copago, aunque la autorización o la regla del
    # cotizante lo llamen cuota moderadora (caso 35775). Se valida solo el valor.
    if cobrado_tipo != esperado_tipo and cobrado_tipo == _tipo_por_servicio(z):
        esperado_tipo = cobrado_tipo
    # Régimen subsidiado: no existe la cuota moderadora, solo el copago. Si la autorización no dice el tipo
    # ("PAGUE ... LA SUMA DE $6.200", Capital Salud) la IA lo supone por ser consulta; registrarlo como copago es
    # lo correcto en la admisión subsidiada y se valida solo el valor (caso 38630)
    if z["regimen"] == REGIMEN_SUBSIDIADO and cobrado_tipo == 'COPAGO' and esperado_tipo == 'CUOTA_MODERADORA':
        esperado_tipo = 'COPAGO'
        debia = nombre['COPAGO'] + (f" de {_pesos(esperado_valor)}" if esperado_valor else '') + cat_txt
    # Consulta cobrada como COPAGO por el mismo valor de la autorización, cuando ese valor no está creado como cuota
    # moderadora en Zeus (Capital Salud contributivo "PAGUE ... $6.200", caso 39559): se registra como copago
    # variable porque no hay cuota moderadora de ese valor; no es hallazgo
    if (cobrado_tipo == 'COPAGO' and esperado_tipo == 'CUOTA_MODERADORA' and cm <= TOLERANCIA_PESOS
            and esperado_valor and abs(cp - esperado_valor) <= TOLERANCIA_PESOS
            and _tipo_por_servicio(z) == 'CUOTA_MODERADORA'):
        creados = valores_cuota_moderadora(z["empresa"])
        if creados is not None and not any(abs(esperado_valor - v) <= TOLERANCIA_PESOS for v in creados):
            logger.info("Admisión %s: consulta cobrada como copago %s; ese valor no es cuota moderadora en Zeus %s",
                        estudio, cp, sorted(creados))
            return ('INFORMACION', notas[0]) if notas else None
    if cobrado_tipo != esperado_tipo:
        return 'RECAUDO', "; ".join([f"Tipo de cobro incorrecto: se recaudó {cobrado_txt}; debía ser {debia}"]
                                    + notas)
    # Valor POR SESIÓN ("PAGUE ... POR CADA SESION $29.800", "VALIDO PARA 2 SESIONES", caso 35301): lo cobrado
    # puede ser el valor de la autorización por las sesiones (cantidad) de la admisión en Zeus
    if (valor_doc and esperado_valor == valor_doc and cobrado > valor_doc + TOLERANCIA_PESOS
            and any(abs(cobrado - valor_doc * n) <= TOLERANCIA_PESOS
                    for n in range(2, int(z.get("sesiones") or 1) + 1))):
        return ('INFORMACION', notas[0]) if notas else None
    if esperado_valor and abs(cobrado - esperado_valor) > TOLERANCIA_PESOS:
        return 'RECAUDO', "; ".join([f"Valor recaudado distinto: {cobrado_txt}; debía ser {debia}"] + notas)
    return ('INFORMACION', notas[0]) if notas else None
