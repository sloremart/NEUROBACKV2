"""
Seguimiento de hallazgos de la IA SIN volver a llamar a la IA (sin costo de OpenAI).

Cada vez que corre (cron revisar_resultados, o el comando reverificar_hallazgos) toma los hallazgos
pendientes y los cierra cuando el sistema puede comprobar, con reglas fijas, que ya no aplican:

  CORREGIDO  — alguien corrigió el dato en ZeusSalud y ahora coincide con el documento
               (nombre o número de documento del paciente, paciente de la admisión).
  DESCARTADO — validación incorrecta de la IA: el PDF tiene texto y en él está el dato correcto
               (el número de documento o el nombre de Zeus) y NO está lo que la IA dijo haber leído;
               o el comprobante sí tiene la firma; o el RESULTADO sí documenta el CUPS de la admisión.

  DESCARTADO — también: error de escritura del nombre o número en una ORDEN/HC (documento de un tercero)
               cuando la AUTORIZACIÓN de la EPS coincide con Zeus.
               O el nombre/número leído en un documento no lo confirma ningún otro documento de la
               admisión (cada escaneo "dice" algo distinto): es error de lectura, no del paciente.

Las reglas con Zeus se evalúan siempre (no abren el PDF). Las que leen el PDF solo se aplican a PDFs
digitales (todas las páginas con texto): si hay una página escaneada, solo la IA puede volver a leerla
y el hallazgo queda en la lista "requieren IA". Cada PDF se relee como máximo cada
REVERIFICAR_PDF_CADA_HORAS y cada ejecución tiene un tope de tiempo de lectura.
Los hallazgos de recaudo los sigue reverificar_recaudo_con_zeus (ai_revision.py).
"""

import logging
import os
import re
import time
from datetime import timedelta

from gedocumental.services.ai_revision import (
    MAX_PAGINAS_LEER, MIN_CARACTERES_TEXTO, TIPOS_SIN_REVISION_IA, _buscar_palabra, _codigos_cups,
    _consulta_documentada, _diagnostico_como_procedimiento, _detectar_firma_pdf, _es_comprobante, _imagen_documentada, _mismo_codigo_cups, _mismo_paciente,
    _nombre_casi_igual, _separar_pegadas, _misma_palabra, TIPOS_SOLO_PACIENTE, TIPOS_NO_REVISADOS,
    _procedimiento_documentado, _solo_motivo_procedimiento, _solo_procedimiento_adicional, _solo_motivo_contraste, _admision_contrastada, _documento_pide_contraste, _solo_motivo_abdomen_pelvis, _solo_motivo_orden_vencida, _cantidad_documento_en_zeus, _cantidades_esperadas, _cantidad_anotada, _cantidad_cero_leida, _bilateral_cubre,
    _orden_con_mas_cantidad, _orden_aplicacion_medicamento, _consulta_en_orden, _anotacion_texto_igual_zeus, _solo_motivo_cantidad, _hallazgo_horas_como_cantidad, _orden_cubre_zeus, _cantidades_iguales, _procedimiento_libre_particular, _es_particular, _es_anestesia, _autorizacion_soat, _sin_diferencias, _cups_y_cantidades_como_zeus,
    _tokens_nombre, _NO_SON_NOMBRE, _autorizacion_de_mas_con_orden, _autorizacion_aplicacion_de_mas, _autorizacion_de_mas,
    obtener_contexto_admision, cantidades_orden, _clasificar_paciente, _es_recien_nacido, _documento_de_la_mama,
    sin_grupo_inicial,
)
from gedocumental.services.documentos_requeridos import datos_admisiones, documento_no_exigido
from gedocumental.services.ai_revision import _solo_motivo_procedimiento, autorizacion_cubre_cups

logger = logging.getLogger(__name__)

CORREGIDO, DESCARTADO = 'CORREGIDO', 'DESCARTADO'
ACEPTADO = 'ACEPTADO'   # cerrado a mano: el documento sí tiene el error (comando aceptar_hallazgo)
REVERIFICAR_PDF_CADA_HORAS = 24
MAX_SEGUNDOS_PDF = 120          # tope de lectura de PDFs por ejecución
MAX_SEGUNDOS_POR_PDF = 20

_VALOR_DOCUMENTO = re.compile(r"documento '(?P<doc>[^']*)'")
DOC_INCORRECTO = 'Número de documento incorrecto'
NOMBRE_INCORRECTO = 'Nombre del usuario incorrecto'
PACIENTE_NO_CORRESPONDE = 'Paciente no corresponde: documento'
PACIENTE_SIN_DATOS = 'Paciente no corresponde: el documento no contiene'

# Documentos que escribe un tercero (médico u hospital que ordena): un error de escritura en el nombre o
# el número del paciente no lo puede corregir facturación. Si la AUTORIZACIÓN de la EPS coincide con Zeus,
# el error es del tercero y no es hallazgo; si la autorización dice lo mismo que la orden, el error es de Zeus.
TIPOS_DE_TERCEROS = ('ORDEN', 'HCLINICA', 'HCNEURO', 'ADICIONALES')
# Documentos externos (EPS, médico que remite) que confirman el nombre del paciente. El COMPROBANTE, la FACTURA y
# el RESULTADO salen de SIESA y siempre lo traen igual: no confirman nada.
FUENTES_NOMBRE = ('AUTORIZACION', 'ORDEN', 'HCLINICA')


# ── Lectura del PDF (solo texto, sin imágenes ni IA) ─────────────────────────

def texto_pdf(ruta_absoluta: str) -> tuple[str, bool]:
    """
    (texto, completo). completo=False si alguna página no tiene texto (escaneada o foto) o no se pudo
    leer todo: en ese caso el texto NO alcanza para descartar lo que la IA leyó en la imagen.
    """
    if not ruta_absoluta or not ruta_absoluta.lower().endswith('.pdf') or not os.path.exists(ruta_absoluta):
        return '', False
    try:
        import pdfplumber
        textos, completo = [], True
        inicio = time.monotonic()
        with pdfplumber.open(ruta_absoluta) as pdf:
            if len(pdf.pages) > MAX_PAGINAS_LEER:
                completo = False
            for pagina in pdf.pages[:MAX_PAGINAS_LEER]:
                if time.monotonic() - inicio > MAX_SEGUNDOS_POR_PDF:
                    completo = False
                    break
                t = (pagina.extract_text() or '').strip()
                if len(t) < MIN_CARACTERES_TEXTO:
                    completo = False
                textos.append(t)
                if hasattr(pagina, 'close'):
                    pagina.close()
        return '\n'.join(textos), completo
    except Exception as exc:
        logger.warning("No se pudo leer el texto de %s: %s", ruta_absoluta, exc)
        return '', False


def numeros_en_texto(texto: str) -> set:
    """Números de 5+ dígitos del texto, sin separadores de miles ('1.121.978.991' → '1121978991')."""
    plano = re.sub(r'(?<=\d)[.,](?=\d{3}(?!\d))', '', texto or '')
    return set(re.findall(r'\d{5,}', plano)) | set(re.findall(r'\d{5,}', texto or ''))


def _digitos(valor) -> str:
    return re.sub(r'\D', '', str(valor or ''))


def _nombre_en_texto(tokens: list, texto_tokens: list) -> bool:
    return len(tokens) >= 2 and all(_buscar_palabra(t, texto_tokens) for t in tokens)


def _tokens_doc(nombre) -> list:
    return [t for t in _tokens_nombre(nombre) if t not in _NO_SON_NOMBRE]


def _plano(descripcion) -> str:
    import unicodedata
    return unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()


def _solo_motivo_firma(descripcion) -> bool:
    d = _plano(descripcion)
    otros = re.search(r'paciente no|nombre|documento de identidad|identificacion|numero de documento|'
                      r'procedimiento|cups|vencid|fecha|legib|cantidad|autorizacion', d)
    return 'firma' in d and not otros


def _menciona_lateralidad(descripcion) -> bool:
    return bool(re.search(r'derech|izquierd|lateralidad|bilateral', _plano(descripcion)))


def _lateralidad_compatible(texto: str, datos_admision: dict) -> bool:
    """Si los CUPS de la admisión dicen el lado (derecho/izquierdo/bilateral), el documento debe nombrarlo."""
    cups = _plano(' '.join(str(c) for c in (datos_admision.get('cups') or [])))
    doc = _plano(texto)
    lados = [l for l in ('derech', 'izquierd', 'bilateral') if l in cups]
    return all(l in doc for l in lados)


def _numero_parecido(a: str, b: str) -> bool:
    """Mismo número con un error de escritura (dígito cambiado, de más o de menos), no otro número."""
    from difflib import SequenceMatcher
    return (len(a) >= 6 and len(b) >= 6 and abs(len(a) - len(b)) <= 1
            and SequenceMatcher(None, a, b).ratio() >= 0.75)


def _contiene_nombre(leido: str, tokens_zeus: list) -> bool:
    """El nombre del documento tiene más palabras que Zeus y cada palabra de Zeus está en él (o casi igual)."""
    from difflib import SequenceMatcher
    doc = _tokens_doc(leido)
    if not tokens_zeus or len(doc) <= len(tokens_zeus):
        return False
    disponibles = list(doc)
    for z in tokens_zeus:
        igual = _buscar_palabra(z, disponibles) or next(
            (t for t in disponibles if len(t) >= 4 and SequenceMatcher(None, t, z).ratio() >= 0.85), None)
        if igual is None:
            return False
        disponibles.remove(igual)
    return True


def lectura_autorizacion(admision_id, datos_admision: dict) -> dict | None:
    """
    Qué dice del paciente la AUTORIZACIÓN de la admisión, según su última revisión IA:
    {'nombre': ..., 'documento': ...}. Sin hallazgo de paciente pendiente → los datos de Zeus (coincide).
    None si no hay autorización revisada o su hallazgo de paciente no permite saberlo.
    """
    from gedocumental.models import RevisionIA
    r = (RevisionIA.objects.filter(AdmisionId=admision_id, TipoDocumento__iexact='AUTORIZACION',
                                   IdArchivo__isnull=False).order_by('-IdRevision').first())
    return _lectura_de_revision(r, datos_admision) if r else None


def _lectura_de_revision(r, datos_admision: dict) -> dict | None:
    """
    Qué leyó la IA del paciente en una revisión: {'nombre', 'documento'} (None = no se sabe).
    Sin hallazgo de nombre/número → los datos de Zeus (la IA los aceptó). Los hallazgos cerrados conservan
    lo que se leyó, salvo los descartados porque el PDF digital mostró que la IA leyó mal ('El PDF ...').
    """
    zeus = {'nombre': datos_admision.get('paciente') or '', 'documento': _digitos(datos_admision.get('identificacion'))}
    d = r.Descripcion or ''
    if r.TipoHallazgo != 'OK' and re.search(r'Paciente en documento|paciente no coincide', d, re.IGNORECASE):
        return None   # formato antiguo de "otra persona": no dice qué número/nombre leyó
    if (r.TipoHallazgo == 'OK'
            or (r.Resuelta and getattr(r, 'Resolucion', None) not in (DESCARTADO, CORREGIDO, ACEPTADO))
            or (getattr(r, 'Resolucion', None) == DESCARTADO
                and (getattr(r, 'NotaResolucion', '') or '').startswith('El PDF'))
            or not re.search(r'Nombre del usuario incorrecto|Número de documento incorrecto|Paciente no corresponde',
                             d)):
        return zeus
    if ' | ' in d or d.startswith('Paciente no corresponde'):
        return None
    m = _VALOR_DOCUMENTO.search(d)
    if not m:
        return None
    if d.startswith(NOMBRE_INCORRECTO):
        return {'nombre': m.group('doc'), 'documento': None}   # el número no se sabe
    return {'nombre': zeus['nombre'], 'documento': _digitos(m.group('doc'))}


def lecturas_admision(admision_id, datos_admision: dict) -> dict:
    """{IdArchivo: {'tipo', 'nombre', 'documento'}}: lo que leyó la IA del paciente en cada archivo vigente."""
    from gedocumental.models import RevisionIA
    lecturas = {}
    for r in (RevisionIA.objects.filter(AdmisionId=admision_id, IdArchivo__isnull=False)
              .exclude(TipoDocumento__in=TIPOS_SIN_REVISION_IA).order_by('IdArchivo', '-IdRevision')):
        if r.IdArchivo_id in lecturas:
            continue   # solo la última revisión de cada archivo
        lectura = _lectura_de_revision(r, datos_admision)
        lecturas[r.IdArchivo_id] = dict(lectura, tipo=r.TipoDocumento) if lectura else None
    return {k: v for k, v in lecturas.items() if v}


def necesita_autorizacion(tipo_documento: str, descripcion: str) -> bool:
    return ((tipo_documento or '').upper() in TIPOS_DE_TERCEROS
            and (descripcion or '').startswith((DOC_INCORRECTO, NOMBRE_INCORRECTO)))


def necesita_pdf(tipo_documento: str, descripcion: str) -> bool:
    """True si alguna regla de evaluar_hallazgo puede usar el PDF para este hallazgo."""
    d = descripcion or ''
    if d.startswith((DOC_INCORRECTO, NOMBRE_INCORRECTO, PACIENTE_NO_CORRESPONDE, PACIENTE_SIN_DATOS)):
        return True
    if _es_comprobante(tipo_documento) and _solo_motivo_firma(d):
        return True
    if _cantidades_esperadas(d):
        return True
    # "es 1, pero se indica CANTIDAD #8 en el documento": la anotación del PDF se compara con Zeus (caso 37874)
    if _solo_motivo_cantidad(d) and re.search(r'CANTIDAD\s*(?:[:=#]|N[O°º]\.?)?\s*\d', d):
        return True
    # RESULTADO de imagen: la lateralidad se compara contra el CUPS (_lateralidad_compatible), caso 35203
    if (tipo_documento or '').upper() == 'RESULTADO' and _solo_motivo_procedimiento(d):
        return True
    return _solo_motivo_procedimiento(d) and not _menciona_lateralidad(d)



# ── Reglas ───────────────────────────────────────────────────────────────────

def _mismo_largo(leido: str, tokens_zeus: list) -> bool:
    """
    El documento tiene tantas palabras como el nombre de Zeus. Si le faltan (MAIRA JIMENEZ frente a
    YOJEIDIS MARIA JIMENEZ MARTINEZ) o le sobran (Zeus sin el segundo apellido), el nombre está incompleto
    en uno de los dos: no es un error de lectura y el hallazgo se mantiene.
    """
    return len(_separar_pegadas(_tokens_doc(leido), tokens_zeus)) == len(tokens_zeus)


def _una_diferencia_en_orden(palabras: list, tokens_zeus: list) -> bool:
    """
    Las palabras coinciden con las de Zeus en el mismo orden (nombres primero o apellidos primero) salvo
    UNA: SANTANA BEATRIZ / SANTANA BENITO sí; GOMEZ HILDA MARIA / HILDA GOMEZ BAREÑO no.
    """
    n = len(tokens_zeus)
    if len(palabras) != n:
        return False
    for k in range(n):
        rotado = tokens_zeus[k:] + tokens_zeus[:k]
        if sum(1 for a, b in zip(palabras, rotado) if not _misma_palabra(a, b)) == 1:
            return True
    return False


def _variante_confirmada(palabra: str, tokens_zeus: list, otras: list) -> bool:
    """
    True si otros documentos respaldan la palabra que difiere de Zeus: uno la escribe igual, o dos o más
    escriben una variante parecida (≥ 0.8) que tampoco es la de Zeus. Entonces el error es de Zeus.
    """
    from difflib import SequenceMatcher
    parecidas = 0
    for x in otras:
        tokens = _tokens_nombre(x.get('nombre'))
        if _buscar_palabra(palabra, tokens):
            return True
        if any(not _buscar_palabra(t, tokens_zeus) and SequenceMatcher(None, palabra, t).ratio() >= 0.8
               for t in tokens):
            parecidas += 1
    return parecidas >= 2


def _resumen_lecturas(lecturas: list, campo: str) -> str:
    return "; ".join(f"{x.get('tipo', '')}: {x.get(campo)}" for x in lecturas[:4])


def _solo_paciente(leido):
    # Historia clínica y soportes: solo importa que sean del paciente (otra persona sigue siendo hallazgo)
    return (DESCARTADO, "En la historia clínica y los soportes solo se valida que sean del paciente; "
                        f"la diferencia de escritura ('{leido}') no es hallazgo.")


# Palabras genéricas de un procedimiento que no lo distinguen de otro
_PALABRAS_GENERICAS = {'RESONANCIA', 'MAGNETICA', 'TOMOGRAFIA', 'COMPUTADA', 'COMPUTARIZADA', 'RADIOGRAFIA',
                       'ECOGRAFIA', 'ESTUDIO', 'CONSULTA', 'CONTROL', 'PRIMERA', 'SEGUIMIENTO', 'ESPECIALISTA',
                       'SIMPLE', 'CONTRASTE', 'CON', 'SIN', 'POR', 'DEL', 'LOS', 'LAS', 'PARA', 'VEZ'}


def procedimiento_cambio_en_zeus(descripcion: str, datos_admision: dict) -> bool:
    """
    True si el hallazgo de procedimiento se hizo contra un procedimiento que la admisión YA NO tiene en Zeus
    ("admisión 'resonancia magnética de cerebro'" y hoy la admisión es 883210 RM de columna cervical): se
    cambió en SIESA y el archivo debe revisarse de nuevo contra los datos actuales.
    """
    d = descripcion or ''
    citado = re.findall(r"admisi[oó]n(?:\s+esperaba)?\s*'([^']+)'", d, re.IGNORECASE)
    cups = datos_admision.get('cups') or []
    if not citado or not cups or not _solo_motivo_procedimiento(d):
        return False
    actual = set(re.findall(r'[a-z]+', _plano(' '.join(str(c) for c in cups))))
    for texto in citado:
        codigos = _codigos_cups(texto)
        if codigos:   # cita un código: cambió si ya no está en la admisión
            if codigos & {c for x in cups for c in _codigos_cups(str(x).split(' - ')[0])}:
                return False
            continue
        distintivas = [w for w in re.findall(r'[a-z]+', _plano(texto)) if len(w) >= 4 and w.upper() not in _PALABRAS_GENERICAS]
        if not distintivas or any(w in actual for w in distintivas):
            return False
    return True


def evaluar_hallazgo(tipo_documento: str, descripcion: str, datos_admision: dict,
                     texto: str | None = None, firma: bool | None = None,
                     autorizacion: dict | None = None, otras: list | None = None,
                     cantidades: str = '') -> tuple[str, str] | None:
    """
    Decide si un hallazgo pendiente ya no aplica. Devuelve (resolución, nota) o None si sigue abierto.
      texto: texto COMPLETO del PDF (solo PDFs digitales); None si no se leyó o es escaneado.
      firma: resultado de _detectar_firma_pdf (solo comprobantes).
      autorizacion: lectura_autorizacion() de la admisión (para órdenes y HC de terceros).
      otras: lo que leyó la IA del paciente en los DEMÁS documentos de la admisión (lecturas_admision).
      cantidades: las cantidades que leyó la IA en el documento (RevisionIA.Cantidades, '930860:4; 891509:16').
    No toca la base de datos.
    """
    d = (descripcion or '').strip()
    if d and (tipo_documento or '').upper() in TIPOS_NO_REVISADOS:
        return DESCARTADO, "Las historias clínicas y los soportes ADICIONALES no se revisan."
    if d and _autorizacion_soat(tipo_documento, datos_admision):
        return DESCARTADO, "Autorización SOAT (radicado SIRAS): se anexa tal cual y no se valida."
    if d and _es_anestesia(datos_admision):
        return DESCARTADO, ("Admisión de anestesiología (consulta, soporte anestésico o sedación): complemento de la "
                            "resonancia que se factura aparte; sus documentos no se validan.")
    if d and _es_particular(datos_admision):
        return DESCARTADO, "Admisión particular: sus documentos no se validan (el examen se toma con o sin orden)."
    if d and _cups_y_cantidades_como_zeus(d, datos_admision):
        return DESCARTADO, "Los procedimientos y cantidades del hallazgo son los mismos de ZeusSalud."
    if d and ' | ' not in d and _sin_diferencias(d):
        return DESCARTADO, "La IA comparó datos iguales en el documento y la admisión; no hay diferencia."
    if not d or ' | ' in d:
        return None   # varios motivos en un hallazgo: no se cierra por uno solo
    if d.startswith('La autorización trae servicios que no están en la admisión'):
        # Estudio y sedación van siempre en admisiones separadas: no es hallazgo (regla 2026-11-19)
        return DESCARTADO, ("El estudio y la sedación se facturan en admisiones separadas; la autorización de "
                            "la otra admisión no es un error.")
    tipo = (tipo_documento or '').upper()
    id_adm = _digitos(datos_admision.get('identificacion'))
    tokens_adm = _tokens_nombre(datos_admision.get('paciente'))
    m = _VALOR_DOCUMENTO.search(d)
    leido = m.group('doc') if m else ''
    texto_tokens = _tokens_nombre(texto) if texto else []
    numeros = numeros_en_texto(texto) if texto else set()

    if d.startswith(DOC_INCORRECTO) and leido:
        id_doc = _digitos(leido)
        if id_doc and id_doc == id_adm:
            return CORREGIDO, f"ZeusSalud ya tiene el número de documento del archivo ({id_doc})."
        if sin_grupo_inicial(id_doc, id_adm):
            return DESCARTADO, (f"La IA leyó el número sin el primer grupo de miles ({id_doc}); el documento trae "
                                f"el de la admisión ({id_adm}).")
        if tipo in TIPOS_SOLO_PACIENTE:
            return _solo_paciente(leido)
        if (tipo in TIPOS_DE_TERCEROS and autorizacion and id_adm and _numero_parecido(id_doc, id_adm)
                and autorizacion.get('documento') == id_adm):
            return DESCARTADO, (f"Error de escritura del número en el documento del tercero ({id_doc}); "
                                f"la autorización de la EPS coincide con ZeusSalud ({id_adm}).")
        if otras and id_adm and _numero_parecido(id_doc, id_adm):
            conocidas = [x for x in otras if x.get('documento')]
            parecidos = [x for x in conocidas if x['documento'] != id_adm and _numero_parecido(x['documento'], id_doc)]
            if conocidas and not any(x['documento'] == id_doc for x in conocidas) and len(parecidos) < 2:
                return DESCARTADO, (f"Ningún otro documento de la admisión tiene el número {id_doc} "
                                    f"({_resumen_lecturas(conocidas, 'documento')}); ZeusSalud: {id_adm}. "
                                    "Error de lectura del escaneo o de escritura de un solo documento.")
        if texto and id_adm and id_adm in numeros and id_doc not in numeros:
            return DESCARTADO, (f"El PDF tiene el número de la admisión ({id_adm}) y no el que leyó la IA "
                                f"({id_doc}).")
        return None

    if (d.startswith((PACIENTE_NO_CORRESPONDE, NOMBRE_INCORRECTO)) and leido
            and not _mismo_paciente({'nombre_documento': leido, 'identificacion_documento': ''}, datos_admision)) and _clasificar_paciente(
            {'nombre_documento': leido, 'identificacion_documento': ''}, '', datos_admision) == 'misma_persona':
        if _documento_de_la_mama(leido, datos_admision):
            return DESCARTADO, (f"Paciente menor de 1 año: el documento está a nombre de la mamá ('{leido}'), que "
                                f"comparte apellido con el paciente ({datos_admision.get('paciente')}).")
        if _es_recien_nacido(leido):
            return DESCARTADO, (f"Recién nacido sin registro: el documento lo nombra por la mamá ('{leido}'); "
                                f"ZeusSalud: {datos_admision.get('paciente')}.")
        return DESCARTADO, (f"Nombre cortado por la EPS ('{leido}'); el resto coincide con ZeusSalud "
                            f"({datos_admision.get('paciente')}).")

    if d.startswith(NOMBRE_INCORRECTO) and leido:
        if _mismo_paciente({'nombre_documento': leido, 'identificacion_documento': ''}, datos_admision):
            return CORREGIDO, (f"El nombre del archivo ('{leido}') coincide con ZeusSalud (corregido en Zeus o "
                               f"diferencia solo de formato).")
        # El nombre se compara entre los documentos externos (autorización, orden, HC externa). Neuro no puede
        # corregir lo que escribió la EPS o el médico que remite: el nombre distinto solo es hallazgo si es un
        # error de SIESA, es decir, si otro documento externo escribe el nombre igual a este (o una variante
        # parecida en dos o más). Si los demás tienen el nombre de SIESA, u otra escritura, es error del documento.
        externas = [x for x in otras or [] if (x.get('tipo') or '').upper() in FUENTES_NOMBRE
                    and len(_tokens_nombre(x.get('nombre'))) >= 2]
        # Un nombre o apellido de MÁS en el documento (BEJARANO FERNANDEZ DE CASTRO MARIA ALEJANDRA frente a
        # MARIA ALEJANDRA FERNANDEZ DE CASTRO en SIESA, caso 33686) es SIESA incompleto: sigue siendo hallazgo.
        # La revisión OK de otro documento no lo desmiente, porque la IA acepta un apellido faltante como formato.
        if tipo in FUENTES_NOMBRE and externas and not _contiene_nombre(leido, tokens_adm):
            distintas = [t for t in _separar_pegadas(_tokens_doc(leido), tokens_adm)
                         if not _buscar_palabra(t, tokens_adm)]
            if not any(_variante_confirmada(t, tokens_adm, externas) for t in distintas):
                return DESCARTADO, (f"Ningún otro documento externo escribe el nombre como '{leido}' "
                                    f"({_resumen_lecturas(externas, 'nombre')}); SIESA: "
                                    f"{datos_admision.get('paciente')}. Error de escritura del documento, "
                                    "no de SIESA ni de admisiones.")
        if tipo in TIPOS_SOLO_PACIENTE:
            return _solo_paciente(leido)
        if (tipo in TIPOS_DE_TERCEROS and autorizacion and _mismo_largo(leido, tokens_adm)
                and _nombre_casi_igual(_tokens_doc(leido), tokens_adm)):
            distintas = [t for t in _separar_pegadas(_tokens_doc(leido), tokens_adm)
                         if not _buscar_palabra(t, tokens_adm)]
            aut_como_zeus = _mismo_paciente({'nombre_documento': autorizacion.get('nombre') or '',
                                             'identificacion_documento': ''}, datos_admision)
            if distintas and aut_como_zeus:
                return DESCARTADO, (f"Error de escritura del nombre en el documento del tercero ('{leido}'); "
                                    f"la autorización de la EPS coincide con ZeusSalud "
                                    f"({datos_admision.get('paciente')}).")
        if otras:
            palabras = _separar_pegadas(_tokens_doc(leido), tokens_adm)
            distintas = [t for t in palabras if not _buscar_palabra(t, tokens_adm)]
            conocidas = [x for x in otras if len(_tokens_nombre(x.get('nombre'))) >= 2]
            nadie_repite = distintas and conocidas and not any(
                _variante_confirmada(t, tokens_adm, conocidas) for t in distintas)
            # Otro documento de la admisión tiene el nombre de Zeus (la IA lo aceptó o lo leyó igual)
            confirman_zeus = [x for x in conocidas
                              if _mismo_paciente({'nombre_documento': x['nombre'], 'identificacion_documento': ''},
                                                 datos_admision)]
            # Casi igual letra por letra (RODRIGEZ / RODRIGUEZ), o una sola palabra distinta y al menos dos
            # iguales (SANTANA BEATRIZ / SANTANA BENITO) cuando otro documento confirma el nombre de Zeus
            una_palabra = (len(distintas) == 1 and len(palabras) - 1 >= 2 and confirman_zeus
                           and _una_diferencia_en_orden(palabras, tokens_adm))
            if (nadie_repite and _mismo_largo(leido, tokens_adm)
                    and (_nombre_casi_igual(_tokens_doc(leido), tokens_adm) or una_palabra)):
                return DESCARTADO, (f"Ningún otro documento de la admisión escribe el nombre como '{leido}' "
                                    f"({_resumen_lecturas(conocidas, 'nombre')}); ZeusSalud: "
                                    f"{datos_admision.get('paciente')}. Error de lectura del escaneo o de "
                                    "escritura de un solo documento.")
        if texto and _nombre_en_texto(tokens_adm, texto_tokens):
            distintas = [t for t in _tokens_doc(leido) if not _buscar_palabra(t, tokens_adm)]
            if distintas and not any(_buscar_palabra(t, texto_tokens) for t in distintas):
                return DESCARTADO, (f"El PDF tiene el nombre de la admisión ({datos_admision.get('paciente')}); "
                                    f"la IA leyó '{leido}'.")
        return None

    if d.startswith(PACIENTE_NO_CORRESPONDE) and leido:
        if id_adm and _mismo_paciente({'nombre_documento': leido, 'identificacion_documento': ''}, datos_admision):
            return CORREGIDO, f"La admisión ya corresponde al paciente del archivo ({leido})."
        if (texto and id_adm and id_adm in numeros and _nombre_en_texto(tokens_adm, texto_tokens)
                and not _nombre_en_texto(_tokens_doc(leido), texto_tokens)):
            return DESCARTADO, (f"El PDF tiene el nombre y el documento de la admisión "
                                f"({datos_admision.get('paciente')}, {id_adm}); la IA leyó '{leido}'.")
        return None

    if d.startswith(PACIENTE_SIN_DATOS):
        if texto and ((id_adm and id_adm in numeros) or _nombre_en_texto(tokens_adm, texto_tokens)):
            return CORREGIDO, "El PDF ya tiene el nombre o el documento del paciente de la admisión."
        return None

    if _es_comprobante(tipo) and firma is True and _solo_motivo_firma(d):
        return DESCARTADO, "El sistema detecta la firma del paciente en el PDF."

    if (tipo or '').upper() == 'AUTORIZACION' and _autorizacion_de_mas_con_orden(d, datos_admision):
        return DESCARTADO, ("La autorización trae más cantidad que la admisión, pero la orden pide lo mismo que la "
                            "admisión: el error es de la autorización, la admisión está bien.")

    if (tipo or '').upper() == 'AUTORIZACION' and _autorizacion_aplicacion_de_mas(d, datos_admision):
        return DESCARTADO, ("Aplicación de medicamentos: la autorización cubre más aplicaciones que las que factura "
                            "esta admisión; las demás se usan en las siguientes citas.")

    if not _es_comprobante(tipo) and _cantidad_cero_leida(d):
        return DESCARTADO, ("La IA leyó cantidad 0 para un CUPS que está en el documento; una autorización "
                            "aprobada no autoriza 0 (mala lectura de la tabla).")

    if texto and _cantidad_anotada(texto, _cantidades_esperadas(d)):
        return DESCARTADO, (f"El PDF tiene la anotación 'CANTIDAD {_cantidades_esperadas(d)[0]}' que coincide "
                            "con la admisión; prevalece sobre la columna de la tabla.")

    if (tipo or '').upper() == 'AUTORIZACION' and _hallazgo_horas_como_cantidad(d, datos_admision):
        return DESCARTADO, ("La cantidad anotada son las horas del CUPS que factura la admisión (ej. 12 HORAS); no "
                            "hay diferencia con Zeus.")

    if texto and _anotacion_texto_igual_zeus(texto, d, datos_admision):
        return DESCARTADO, ("La anotación 'CANTIDAD N' de cada autorización coincide con la cantidad de la admisión "
                            "en Zeus; prevalece sobre la columna de la tabla.")

    if texto and _bilateral_cubre(d, texto):
        return DESCARTADO, ("El procedimiento está autorizado como BILATERAL: cantidad 1 bilateral cubre los dos "
                            "lados que factura la admisión.")

    if _procedimiento_libre_particular(tipo, d, datos_admision):
        return DESCARTADO, ("Paciente particular: puede tomarse cualquier examen; la diferencia de "
                            "procedimiento en la orden no es un error.")

    if _cantidades_iguales(d, datos_admision):
        return DESCARTADO, ("La IA leyó en el documento la misma cantidad de la admisión (coincide con Zeus); "
                            "la marcó como hallazgo por error.")

    if _cantidad_documento_en_zeus(d, datos_admision):
        return CORREGIDO, ("La cantidad del documento es la que hoy tiene la admisión en Zeus "
                           f"({', '.join(datos_admision.get('cups') or [])}).")

    if (tipo or '').upper() == 'AUTORIZACION' and _autorizacion_de_mas(d, datos_admision):
        return DESCARTADO, ("La autorización trae más cantidad que la admisión: se puede facturar menos de lo "
                            "autorizado; solo es hallazgo facturar más.")

    if _orden_aplicacion_medicamento(tipo, d, datos_admision):
        return DESCARTADO, ("Orden de aplicación de medicamentos: el médico ordena varias aplicaciones y cada "
                            "admisión factura la del día; la cantidad distinta no es un error.")

    if _orden_cubre_zeus(tipo, d, cantidades, datos_admision):
        return DESCARTADO, ("Las cantidades que la IA leyó en la orden cubren las de la admisión en Zeus para cada "
                            "CUPS; no hay diferencia.")

    if _orden_con_mas_cantidad(tipo, d):
        return DESCARTADO, ("La orden pide más cantidad de la que factura la admisión (varias sesiones); "
                            "no es un error.")

    if (tipo or '').upper() == 'ORDEN' and _solo_motivo_orden_vencida(d):
        # Regla del usuario 2026-12-17 (caso 42013): lo que debe estar vigente es la autorización, no la orden
        return DESCARTADO, "La vigencia de la orden no se valida; lo que debe estar vigente es la autorización."

    if not _es_comprobante(tipo) and _solo_motivo_abdomen_pelvis(d):
        return DESCARTADO, ("Abdomen y pelvis se toman y se informan juntos; el estudio corresponde al CUPS "
                            "de la admisión.")

    if not _es_comprobante(tipo) and (d.startswith('Contraste:')
                                      or _solo_motivo_contraste(d, datos_admision)):
        # Mismo CUPS para simple y contrastado: no se exige la observación de contrastada en SIESA
        # (regla del usuario 2026-11-19)
        return DESCARTADO, ("Solo difiere el contraste y el CUPS de la admisión es el mismo para simple y "
                            "contrastado; no es un error.")

    # "La orden no trae el CUPS de la admisión ... La orden trae: 950374 (NEUROLOGÍA CONTROL.)": la consulta sí
    # está, con el código mal leído del escaneo (caso 35639)
    m = re.search(r'no trae el CUPS de la admisi[oó]n\..*?\bLa (?:orden|autorizaci[oó]n|documento) trae:\s*(.+?)'
                  r'(?:\. Corrija|$)', d, re.DOTALL)
    if (m and (tipo or '').upper() in ('ORDEN', 'AUTORIZACION')
            and _consulta_en_orden(re.sub(r'\)\s*;\s*', ');\n', m.group(1)), datos_admision)):
        return DESCARTADO, ("La orden trae la consulta de la admisión (misma especialidad y tipo); el código se leyó "
                            "mal del escaneo.")

    # Historia clínica escaneada: la IA comparó el diagnóstico CIE-10 (H818...) contra la consulta (caso 7711)
    if (tipo or '').upper() == 'RESULTADO' and _diagnostico_como_procedimiento(d, datos_admision):
        return DESCARTADO, ("La IA comparó el diagnóstico (CIE-10) de la historia clínica contra la consulta; el "
                            "diagnóstico no es el procedimiento realizado.")

    if not _es_comprobante(tipo) and _solo_procedimiento_adicional(d):
        return DESCARTADO, ("El documento trae un procedimiento adicional a los de la admisión; "
                            "eso no es un error.")

    # RESULTADO de imagen que documenta el estudio del CUPS (modalidad y zona; un CUPS genérico de "miembro
    # inferior/superior" acepta la articulación concreta: cadera, rodilla...). La lateralidad del informe solo
    # importa si el CUPS de la admisión la especifica (caso 35203: "RM de cadera derecha" para el CUPS 883522)
    if (texto and (tipo or '').upper() == 'RESULTADO' and _solo_motivo_procedimiento(d)
            and _imagen_documentada(texto, datos_admision) and _lateralidad_compatible(texto, datos_admision)):
        return DESCARTADO, "El RESULTADO documenta el estudio del CUPS de la admisión (misma modalidad y zona)."

    if texto and _solo_motivo_procedimiento(d) and not _menciona_lateralidad(d):
        if tipo == 'RESULTADO' and (_consulta_documentada(texto, datos_admision)
                                    or _procedimiento_documentado(texto, datos_admision)):
            return DESCARTADO, "El PDF documenta el procedimiento del CUPS de la admisión."
        if _mismo_codigo_cups(texto, '', datos_admision):
            codigos = sorted(_codigos_cups(texto))
            return DESCARTADO, f"El PDF tiene el mismo código CUPS de la admisión ({', '.join(codigos[:3])})."
    return None


# ── Ejecución sobre los hallazgos pendientes ─────────────────────────────────

def _pendientes(admision=None, tipo_documento=None):
    from gedocumental.models import RevisionIA
    qs = (RevisionIA.objects.filter(Resuelta=False).exclude(TipoHallazgo='OK')
          .exclude(TipoDocumento__in=TIPOS_SIN_REVISION_IA).select_related('IdArchivo'))
    if admision:
        qs = qs.filter(AdmisionId=admision)
    if tipo_documento:
        qs = qs.filter(TipoDocumento__iexact=tipo_documento)
    # Primero los que nunca se releyeron (NULL va primero en MySQL)
    return qs.order_by('FechaReverificacion', 'IdRevision')


def _ruta(h) -> str:
    try:
        return h.IdArchivo.RutaArchivo.path if h.IdArchivo_id else ''
    except Exception:
        return ''


def reverificar_hallazgos_sin_ia(admision=None, tipo_documento=None, aplicar=True, forzar_pdf=False,
                                 max_segundos_pdf=MAX_SEGUNDOS_PDF) -> dict:
    """
    Recorre los hallazgos pendientes y cierra los que ya no aplican (ver docstring del módulo).
      aplicar=False: solo informa qué cerraría (no guarda nada).
      forzar_pdf: relee el PDF aunque se haya releído hace menos de REVERIFICAR_PDF_CADA_HORAS.
    Devuelve {"resumen": {...}, "detalle": [ {...}, ... ]}.
    """
    from django.utils import timezone

    ahora = timezone.now()
    limite_relectura = ahora - timedelta(hours=REVERIFICAR_PDF_CADA_HORAS)
    inicio = time.monotonic()
    resumen = {'revisados': 0, CORREGIDO: 0, DESCARTADO: 0, 'requieren_ia': 0, 'pdf_leidos': 0, 'sin_archivo': 0}
    detalle, contextos, autorizaciones, lecturas, exigencias = [], {}, {}, {}, {}

    for h in _pendientes(admision, tipo_documento):
        resumen['revisados'] += 1
        if h.AdmisionId not in contextos:
            contexto = obtener_contexto_admision(h.AdmisionId)
            if contexto.get('cups'):
                contexto = dict(contexto, cantidades_orden=cantidades_orden(h.AdmisionId))
            contextos[h.AdmisionId] = contexto
        datos = contextos[h.AdmisionId]
        if not datos.get('identificacion') and not datos.get('paciente'):
            continue   # Zeus no respondió: no se decide nada

        autorizacion = None
        if necesita_autorizacion(h.TipoDocumento, h.Descripcion):
            if h.AdmisionId not in autorizaciones:
                autorizaciones[h.AdmisionId] = lectura_autorizacion(h.AdmisionId, datos)
            autorizacion = autorizaciones[h.AdmisionId]
        otras = None
        if (h.Descripcion or '').startswith((DOC_INCORRECTO, NOMBRE_INCORRECTO)):
            if h.AdmisionId not in lecturas:
                lecturas[h.AdmisionId] = lecturas_admision(h.AdmisionId, datos)
            otras = [v for k, v in lecturas[h.AdmisionId].items() if k != h.IdArchivo_id]
        decision = evaluar_hallazgo(h.TipoDocumento, h.Descripcion, datos, autorizacion=autorizacion, otras=otras,
                                    cantidades=getattr(h, 'Cantidades', ''))
        if datos.get('anulada'):
            # Admisión anulada en SIESA: no se exige nada; el hallazgo ya no aplica (caso 38996)
            decision = (DESCARTADO, "Admisión anulada en SIESA: no requiere documentos ni pasa a Cuentas Médicas.")
        elif (h.TipoDocumento or '').upper() in ('ORDEN', 'AUTORIZACION'):
            if h.AdmisionId not in exigencias:
                try:
                    fila = datos_admisiones([h.AdmisionId]).get(int(h.AdmisionId))
                except Exception:
                    fila = None
                exigencias[h.AdmisionId] = {t: bool(fila) and documento_no_exigido(h.AdmisionId, t, fila)
                                            for t in ('ORDEN', 'AUTORIZACION')}
            if exigencias[h.AdmisionId].get((h.TipoDocumento or '').upper()):
                # El contrato no exige ese documento en esta admisión: lo cargado ahí no se valida (caso 16218)
                decision = (DESCARTADO, f"El contrato no exige {h.TipoDocumento.upper()} para esta admisión; "
                                        "lo cargado no se valida.")
            elif ((h.TipoDocumento or '').upper() == 'ORDEN' and _solo_motivo_procedimiento(h.Descripcion)
                  and autorizacion_cubre_cups(h.AdmisionId)):
                # La autorización pesa más que la orden: trae el CUPS de la admisión (caso 38688)
                decision = (DESCARTADO, "La autorización trae el CUPS de la admisión; el CUPS distinto de la orden "
                                        "no es hallazgo.")
        releer = (decision is None and necesita_pdf(h.TipoDocumento, h.Descripcion)
                  and (forzar_pdf or h.FechaReverificacion is None or h.FechaReverificacion < limite_relectura)
                  and time.monotonic() - inicio < max_segundos_pdf)
        if releer:
            ruta = _ruta(h)
            texto, completo = texto_pdf(ruta)
            firma = _detectar_firma_pdf(ruta) if ruta and _es_comprobante(h.TipoDocumento) else None
            resumen['pdf_leidos'] += 1
            decision = evaluar_hallazgo(h.TipoDocumento, h.Descripcion, datos,
                                        texto=texto if completo else None, firma=firma,
                                        autorizacion=autorizacion, otras=otras, cantidades=getattr(h, 'Cantidades', ''))
            if aplicar:
                h.FechaReverificacion = ahora
                if not decision:
                    h.save(update_fields=['FechaReverificacion'])
            if not decision and not completo:
                existe = bool(ruta) and os.path.exists(ruta)
                resumen['requieren_ia' if existe else 'sin_archivo'] += 1
                detalle.append({'IdRevision': h.IdRevision, 'Admision': h.AdmisionId,
                                'TipoDocumento': h.TipoDocumento, 'Resolucion': None,
                                'Nota': ('Escaneado o imagen: solo la IA puede volver a leerlo' if existe
                                         else 'Archivo no encontrado en el disco'),
                                'Descripcion': h.Descripcion})

        if not decision:
            if not (releer and not completo):   # sigue abierto (para el resumen por motivo)
                detalle.append({'IdRevision': h.IdRevision, 'Admision': h.AdmisionId,
                                'TipoDocumento': h.TipoDocumento, 'Resolucion': None,
                                'Nota': None, 'Descripcion': h.Descripcion})
            continue
        resolucion, nota = decision
        resumen[resolucion] += 1
        detalle.append({'IdRevision': h.IdRevision, 'Admision': h.AdmisionId, 'TipoDocumento': h.TipoDocumento,
                        'Resolucion': resolucion, 'Nota': nota, 'Descripcion': h.Descripcion})
        if aplicar:
            h.Resuelta = True
            h.Resolucion = resolucion
            h.FechaResolucion = ahora
            h.NotaResolucion = nota
            campos = ['Resuelta', 'Resolucion', 'FechaResolucion', 'NotaResolucion']
            if releer:
                campos.append('FechaReverificacion')
            h.save(update_fields=campos)
            logger.info("Hallazgo %s (admisión %s) cerrado sin IA como %s: %s",
                        h.IdRevision, h.AdmisionId, resolucion, nota)
    return {'resumen': resumen, 'detalle': detalle}
