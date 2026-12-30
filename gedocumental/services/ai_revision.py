"""
Revisión automática de documentos de facturación con IA.

Lee el PDF o imagen subida (texto si es digital, imagen si es escaneado/foto), lo compara
con los datos reales de la admisión en ZeusSalud (paciente, identificación,
EPS, CUPS) y lo envía a GPT-4o-mini para detectar inconsistencias según los
tipos de observación SIESA:
  OK | AUTORIZACION | SOPORTES | REPORTE | FARMACIA | TARIFA |
  CONTRATO | INFORMACION | RECAUDO

Si se detecta un problema el archivo queda en estado RECHAZADA y se crea
un registro en ObservacionesArchivos para que regrese al usuario que lo subió.
Si la API key no está configurada la función devuelve None sin lanzar error.
"""

import base64
import io
import json
import logging
import os
import re

from django.conf import settings
from django.db import connections

logger = logging.getLogger(__name__)

# Tipos de observación válidos — deben coincidir exactamente con los que
# usa SIESA para que la descripción sea interpretable por Cuentas Médicas.
TIPOS_OBSERVACION = [
    'OK', 'AUTORIZACION', 'SOPORTES', 'REPORTE',
    'FARMACIA', 'TARIFA', 'CONTRATO', 'INFORMACION', 'RECAUDO',
]

# Por debajo de este número de caracteres el PDF se trata como escaneado
MIN_CARACTERES_TEXTO = 50
# Páginas máximas que se envían como imagen (controla costo y tiempo): cada página escaneada es la mayor
# parte del costo de una revisión. HC y adicionales solo validan el paciente (primera página); el
# RESULTADO trae paciente y estudio en las primeras páginas.
MAX_PAGINAS_IMAGEN = 3
MAX_PAGINAS_IMAGEN_POR_TIPO = {'HCLINICA': 1, 'HCNEURO': 1, 'ADICIONALES': 1, 'RESULTADO': 2}
# Modelo de OpenAI (variable de entorno OPENAI_MODEL); gpt-4o-mini por defecto
MODELO_POR_DEFECTO = 'gpt-4o-mini'
# Lectura del PDF: a la IA solo van MAX_CARACTERES_TEXTO de texto, así que no se leen más páginas
# de las necesarias (los RESULTADOS de SIESA pueden tener muchas páginas con gráficas muy pesadas)
MAX_CARACTERES_TEXTO = 6000
MAX_PAGINAS_LEER = 6
MAX_SEGUNDOS_LECTURA = 45
# Formatos que se revisan: PDF (digital, escaneado o mixto) e imágenes sueltas
EXTENSIONES_IMAGEN = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff')
EXTENSIONES_REVISABLES = ('.pdf',) + EXTENSIONES_IMAGEN
# Lado máximo en píxeles de una foto antes de enviarla (fotos de celular son enormes)
MAX_LADO_IMAGEN = 2000
# Tipos de documento en los que hay que VER la página aunque tenga texto (firma manuscrita)
TIPOS_CON_FIRMA = ('COMPROBANTE',)
# Tipos de documento que NO se revisan con IA (Programación de Pagos: facturas de proveedor)
TIPOS_SIN_REVISION_IA = ('FACTURAPROVEEDOR',)
# Tipos que no se mandan a la IA: además de los anteriores, la FACTURA (la genera SIESA; nada la valida y
# la pre-auditoría no la tiene en cuenta)
# Soportes ADICIONALES: no se revisan (ni paciente ni nada); no generan hallazgos ni cuentan para la pre-auditoría
TIPOS_NO_REVISADOS = ('ADICIONALES', 'HCLINICA', 'HCNEURO')   # soportes que no se revisan (ni con IA ni con reglas)
TIPOS_SIN_LLAMADA_IA = TIPOS_SIN_REVISION_IA + ('FACTURA',) + TIPOS_NO_REVISADOS
# Soportes que trae el paciente (historias clínicas, adicionales): solo se valida que sean del paciente
TIPOS_SOLO_PACIENTE = ('HCLINICA', 'HCNEURO', 'ADICIONALES')

PROMPT_SISTEMA = """Eres un auditor experto en facturación de servicios de salud en Colombia.
Revisas documentos de gestión documental (factura, comprobante, autorización, orden médica, resultado/informe, etc.)
que se cargan a una ADMISIÓN. Te doy los datos reales de la admisión tomados del sistema; el documento DEBE corresponder a ella.

VERIFICACIONES OBLIGATORIAS (en este orden):
1. PACIENTE: el nombre y/o número de identificación que aparece en el documento debe ser el mismo paciente de la admisión.
   El paciente es quien aparece como "Paciente", "Nombre del paciente" o en los DATOS DEL PACIENTE. NUNCA tomes
   como paciente al médico, especialista, tecnólogo, transcriptor, profesional que firma o usuario que imprime,
   NI al "Responsable", acudiente, acompañante o cotizante (su nombre y su cédula NO son los del paciente).
   Tolera tildes, mayúsculas, orden de nombres/apellidos, guiones o comas y un segundo nombre faltante,
   pero NO un paciente distinto NI errores de ortografía en el nombre (ej. PAULA vs PAOLA).
   Si es OTRA PERSONA (nombres o apellidos distintos) → tipo INFORMACION: "Paciente no corresponde:
   documento 'X', admisión 'Y'".
   Si es el mismo paciente pero el nombre difiere solo en algunas letras (error de ortografía, ej. PAULA
   vs PAOLA) → tipo INFORMACION: "Nombre del usuario incorrecto: documento 'X', admisión 'Y'".
   Si el documento NO trae nombre ni identificación del paciente, eso NO es un error por sí solo
   (paciente_coincide = NO_APARECE): sigue con las demás verificaciones.
2. PROCEDIMIENTOS: en órdenes médicas, autorizaciones y resultados, los procedimientos/CUPS del documento deben
   corresponder a los CUPS de la admisión. Compara por código CUPS y, si no hay código, por la descripción.
   - Orden médica que no incluye los procedimientos de la admisión → SOPORTES. Si la orden o la
     autorización trae los procedimientos de la admisión y ADEMÁS otros, es correcta (no es error): no es
     obligatorio tomar todos los exámenes de la orden, puede que solo se tome uno. NUNCA reportes que un
     procedimiento de la orden no esté en la admisión; solo es error que FALTE en la orden el de la admisión.
   - Autorización que no cubre los procedimientos de la admisión → AUTORIZACION
   - Resultado/informe de un procedimiento distinto al de la admisión → REPORTE. Un mismo informe puede traer
     varios estudios (ej. RM de abdomen y RM de pelvis juntas): es correcto si incluye el de la admisión,
     aunque traiga otros.
   Indica qué trae el documento y qué esperaba la admisión.
   CONSULTAS: una consulta de primera vez, de control o de seguimiento de la MISMA especialidad coincide
   (ej. "CONTROL MEDICINA FISICA Y REHABILITACION" vs CUPS "consulta de primera vez por especialista en
   medicina física y rehabilitación" → coincide). Solo es error si la especialidad es otra.
   PROCEDIMIENTO REALIZADO vs ORDENADO: compara solo lo que el documento muestra como REALIZADO (el tipo
   de informe o historia clínica, su encabezado, la especialidad que atendió y el estudio informado). Las
   secciones "Plan de tratamiento", "Procedimientos ordenados", "Órdenes", "Se solicita", "Se ordena",
   "Recomendaciones" o "Control con resultados" son ÓRDENES para después: NO se comparan con la admisión.
   Ej.: la historia clínica de una consulta de MEDICINA FÍSICA Y REHABILITACIÓN que ordena resonancia,
   electromiografía y terapias corresponde a un CUPS de "consulta por especialista en medicina física y
   rehabilitación" → coincide.
   Compara el ESTUDIO, no el texto literal: la descripción del CUPS casi nunca se escribe igual en los
   documentos. Son EQUIVALENTES (no es error):
     TAC = TC = tomografía computada = tomografía computarizada = escanografía = scanner;
     RM = RMN = resonancia magnética = resonancia nuclear magnética;
     cráneo ≈ cerebro ≈ encéfalo (para TAC/RM de cabeza); "simple" = sin contraste (puede no mencionarse);
     EMG = electromiografía; neuroconducción = velocidad de conducción nerviosa = VCN = estudio de neuroconducción;
     EEG = electroencefalograma; PSG = polisomnografía; ecografía = ultrasonido = ecografía doppler cuando el CUPS es doppler;
     RX = radiografía; abdomen y pelvis van juntos (un estudio o informe de "abdomen y pelvis" corresponde al
     CUPS de abdomen o al de pelvis). También son normales abreviaturas, órdenes distintos de palabras y textos más cortos o más largos.
   SOLO es error de procedimiento cuando cambia algo de fondo:
     - otro tipo de estudio (resonancia vs tomografía, EMG vs EEG);
     - otra región anatómica (resonancia de abdomen vs resonancia de cerebro; columna lumbar vs cervical);
     - otra LATERALIDAD (estudio de miembro derecho y la orden pide el izquierdo);
     - con contraste explícito cuando el CUPS dice "simple" o "sin contraste", o al revés. Si la descripción
       del CUPS NO menciona contraste, el mismo CUPS sirve para el estudio simple y el contrastado: que la
       orden pida contraste NO es error de procedimiento (el sistema valida aparte la observación de la
       admisión); solo transcribe en "contraste_documento" lo que dice el documento sobre el contraste.
   Ante la duda razonable de que sea el mismo estudio, considéralo coincidente (procedimientos_coinciden = SI).
3. Solo si 1 y 2 están bien, revisa el resto según la tabla de convenciones (fechas, vigencia, cantidades,
   firmas, legibilidad, datos incompletos).
   CANTIDADES: si la autorización trae, además de la tabla, una anotación u observación de cantidad (ej.
   "CANTIDAD 2" al pie de la autorización, impresa o a mano), ESA es la cantidad autorizada y prevalece
   sobre la columna "Cantidad" de la tabla. Un procedimiento autorizado como BILATERAL (columna "Tipo de
   intervención", lateralidad u observación "bilateral", "derecho e izquierdo" o "ambos oídos") con cantidad 1
   cubre los DOS lados:
   equivale a cantidad 2 (en cantidades_documento pon 2). En una ORDEN, que pida MÁS cantidad que la admisión no es error
   (la orden cubre varias sesiones y cada admisión factura las suyas); solo es error si pide menos.
Si hay varios problemas, el tipo es el del primero según este orden, y en la descripción menciona también los demás de forma breve.
No marques como error que el documento no traiga un dato que normalmente no lleva ese tipo de documento.

Tipos de observación (convenciones del informe SIESA de auditoría de facturas; en mayúsculas sin tildes):
- OK: soportes correctamente cargados e información validada.
- AUTORIZACION: no cuenta con número de autorización; la autorización no coincide con la información del
  paciente y/o el procedimiento a facturar; inconsistencia en las cantidades autorizadas; autorización no
  legible; autorización vencida.
- SOPORTES: ausencia de soportes en su totalidad o parte de ellos (historia clínica si aplica, autorización,
  orden médica, comprobante); incoherencia en soportes (no corresponde la información del paciente);
  ausencia de firma en el comprobante de la atención (SOLO si el documento cargado es tipo COMPROBANTE).
  La fecha o vigencia de la ORDEN médica NO se revisa: una orden de hace más de 3 meses no es error (lo que
  debe estar vigente es la AUTORIZACION de la EPS).
- REPORTE: incoherencia en el reporte (no corresponde al procedimiento realizado); ausencia del reporte;
  error en lateralidad (ej.: tomado en derecho y la orden pide izquierdo).
- FARMACIA: ausencia de cargue o relación de insumos y/o medicamentos suministrados al paciente.
- TARIFA: incoherencia en el valor a cobrar según el anexo tarifario pactado.
- CONTRATO: incoherencia en el contrato en el que se clasifica el usuario.
- INFORMACION: información incorrecta del paciente (tipo de documento, número de documento, tipo de usuario,
  cobertura, régimen, nombre del usuario); ausencia de vale.
- RECAUDO: ausencia de cobro de cuota moderadora o copago; cobro incompleto de cuota moderadora o copago;
  error en el tipo de cobro generado.

Responde ÚNICAMENTE con un JSON válido sin texto adicional. Completa SIEMPRE las dos verificaciones,
aunque la primera ya haya fallado:
{
  "paciente_documento": "<nombre e identificación tal como aparecen en el documento, o 'no aparece'>",
  "nombre_documento": "<solo el nombre completo del paciente TRANSCRITO LETRA POR LETRA tal como está escrito en el documento, sin corregir ortografía ni completarlo con el de la admisión; tómalo del campo IMPRESO del paciente (\"PACIENTE:\", \"Nombre del paciente\"), NUNCA de la firma manuscrita ni del ENCABEZADO (el nombre del médico, consultorio o IPS que va arriba con dirección, teléfono y NIT no es el paciente). En la AUTORIZACION el paciente va ARRIBA (\"TRABAJADOR:\", \"BENEF.\", \"Paciente:\", junto a su CC/TI); el nombre AL PIE junto a una fecha y hora (ej. 'LAURA PEREZ 20261106 Hora 09:33') es el funcionario de la EPS que emite la autorización, NO el paciente, o ''>",
  "identificacion_documento": "<solo el número de documento del paciente (el que va junto a IDENTIFICACIÓN, CC, TI, RC, CE, documento), sin tipo ni separadores, o ''. NUNCA el NIT del encabezado ni el número de fórmula, folio, factura, autorización, orden o código de barras>",
  "paciente_coincide": "SI | NO | NO_APARECE",
  "contraste_documento": "<texto LITERAL del documento que pide o indica contraste (ej. 'RNM DE PELVIS CONTRASTADA', 'con contraste', 'con gadolinio'), en el procedimiento o en las observaciones, o '' si no menciona contraste>",
  "procedimientos_documento": "<TODOS los CUPS/procedimientos que trae el documento, con su código, sin omitir ninguna fila de la tabla (revisa hasta la última), o 'no aplica'>",
  "procedimientos_coinciden": "SI | NO | NO_APLICA",
  "firma_paciente": "SI | NO | NO_APLICA   (solo COMPROBANTE; en otros documentos NO_APLICA)",
  "manuscrito": "SI | NO   (SI si el nombre del paciente, su documento o los procedimientos están ESCRITOS A MANO, como una fórmula u orden manuscrita, AUNQUE sea un formato impreso con los campos llenados a mano; NO si esos datos están impresos o digitados)",
  "cantidad_anotada": "<solo AUTORIZACION: el número de la anotación u observación de cantidad que está FUERA de la tabla (ej. 'CANTIDAD 2' al pie). Las HORAS son la cantidad: 'MONITORIZACIÓN ELECTROENCEFALOGRAMA 12 HORAS', '8 HORAS' u '8H' → 12 u 8. '' si no hay>",
  "cantidades_documento": "<AUTORIZACION u ORDEN: 'CUPS:cantidad' de CADA procedimiento autorizado u ordenado (en la orden, la columna CANTIDAD de cada procedimiento), separados por ';' (ej. '930860:2; 891509:8'). Si la autorización trae anotación 'CANTIDAD N' fuera de la tabla, N es la cantidad de su procedimiento; si el PDF trae varias autorizaciones (una por página), cada anotación es la de SU autorización. Sin anotación, la columna Cantidad. '' en otros documentos>",
  "estudio_documento": {"modalidad": "<M>", "region": "<R>", "lateralidad": "<L>", "contraste": "<C>", "especialidad": "<E>"},
  "estudio_admision":  {"modalidad": "<M>", "region": "<R>", "lateralidad": "<L>", "contraste": "<C>", "especialidad": "<E>"},
  "recaudo": {"requiere_pago": "SI | NO | NO_INDICA", "tipo_cobro": "CUOTA_MODERADORA | COPAGO | NO_INDICA",
              "valor": "<pesos o ''>", "porcentaje": "<% o ''>", "categoria": "A | B | C | Z | NO_INDICA",
              "tipo_afiliado": "COTIZANTE | BENEFICIARIO | NO_INDICA", "exoneracion": "SI | NO | NO_INDICA"},
  "tipo": "<uno de los tipos de arriba>",
  "descripcion": "<máximo 220 caracteres, concreta, citando el dato del documento y el esperado, incluyendo todos los problemas encontrados; o 'Documento correcto' si es OK>"
}
"estudio_documento" = el estudio o atención REALIZADA que documenta (nunca los procedimientos ordenados para después); "estudio_admision" = el CUPS de la admisión
que más se le parece. Usa SOLO estos valores (en mayúsculas):
  M (modalidad): TAC | RM | RX | ECOGRAFIA | EMG | NEUROCONDUCCION | EMG_NEUROCONDUCCION | EEG | PSG |
                 POTENCIALES_EVOCADOS | CONSULTA | LABORATORIO | PROCEDIMIENTO | OTRO | NO_APLICA
                 (TAC = tomografía computada/computarizada/escanografía y también PET/CT o PET-TC =
                 tomografía por emisión de positrones; RM = resonancia magnética)
  R (región):    CABEZA (cráneo, cerebro, encéfalo, silla turca, órbitas) | CUELLO | COLUMNA_CERVICAL |
                 COLUMNA_DORSAL | COLUMNA_LUMBAR | COLUMNA_TOTAL | TORAX | ABDOMEN | PELVIS |
                 MIEMBRO_SUPERIOR | MIEMBRO_INFERIOR | CUERPO_ENTERO | OTRA | NO_APLICA
  L (lateralidad): DERECHA | IZQUIERDA | BILATERAL | NO_ESPECIFICA
  C (contraste):   CON | SIN | NO_ESPECIFICA   ("simple" = SIN)
  E (especialidad, solo si M = CONSULTA): nombre corto de la especialidad, ej. MEDICINA_FISICA_REHABILITACION,
                 NEUROLOGIA, NEUROCIRUGIA, PSIQUIATRIA; si no es consulta, NO_APLICA
Si el documento no trae procedimiento (comprobante, factura…), usa NO_APLICA en ambos.
"recaudo" = condiciones de pago SOLO si el documento es una AUTORIZACION o el validador de derechos de la EPS
(en cualquier otro documento, todo NO_INDICA y ''). Transcribe lo que dice el documento, sin calcular:
  requiere_pago: NO si dice "no requiere pago", "exento", o el recaudo/valor a pagar es 0 y el porcentaje de
                 copago es 0 (aunque "condiciones de pago" diga Cuota Moderadora o Copago); SI si indica un valor o porcentaje mayor a 0 (aunque otro campo como "valor pesos
                 pago compartido" diga 0); si no dice nada, NO_INDICA.
  tipo_cobro: lo que diga "condiciones de pago y recaudo" o similar (cuota moderadora o copago).
  valor: el valor en pesos a recaudar (solo dígitos); porcentaje: el porcentaje de copago (ej. 11.5).
         En Sanitas "Recaudo de pago: 0.173" es el copago en fracción (17.3 %): porcentaje 17.3, requiere_pago SI.
         Si el pantallazo tiene salto de página, un valor puede quedar al final de una página y su rótulo al
         inicio de la siguiente ("17.3" arriba y "Porcentaje Copago:" abajo); "Valor pesos pago compartido: 0.0"
         NO quiere decir que no se cobre si el recaudo o el porcentaje son mayores a 0.
         En Salud Total ("PAGOS COMPARTIDOS") "Valor: 0" significa que no se cobra, aunque diga "Porcentaje: 100%"
         (ese porcentaje es la cobertura, no el copago): requiere_pago NO, porcentaje ''.
  categoria: categoría o rango salarial (A, B, C) o nivel (Z para subsidiado nivel Z).
  tipo_afiliado: si el usuario es cotizante o beneficiario.
  exoneracion: SI solo si alguna alerta o marca médica dice "EXONERACION PRESTACION"; alertas como NORMAL,
               "usuario con peticiones recurrentes" o "usuario tutela" NO exoneran (NO); sin alertas, NO_INDICA.
No uses el tipo RECAUDO: lo recaudado lo verifica el sistema contra SIESA."""


def _reparar_texto(texto) -> str:
    """
    Repara texto de Zeus guardado con doble codificación (UTF-8 leído como Windows-1252):
    "MEDICINA FÃSICA Y REHABILITACIÃ“N" -> "MEDICINA FÍSICA Y REHABILITACIÓN".
    Pasa en ~13 % de las descripciones de CUPS. Si no se puede reparar, lo deja igual.
    """
    if not texto or not any(c in texto for c in ('Ã', 'Â')):
        return texto or ''
    # 'Í' es C3 8D en UTF-8 y el 8D no existe en Windows-1252: llega como 'Ã?' ("NEUROLOGÃ?A", caso 38688)
    texto = re.sub(r'Ã\?(?=[A-Za-zÃ ]|$)', 'Ã', texto)
    crudo = bytearray()
    for ch in texto:
        if ord(ch) < 256:
            crudo.append(ord(ch))
        else:
            try:
                crudo.extend(ch.encode('cp1252'))
            except UnicodeEncodeError:
                return texto
    try:
        return crudo.decode('utf-8')
    except UnicodeDecodeError:
        return texto


def obtener_contexto_admision(consecutivo) -> dict:
    """
    Consulta en ZeusSalud los datos de la admisión contra los que se valida el documento.
    Devuelve un dict con lo que encuentre; nunca lanza excepción.
    """
    datos = {"consecutivo": consecutivo}
    try:
        with connections['zeussalud'].cursor() as cursor:
            cursor.execute(
                """
                SELECT TOP 1
                    sp.tipo_id, sp.num_id,
                    sp.primer_nom, sp.segundo_nom, sp.primer_ape, sp.segundo_ape,
                    se.nombre AS entidad, c.alias AS contrato, sm.fecha_ing, c.nombre AS contrato_nombre,
                    sm.obs, sp.fecha_naci, sm.estado
                FROM sis_maes sm
                LEFT JOIN sis_paci sp ON sm.autoid = sp.autoid
                LEFT JOIN sis_empre se ON LTRIM(RTRIM(sm.EPSPaciente)) = LTRIM(RTRIM(se.codigo))
                LEFT JOIN contratos c ON sm.contrato = c.codigo
                WHERE sm.con_estudio = %s
                """,
                [consecutivo],
            )
            fila = cursor.fetchone()
            if fila:
                nombre = _reparar_texto(' '.join((p or '').strip() for p in fila[2:6] if (p or '').strip()))
                datos.update({
                    "paciente": nombre,
                    "identificacion": f"{(fila[0] or '').strip()} {(fila[1] or '').strip()}".strip(),
                    "entidad": _reparar_texto((fila[6] or '').strip()),
                    "contrato": _reparar_texto((fila[7] or '').strip()),
                    "fecha": str(fila[8].date()) if fila[8] else '',
                    "contrato_nombre": _reparar_texto((fila[9] or '').strip()),
                    # Observación de la admisión: ahí admisiones anota "CONTRASTADA" (mismo CUPS simple/contrastado)
                    "observacion": _reparar_texto(str(fila[10] or '').strip()),
                    # Apellidos y nacimiento: la orden de un recién nacido viene a nombre de la mamá (caso 33358)
                    "apellidos": _reparar_texto(' '.join((p or '').strip() for p in fila[4:6] if (p or '').strip())),
                    "fecha_nacimiento": str(fila[11].date() if hasattr(fila[11], 'date') else fila[11] or ''),
                    # sis_maes.estado 'N': admisión anulada en SIESA (el paciente no se hizo el examen)
                    "anulada": len(fila) > 12 and str(fila[12] or '').strip().upper() == 'N',
                })

            cursor.execute(
                """
                SELECT LTRIM(RTRIM(sd.cups)), LTRIM(RTRIM(sd.descripcion)), sd.cantidad
                FROM sis_deta sd
                WHERE sd.estudio = %s
                """,
                [consecutivo],
            )
            datos["cups"] = [
                f"{cups} - {_reparar_texto(desc)} (cant. {int(cant) if cant is not None else 1})"
                for cups, desc, cant in cursor.fetchall()
            ]
    except Exception as exc:
        logger.warning("No se pudo obtener contexto de la admisión %s: %s", consecutivo, exc)
    return datos


def _leer_pdf(ruta_absoluta: str, siempre_imagen: bool = False,
              max_imagenes: int = MAX_PAGINAS_IMAGEN) -> tuple[str, list[str]]:
    """
    Devuelve (texto, imagenes_base64), decidiendo página por página: las que
    tienen texto se leen como texto; las escaneadas o fotos guardadas en PDF
    se renderizan como PNG (hasta MAX_PAGINAS_IMAGEN). Así un PDF mixto
    (factura digital + autorización escaneada) se revisa completo.
    siempre_imagen: además del texto, envía la imagen de las páginas (para ver la firma).
    """
    try:
        import time
        import pdfplumber
        textos, imagenes = [], []
        caracteres = 0
        inicio = time.monotonic()
        with pdfplumber.open(ruta_absoluta) as pdf:
            for num, pagina in enumerate(pdf.pages, start=1):
                if num > MAX_PAGINAS_LEER or time.monotonic() - inicio > MAX_SEGUNDOS_LECTURA:
                    logger.info("Lectura de %s cortada en la página %s (límite de páginas/tiempo)", ruta_absoluta, num)
                    break
                texto_pagina = (pagina.extract_text() or "").strip()
                tiene_texto = len(texto_pagina) >= MIN_CARACTERES_TEXTO
                if tiene_texto:
                    textos.append(f"[Página {num}]\n{texto_pagina}")
                    caracteres += len(texto_pagina)
                if (not tiene_texto or siempre_imagen) and len(imagenes) < max_imagenes:
                    buffer = io.BytesIO()
                    pagina.to_image(resolution=200).original.convert("RGB").save(buffer, format="PNG")
                    imagenes.append(base64.b64encode(buffer.getvalue()).decode())
                if hasattr(pagina, "close"):
                    pagina.close()  # libera la memoria de la página
                # Ya hay todo el texto que se va a enviar (y las imágenes, si se piden)
                if caracteres >= MAX_CARACTERES_TEXTO and (not siempre_imagen or imagenes):
                    break
        return "\n\n".join(textos), imagenes
    except Exception as exc:
        logger.warning("No se pudo leer el PDF %s: %s", ruta_absoluta, exc)
        return "", []


def _leer_imagen(ruta_absoluta: str) -> tuple[str, list[str]]:
    """Foto o imagen subida directamente (JPG, PNG...). Devuelve ("", [png_base64])."""
    try:
        from PIL import Image, ImageOps
        with Image.open(ruta_absoluta) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")  # respeta la rotación del celular
            img.thumbnail((MAX_LADO_IMAGEN, MAX_LADO_IMAGEN))
            buffer = io.BytesIO()
            img.save(buffer, format="PNG")
        return "", [base64.b64encode(buffer.getvalue()).decode()]
    except Exception as exc:
        logger.warning("No se pudo leer la imagen %s: %s", ruta_absoluta, exc)
        return "", []


def _leer_documento(ruta_absoluta: str, tipo_documento: str = '', ver_firma: bool = True) -> tuple[str, list[str]]:
    """ver_firma=False: el sistema ya detectó la firma, no hace falta la imagen de un comprobante digital."""
    if ruta_absoluta.lower().endswith(EXTENSIONES_IMAGEN):
        return _leer_imagen(ruta_absoluta)
    tipo = (tipo_documento or '').upper()
    return _leer_pdf(ruta_absoluta, siempre_imagen=tipo in TIPOS_CON_FIRMA and ver_firma,
                     max_imagenes=MAX_PAGINAS_IMAGEN_POR_TIPO.get(tipo, MAX_PAGINAS_IMAGEN))


def _formatear_contexto(datos_admision: dict) -> str:
    cups = datos_admision.get('cups') or []
    lineas_cups = "\n".join(f"  - {c}" for c in cups) if cups else "  (no disponibles)"
    return (
        f"Admisión/estudio: {datos_admision.get('consecutivo', 'N/A')}\n"
        f"Paciente: {datos_admision.get('paciente') or 'N/A'}\n"
        f"Identificación: {datos_admision.get('identificacion') or 'N/A'}\n"
        f"EPS/Entidad: {datos_admision.get('entidad') or 'N/A'}\n"
        f"Contrato: {datos_admision.get('contrato') or 'N/A'}\n"
        f"Fecha de ingreso: {datos_admision.get('fecha') or 'N/A'}\n"
        f"CUPS de la admisión:\n{lineas_cups}"
    )


PROMPT_TRANSCRIBIR = (
    "Transcribe TODAS las filas de la tabla de servicios/procedimientos de la orden o autorización, en orden y "
    "sin omitir ninguna: desde la PRIMERA hasta la ÚLTIMA fila, incluidas consultas, laboratorios y terapias. "
    "Una fila puede ocupar varios renglones (descripción larga u \"Observaciones\" debajo): sigue siendo una sola "
    "fila; cada código CUPS de la columna izquierda inicia una fila. Copia cada código dígito por dígito. Solo "
    "transcribe, no evalúes. De cada fila basta el código CUPS y las primeras palabras de la descripción. "
    "Responde en JSON: "
    '{"procedimientos": "<código CUPS y descripción corta de cada fila, separados por punto y coma>"}'
)


def _transcribir_procedimientos(client, modelo: str, imagenes: list[str]) -> tuple[str, list]:
    """Consulta corta: solo la transcripción de la tabla de procedimientos. Devuelve (texto, [tokens])."""
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_TRANSCRIBIR}, {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=1200,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        crudo = respuesta.choices[0].message.content or ''
        try:
            procedimientos = json.loads(crudo).get("procedimientos") or ''
        except ValueError:
            # Respuesta cortada por el tope de tokens (orden larga con laboratorios, caso 36691): el JSON queda
            # incompleto, pero las filas transcritas sirven para buscar el CUPS de la admisión
            logger.info("Transcripción de la tabla incompleta; se usa el texto recibido")
            procedimientos = crudo
    except Exception as exc:
        logger.warning("No se pudo transcribir la tabla de procedimientos: %s", exc)
        return '', [0, 0]
    if isinstance(procedimientos, list):
        procedimientos = '; '.join(str(p) for p in procedimientos)
    return str(procedimientos), tokens


PROMPT_BUSCAR_CUPS = (
    "Busca en la tabla de servicios/procedimientos de esta orden o autorización si aparece cada uno de estos "
    "servicios (por su código CUPS o por su descripción). Revisa TODAS las filas, también la primera y las que "
    "ocupan varios renglones. Para cada uno que SÍ aparezca, copia la fila tal como está escrita: código CUPS "
    "dígito por dígito y descripción. No inventes filas: si no aparece, no lo incluyas. Servicios: {servicios}. "
    "Responde en JSON: "
    '{{"filas": ["<código y descripción de la fila encontrada>", ...]}}'
)


def _buscar_cups_en_tabla(client, modelo: str, imagenes: list[str], datos_admision: dict) -> tuple[str, list]:
    """Pregunta puntual: filas de la tabla con los CUPS de la admisión. Devuelve ('fila; fila', [tokens])."""
    servicios = '; '.join(re.sub(r'\s*\(cant\.\s*\d+\)\s*$', '', _reparar_texto(str(c)))
                          for c in datos_admision.get('cups') or [])
    if not servicios:
        return '', [0, 0]
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_BUSCAR_CUPS.format(servicios=servicios)},
                      {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=400,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        filas = json.loads(respuesta.choices[0].message.content or '{}').get("filas") or []
    except Exception as exc:
        logger.warning("No se pudo buscar el CUPS de la admisión en la tabla: %s", exc)
        return '', [0, 0]
    if isinstance(filas, str):
        filas = [filas]
    return '; '.join(str(f) for f in filas if f), tokens


PROMPT_RELEER_CANTIDADES = (
    "En la tabla de servicios/procedimientos de esta orden, busca cada uno de estos servicios (por su código CUPS "
    "o su descripción) y transcribe su CANTIDAD tal como está escrita en la columna \"Cant\" o \"Cantidad\" de SU "
    "fila. Ojo: la columna de cantidad puede estar a la IZQUIERDA de la descripción o a la derecha; una fila puede "
    "ocupar varios renglones. No confundas la cantidad con el código ni con números de la descripción. Si un "
    "servicio no aparece, no lo incluyas. Servicios: {servicios}. "
    "Responde en JSON: {{\"filas\": [{{\"cups\": \"<código de 6 dígitos de la fila>\", \"cantidad\": <número>}}]}}"
)


def _releer_cantidades_tabla(client, modelo: str, imagenes: list[str], datos_admision: dict) -> tuple[dict, list]:
    """Consulta corta: la cantidad de cada servicio de la admisión en la tabla de la orden. ({cups: n}, [tokens])."""
    servicios = '; '.join(re.sub(r'\s*\(cant\.\s*\d+\)\s*$', '', _reparar_texto(str(c)))
                          for c in datos_admision.get('cups') or [])
    if not servicios:
        return {}, [0, 0]
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_RELEER_CANTIDADES.format(servicios=servicios)},
                      {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=300,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        filas = json.loads(respuesta.choices[0].message.content or '{}').get("filas") or []
    except Exception as exc:
        logger.warning("No se pudieron releer las cantidades de la tabla: %s", exc)
        return {}, [0, 0]
    leidas = {}
    for f in filas if isinstance(filas, list) else []:
        m = re.search(r'\d{6}', str((f or {}).get("cups") or ''))
        n = re.search(r'\d{1,3}', str((f or {}).get("cantidad") or ''))
        if m and n:
            leidas[m.group(0)] = leidas.get(m.group(0), 0) + int(n.group(0))
    return leidas, tokens


PROMPT_RELEER_NOMBRE = (
    "Transcribe LETRA POR LETRA el nombre completo del PACIENTE tal como está escrito en el documento (campo "
    "\"Paciente\", \"Nombre del paciente\" o DATOS DEL PACIENTE), con TODOS sus nombres y apellidos, sin corregir "
    "ni omitir ninguno. En una autorización el paciente va ARRIBA (\"TRABAJADOR:\", \"BENEF.\"); el nombre al pie junto a "
    "una fecha y hora es el funcionario que la emite. No tomes al médico, al acompañante, a quien imprime, el nombre del ENCABEZADO (médico, "
    "consultorio o IPS con dirección, teléfono y NIT) ni el nombre ESCRITO A MANO junto a la firma (es quien firma, "
    "a veces un familiar). Además transcribe TODOS los números de documento de identidad (CC, TI, RC, CE, PT, PPT...) "
    "IMPRESOS en el documento, solo los dígitos; NO los números escritos A MANO junto a la firma (son de quien firma). Si en ninguna página aparece el nombre del paciente, nombre = ''. "
    "En \"profesionales\" pon el nombre de CADA médico o profesional del documento: el que firma o aparece con "
    "R.M., registro médico, T.P., tarjeta profesional o su especialidad (Cardiología, Neurología, Medicina general...). "
    "Responde en JSON: "
    '{"nombre": "<nombre completo del paciente>", "identificaciones": ["<dígitos>", ...], '
    '"profesionales": ["<nombre>", ...]}'
)


PROMPT_RELEER_CANTIDAD = (
    "En esta autorización de servicios, busca la anotación de cantidad que está FUERA de la tabla de servicios "
    "(ej. \"CANTIDAD 8\" al pie, escrita a mano, con sello o en observaciones). No tomes la columna \"Cantidad\" "
    "de la tabla: el bloque \"Servicios Autorizados ... Cantidad\" con el número a la derecha del servicio ES la "
    "tabla aunque no tenga bordes; la anotación es la línea suelta \"CANTIDAD N\" más abajo (ej. debajo de "
    "\"VALIDO HASTA\" o de \"NO REQUIERE PAGO\"). El documento puede traer VARIAS autorizaciones (una por página o una debajo de otra): para CADA "
    "una da el código CUPS de su servicio autorizado y el número de SU anotación (si dice \"CANTIDAD\" y debajo "
    "\"CANTIDAD 8\", es 8). Las HORAS también son la cantidad: \"MONITORIZACIÓN ELECTROENCEFALOGRAMA 12 HORAS\", "
    "\"8 HORAS\" u \"8H\" → 12 u 8. Responde en JSON: "
    "{\"anotaciones\": [{\"cups\": \"<código de 6 dígitos>\", \"cantidad\": \"<número, o '' si esa autorización "
    "no tiene anotación>\"}]}"
)


PROMPT_RENGLONES_CANTIDAD = (
    "Transcribe LITERALMENTE cada renglón de este documento que contenga la palabra \"CANTIDAD\" (en mayúsculas o "
    "minúsculas), tal como está escrito, con el número que tenga en el mismo renglón o justo debajo. No interpretes, "
    "no resumas y no omitas ninguno. Responde en JSON: {\"renglones\": [\"<texto del renglón>\", ...]}"
)


def _releer_renglones_cantidad(client, modelo: str, imagenes: list[str]) -> tuple[list, list]:
    """Consulta corta: transcripción literal de los renglones con "CANTIDAD" (caso 38907). ([renglones], [tokens])."""
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_RENGLONES_CANTIDAD},
                      {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=200,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        renglones = json.loads(respuesta.choices[0].message.content or '{}').get("renglones") or []
        return [str(r) for r in renglones if str(r).strip()] if isinstance(renglones, list) else [], tokens
    except Exception as exc:
        logger.warning("No se pudieron transcribir los renglones de cantidad: %s", exc)
        return [], [0, 0]


def _zeus_con_cantidad(datos_admision: dict) -> set:
    """Cantidades de Zeus mayores que 1: las que deben estar anotadas ("CANTIDAD N") en la autorización."""
    return {n for n in _cantidades_zeus(datos_admision) if n > 1}


def _anotaciones_cubren_zeus(numeros, datos_admision: dict) -> bool:
    """
    True si los "CANTIDAD N" transcritos cubren las cantidades de Zeus mayores que 1: la mayor anotación con la mayor
    cantidad, la segunda con la segunda... y cada anotación es igual o MAYOR (se puede facturar menos de lo
    autorizado). Caso 39142: anotaciones 2 y 8, Zeus 2 y 8. Caso 35176: anotaciones 8 y 8 ("SUPERIORES CANTIDAD 8",
    "CCANTIDAD 8"), Zeus EMG 2 y neuroconducción 8.
    """
    esperadas = sorted((n for n in _cantidades_zeus(datos_admision) if n > 1), reverse=True)
    anotadas = sorted((int(n) for n in numeros or () if int(n) > 1), reverse=True)
    return (bool(esperadas) and len(anotadas) >= len(esperadas)
            and all(a >= e for a, e in zip(anotadas, esperadas)))


def _numeros_anotados(renglones: list) -> set:
    """Números de "CANTIDAD N" en los renglones transcritos ('CANTIDAD 10' → {10}; el encabezado 'Cantidad' solo, nada)."""
    return set(_numeros_anotados_lista(renglones))


def _numeros_anotados_lista(renglones: list) -> list:
    """Como _numeros_anotados pero conserva los repetidos (dos autorizaciones con "CANTIDAD 8", caso 35176)."""
    return [int(n) for r in renglones or [] for n in re.findall(_ANOTACION_CANTIDAD, _plano_texto(r))]


def _unir_anotaciones(leidas: list) -> str:
    """
    [(cups, n)] de la relectura → '891509:8; 930860:2' (sin CUPS legible queda solo el número).
    Si el mismo CUPS viene con 1 y con una cantidad mayor, el 1 es la columna "Cantidad" de la tabla, no una
    anotación (caso 38907: la IA devolvió 053105:1 y 053105:10 y al sumarlos daba 11); se descarta el 1.
    """
    mayores = {c for c, n in leidas if c and n > 1}
    return "; ".join(f"{c}:{n}" if c else str(n) for c, n in leidas if not (c in mayores and n == 1))


def _releer_cantidad(client, modelo: str, imagenes: list[str]) -> tuple[str, list]:
    """Consulta corta: solo la anotación "CANTIDAD N" de la autorización escaneada. Devuelve (número, [tokens])."""
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_RELEER_CANTIDAD}, {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            # Una anotación por autorización: con 3 autorizaciones en el PDF (caso 36985) 30 tokens no alcanzaban
            # y el JSON llegaba cortado
            max_tokens=300,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        crudo = respuesta.choices[0].message.content or ''
        try:
            datos = json.loads(crudo)
        except ValueError:
            # Respuesta cortada: se aprovechan las anotaciones completas que alcanzaron a llegar
            pares = re.findall(r'"cups"\s*:\s*"[^"]*?(\d{6})[^"]*"\s*,\s*"cantidad"\s*:\s*"([^"]*)"', crudo)
            datos = {"anotaciones": [{"cups": c, "cantidad": n} for c, n in pares]}
        anotaciones = datos.get("anotaciones")
        if isinstance(anotaciones, list):
            # "891509:8; 930860:2" (sin CUPS legible queda solo el número)
            leidas = []
            for a in anotaciones:
                if not isinstance(a, dict):
                    continue
                n = re.findall(r'\d+', str(a.get("cantidad") or ''))
                cups = re.findall(r'\d{6}', str(a.get("cups") or ''))
                if n:
                    leidas.append((cups[0] if cups else '', int(n[0])))
            return _unir_anotaciones(leidas), tokens
        return str(datos.get("cantidad_anotada") or ''), tokens
    except Exception as exc:
        logger.warning("No se pudo releer la cantidad anotada: %s", exc)
        return '', [0, 0]


PROMPT_RELEER_HORAS = (
    "En esta autorización de servicios, busca un texto que indique un número de HORAS del estudio o de la "
    "monitorización (ej. \"MONITORIZACIÓN ELECTROENCEFALOGRAMA 12 HORAS\", \"VIDEOTELEMETRIA 24 HORAS\", \"8 HORAS\", "
    "\"8H\"), en cualquier parte del documento (al pie, en observaciones, escrito a mano o con sello). No tomes la "
    "columna \"Cantidad\" de la tabla ni la hora del día (ej. \"Hora 06:54\"). "
    "Responde en JSON: {\"horas\": \"<número de horas, o '' si no hay>\"}"
)


def _cups_por_horas(datos_admision: dict) -> bool:
    """La admisión tiene un CUPS que se factura por horas (Zeus: 'MONITORIZACIÓN ... 12 HORAS (cant. 12)')."""
    return any(re.search(r'\bHORAS?\b', _plano_texto(str(c))) for c in datos_admision.get('cups') or [])


def _horas_cups(datos_admision: dict) -> dict:
    """{CUPS base: horas} de los CUPS de la admisión cuyo nombre trae las horas ('... 12 HORAS (cant. 1)')."""
    horas = {}
    for c in datos_admision.get('cups') or []:
        codigo = str(c).split(' - ')[0].strip().split('-')[0]
        m = re.search(r'\b(\d{1,2})\s*(?:HORAS?|HRS?)\b', _plano_texto(re.sub(r'\(cant\.\s*\d+\)', '', str(c))))
        if m and re.fullmatch(r'\d{6}', codigo):
            horas[codigo] = int(m.group(1))
    return horas


def _anotacion_son_horas(anotada, datos_admision: dict) -> bool:
    """
    La anotación "CANTIDAD 12" de la autorización son las HORAS que Zeus factura en el nombre del CUPS
    ('891901 - MONITORIZACIÓN ... 12 HORAS (cant. 1)', caso 37965). Todos los CUPS de la admisión deben ser por
    horas y cada anotación igual a sus horas.
    """
    horas = _horas_cups(datos_admision)
    if not horas or len(horas) != len(datos_admision.get('cups') or []):
        return False
    leidas = _parsear_cantidades(anotada)
    if leidas:
        en_admision = {c: n for c, n in leidas.items() if c in horas}
        return bool(en_admision) and all(horas[c] == n for c, n in en_admision.items())
    numeros = set(re.findall(r'\d+', str(anotada or '')))
    return len(numeros) == 1 and len(set(horas.values())) == 1 and int(numeros.pop()) == next(iter(horas.values()))


def _hallazgo_horas_como_cantidad(descripcion, datos_admision: dict) -> bool:
    """
    Hallazgo de cantidad cuyos números son solo las horas del CUPS y la cantidad de Zeus ("Cantidad autorizada 12,
    pero solo se indica 1 en el documento" con '891901 ... 12 HORAS (cant. 1)', caso 37965): no hay diferencia.
    """
    if not _solo_motivo_cantidad(descripcion):
        return False
    horas = _horas_cups(datos_admision)
    if len(horas) != 1 or len(datos_admision.get('cups') or []) != 1:
        return False
    h = next(iter(horas.values()))
    zeus = set(_cantidades_zeus(datos_admision))
    # Números de la descripción, sin el código CUPS (6 dígitos)
    numeros = {int(n) for n in re.findall(r'(?<![\d.,])(\d{1,3})(?![\d]|[.,]\d)', str(descripcion or ''))}
    return h in numeros and numeros <= ({h, 1} | zeus)


def _plano_texto(texto) -> str:
    import unicodedata
    return unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode().upper()


PROMPT_MANUSCRITO = (
    "Mira esta orden médica. ¿Los datos del paciente (nombre o número de documento) o los procedimientos / "
    "medicamentos están ESCRITOS A MANO (con lapicero), aunque el formato sea impreso? No cuenta la firma del "
    "médico ni un sello. Responde en JSON: {\"manuscrito\": \"SI\" | \"NO\"}"
)


def _releer_manuscrito(client, modelo: str, imagenes: list[str]) -> tuple[bool, list]:
    """Consulta corta: si la orden está llenada a mano (caso 36508: fórmula Colsanitas). (bool, [tokens])."""
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "low"}}
                  for img in imagenes[:2]]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_MANUSCRITO}, {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=15,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        valor = str(json.loads(respuesta.choices[0].message.content).get("manuscrito") or '').strip().upper()
        return valor == 'SI', tokens
    except Exception as exc:
        logger.warning("No se pudo confirmar si la orden es manuscrita: %s", exc)
        return False, [0, 0]


def _releer_horas(client, modelo: str, imagenes: list[str]) -> tuple[str, list]:
    """Consulta corta: solo el número de HORAS anotado en la autorización. Devuelve (número, [tokens])."""
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_RELEER_HORAS}, {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=30,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        numeros = re.findall(r'\d+', str(json.loads(respuesta.choices[0].message.content).get("horas") or ''))
        return (numeros[0] if numeros else ''), tokens
    except Exception as exc:
        logger.warning("No se pudieron releer las horas: %s", exc)
        return '', [0, 0]


PROMPT_RELEER_BILATERAL = (
    "Este PDF trae una o varias autorizaciones de servicios (puede haber una por página). Para CADA procedimiento "
    "autorizado (código CUPS de 6 dígitos), indica si está autorizado como BILATERAL. Cuenta como bilateral si lo "
    "dice la columna \"Tipo de intervención\" o \"Lateralidad\", la descripción del procedimiento, las "
    "observaciones o una línea suelta \"BILATERAL\" dentro de la MISMA autorización (ej. debajo de \"VALIDO "
    "HASTA\"), \"LATERALIDAD DERECHO E IZQUIERDO\" (los dos lados, aunque esté partido en dos renglones) o "
    "\"ambos oídos\"/\"ambos ojos\"/\"ambos miembros\". Una autorización de un solo lado (solo derecho o solo "
    "izquierdo) o sin lateralidad NO es bilateral. "
    "Responde en JSON: {\"procedimientos\": [{\"cups\": \"<6 dígitos>\", \"bilateral\": \"SI | NO\"}]}"
)


def _releer_bilateral(client, modelo: str, imagenes: list[str]) -> tuple[set, list]:
    """
    Consulta corta: los CUPS que la autorización escaneada da como BILATERAL (casos 37273 y 37074, varias
    autorizaciones en un PDF). Devuelve ({cups}, [tokens]).
    """
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_RELEER_BILATERAL},
                      {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=200,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        filas = json.loads(respuesta.choices[0].message.content).get("procedimientos") or []
        bilaterales = set()
        for f in filas if isinstance(filas, list) else []:
            m = re.search(r'\d{6}', str((f or {}).get("cups") or ''))
            if m and str((f or {}).get("bilateral") or '').strip().upper().startswith(('SI', 'SÍ')):
                bilaterales.add(m.group(0))
        return bilaterales, tokens
    except Exception as exc:
        logger.warning("No se pudo releer la lateralidad: %s", exc)
        return set(), [0, 0]


def _releer_anotacion(anotada, datos_admision: dict) -> bool:
    """
    Se relee la anotación "CANTIDAD N" de la autorización escaneada con hallazgo de cantidad si la IA no leyó
    ninguna, si la admisión tiene varios CUPS con cantidades distintas (caso 36927), o si la que leyó no es la de
    Zeus: en el formato de Capital Salud la columna "Cantidad 1" no tiene bordes y la IA la toma como anotación,
    sin ver "CANTIDAD 10" al pie (caso 38907).
    """
    if not re.findall(r'\d+', str(anotada or '')) or len(set(_cantidades_zeus(datos_admision))) > 1:
        return True
    return not _anotada_igual_zeus(anotada, datos_admision)


def _anotada_igual_zeus(anotada, datos_admision: dict, descripcion: str = '') -> bool:
    """
    La anotación "CANTIDAD N" es la cantidad de Zeus. Con varias autorizaciones en el PDF ('891509:8; 930860:2',
    caso 36927) se compara cada CUPS con su cantidad en Zeus; los CUPS del hallazgo deben tener su anotación.
    """
    # Por código base: Zeus trae el sufijo ('891901-12' de una monitorización de 12 horas, caso 37121)
    por_cups = {}
    for c, n in _cantidades_por_cups(datos_admision).items():
        por_cups[c.split('-')[0]] = por_cups.get(c.split('-')[0], 0) + n
    leidas = _parsear_cantidades(anotada)
    if leidas:
        en_zeus = {c: n for c, n in leidas.items() if c in por_cups}
        del_hallazgo = set(re.findall(r'\b(\d{6})\b', str(descripcion or ''))) & set(por_cups)
        return (bool(en_zeus) and all(por_cups[c] == n for c, n in en_zeus.items())
                and del_hallazgo <= set(en_zeus))
    zeus = _cantidades_zeus(datos_admision)
    numeros = set(re.findall(r'\d+', str(anotada or '')))
    return bool(zeus) and len(set(zeus)) == 1 and len(numeros) == 1 and int(numeros.pop()) == zeus[0]


def _parte_superior(imagen_b64: str, fraccion: float = 0.55) -> str:
    """La parte de arriba de la página (datos impresos del paciente), sin la zona de firmas de abajo."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(base64.b64decode(imagen_b64))) as img:
            recorte = img.crop((0, 0, img.width, max(1, int(img.height * fraccion))))
            buffer = io.BytesIO()
            recorte.save(buffer, format='PNG')
        return base64.b64encode(buffer.getvalue()).decode()
    except Exception as exc:
        logger.warning("No se pudo recortar la imagen: %s", exc)
        return ''


def _releer_nombre(client, modelo: str, imagenes: list[str]) -> tuple[str, list, list]:
    """
    Consulta corta: el nombre del paciente del documento escaneado y los números de identificación impresos.
    Devuelve (nombre, [identificaciones], [tokens]). Los médicos/profesionales leídos quedan en
    _releer_nombre.profesionales (caso 34508: la IA tomó como paciente a la cardióloga que firma).
    """
    _releer_nombre.profesionales = []
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    try:
        respuesta = client.chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_RELEER_NOMBRE}, {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=150,   # nombre + lista de documentos impresos
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        datos = json.loads(respuesta.choices[0].message.content)
        ids = datos.get("identificaciones") or []
        ids = [re.sub(r'\D', '', str(i)) for i in (ids if isinstance(ids, list) else [ids])]
        profesionales = datos.get("profesionales") or []
        _releer_nombre.profesionales = [str(p) for p in (profesionales if isinstance(profesionales, list)
                                                         else [profesionales]) if str(p or '').strip()]
        return str(datos.get("nombre") or ''), [i for i in ids if i], tokens
    except Exception as exc:
        logger.warning("No se pudo releer el nombre del paciente: %s", exc)
        return '', [], [0, 0]


def _llamar_openai(texto: str, imagenes: list[str], tipo_documento: str, datos_admision: dict,
                   _reintento: bool = False, _contenido=None, firma_detectada: bool | None = None) -> dict:
    """
    Llama a GPT-4o-mini y devuelve {"tipo": ..., "descripcion": ...}.
    Puede lanzar excepciones si la API falla.
    _reintento/_contenido: uso interno para repetir la consulta con una nota del sistema.
    """
    from openai import OpenAI

    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    if not api_key:
        raise ValueError("OPENAI_API_KEY no configurada en settings")

    client = OpenAI(api_key=api_key)

    encabezado = (
        f"TIPO DE DOCUMENTO CARGADO: {tipo_documento}\n\n"
        f"DATOS REALES DE LA ADMISIÓN (sistema):\n{_formatear_contexto(datos_admision)}\n\n"
    )
    if _es_comprobante(tipo_documento) and firma_detectada and not imagenes:
        encabezado += (
            "Este documento es un COMPROBANTE y el SISTEMA YA VERIFICÓ la firma del paciente (firma_paciente = SI). "
            "Solo verifica el PACIENTE. NO compares procedimientos ni CUPS (procedimientos_coinciden = NO_APLICA).\n\n"
        )
    elif _es_comprobante(tipo_documento):
        encabezado += (
            "VERIFICACIÓN ADICIONAL (este documento es un COMPROBANTE): mira la imagen y verifica que haya una "
            "firma o trazo manuscrito del paciente (o su acompañante) en el espacio \"Firma del paciente\". "
            "El texto impreso \"Firma del paciente:\" NO es una firma. Si el espacio está vacío → SOPORTES "
            "\"Ausencia de firma en el comprobante de la atención\". "
            "En el COMPROBANTE solo se verifican el PACIENTE y la FIRMA. NO compares procedimientos ni CUPS "
            "(procedimientos_coinciden = NO_APLICA) aunque vengan vacíos o sean distintos.\n\n"
        )
    else:
        encabezado += (
            "Este documento NO es un comprobante: no verifiques firmas del paciente (firma_paciente = NO_APLICA).\n\n"
        )
    if imagenes:
        texto_digital = f"Páginas con texto:\n{texto[:6000]}\n\n" if texto else ""
        contenido = [{"type": "text", "text": (
            encabezado + "CONTENIDO DEL DOCUMENTO:\n" + texto_digital
            + "Imágenes de las páginas (escaneadas, o para ver firmas): ver imágenes adjuntas."
        )}]
        contenido += [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
            for img in imagenes
        ]
    else:
        contenido = encabezado + f"CONTENIDO DEL DOCUMENTO:\n{texto[:6000]}"
    if _contenido is not None:
        contenido = _contenido

    modelo = getattr(settings, 'OPENAI_MODEL', '') or os.environ.get('OPENAI_MODEL', '') or MODELO_POR_DEFECTO
    respuesta = client.chat.completions.create(
        model=modelo,
        messages=[
            {"role": "system", "content": PROMPT_SISTEMA},
            {"role": "user",   "content": contenido},
        ],
        response_format={"type": "json_object"},
        max_tokens=700,
        temperature=0,
    )

    resultado = json.loads(respuesta.choices[0].message.content)
    # Consumo (para medir el costo): tokens de entrada y de salida de esta llamada
    uso = getattr(respuesta, 'usage', None)
    resultado["tokens"] = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
    resultado["llamadas"] = 1

    # Normalizar el tipo por si la IA devuelve algo inesperado
    tipo = resultado.get("tipo", "").upper().strip()
    if tipo not in TIPOS_OBSERVACION:
        tipo = "INFORMACION"
    if tipo == "RECAUDO":
        # La IA no sabe qué se cobró en SIESA: el recaudo lo decide verificar_recaudo
        tipo = "OK"
        resultado["descripcion"] = "Documento correcto"
    resultado["tipo"] = tipo
    _ajustar_lateralidad_admision(resultado, datos_admision)

    if not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK":
        desc = (resultado.get("descripcion") or "").lower()
        if "firma" in desc and "comprobante" in desc:
            if resultado.get("paciente_coincide") != "NO" and resultado.get("procedimientos_coinciden") != "NO":
                logger.info("Descartado hallazgo de firma en documento %s (no es comprobante)", tipo_documento)
                resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_firma=True)

    # Verificaciones del sistema sobre lo que la IA marcó como error. La IA a veces falla por la
    # forma de escribir (nombre invertido o con guiones, "TAC de cráneo" vs "tomografía computada
    # de cráneo simple", comprobante sin procedimientos). Si el sistema confirma que está bien,
    # se repite la consulta UNA vez indicándolo, para que reporte solo otros problemas.
    notas, ajustes = [], {}
    if resultado.get("paciente_coincide") == "NO" and _mismo_paciente(resultado, datos_admision):
        notas.append("el PACIENTE del documento SÍ es el de la admisión (mismo número de documento o mismo "
                     "nombre escrito en otro orden, con guiones/comas o con un error menor de digitación): "
                     "paciente_coincide = SI")
        ajustes["paciente_coincide"] = "SI"
    if (resultado.get("procedimientos_coinciden") == "NO"
            and _mismo_estudio(resultado.get("estudio_documento"), resultado.get("estudio_admision"))):
        notas.append("el PROCEDIMIENTO del documento SÍ corresponde al de la admisión (mismo tipo de estudio, "
                     "región, lateralidad y contraste; solo cambia la forma de escribirlo): procedimientos_coinciden = SI")
        ajustes["procedimientos_coinciden"] = "SI"
    if ((resultado.get("procedimientos_coinciden") == "NO" or resultado["tipo"] in ("REPORTE", "SOPORTES"))
            and "procedimientos_coinciden" not in ajustes
            and (_consulta_documentada(texto, datos_admision) or _procedimiento_documentado(texto, datos_admision))):
        notas.append("el documento SÍ documenta lo realizado según el CUPS de la admisión (historia clínica de la "
                     "MISMA especialidad de la consulta, o descripción del MISMO procedimiento aunque se escriba "
                     "distinto); lo que menciona como antecedentes u ordenado para después NO es lo realizado: "
                     "procedimientos_coinciden = SI")
        ajustes["procedimientos_coinciden"] = "SI"
    if (_es_comprobante(tipo_documento) and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and str(resultado.get("firma_paciente", "")).upper() != "NO"
            and not (firma_detectada is False)):
        # En el comprobante solo importan el paciente y la firma: cualquier otro motivo se descarta
        logger.info("Comprobante con paciente y firma correctos: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="NO_APLICA",
                         ajuste_comprobante=True)
    if (_es_comprobante(tipo_documento) and resultado.get("procedimientos_coinciden") == "NO"
            and _sin_dato(resultado.get("procedimientos_documento"))):
        notas.append("el COMPROBANTE no trae procedimientos y eso NO es un error: procedimientos_coinciden = NO_APLICA")
        ajustes["procedimientos_coinciden"] = "NO_APLICA"

    if (_es_comprobante(tipo_documento) and firma_detectada
            and str(resultado.get("firma_paciente", "")).upper().startswith("NO")
            and not str(resultado.get("firma_paciente", "")).upper().startswith("NO_APLICA")):
        notas.append("el sistema detectó en el PDF la imagen de la FIRMA manuscrita del paciente (puede estar al "
                     "final de la hoja, debajo de otro rótulo \"Firma del paciente\"): firma_paciente = SI")
        ajustes["firma_paciente"] = "SI"

    if notas and not _reintento and resultado["tipo"] != "OK" and _solo_motivos_corregidos(resultado, ajustes):
        # La corrección del sistema explica todo el hallazgo: queda OK sin repetir la consulta (ahorra
        # una llamada completa con imágenes)
        logger.info("Verificación del sistema corrige a la IA (%s): OK sin repetir la consulta", ", ".join(ajustes))
        resultado.update(ajustes, tipo="OK", descripcion="Documento correcto", ajuste_sistema=list(ajustes))
    elif notas and not _reintento and resultado["tipo"] != "OK":
        logger.info("Verificación del sistema corrige a la IA (%s); se repite la revisión", ", ".join(ajustes))
        nota = ("\n\nVERIFICADO POR EL SISTEMA: " + "; ".join(notas) + ". No reportes esto como error. "
                "Reporta únicamente otros problemas, si los hay; si no hay ninguno, el tipo es OK.")
        if isinstance(contenido, list):
            contenido_2 = [dict(contenido[0], text=contenido[0]["text"] + nota)] + contenido[1:]
        else:
            contenido_2 = contenido + nota
        primera = resultado
        resultado = _llamar_openai(texto, imagenes, tipo_documento, datos_admision,
                                   _reintento=True, _contenido=contenido_2, firma_detectada=firma_detectada)
        resultado["tokens"] = [a + b for a, b in zip(primera["tokens"], resultado["tokens"])]
        resultado["llamadas"] = 2
        resultado.update(ajustes)
        resultado["ajuste_sistema"] = list(ajustes)

    # Firma confirmada por el sistema: el hallazgo de "ausencia de firma" se descarta aunque la IA insista
    if (_es_comprobante(tipo_documento) and firma_detectada and resultado["tipo"] != "OK"
            and "firma" in (resultado.get("descripcion") or "").lower()):
        if resultado.get("paciente_coincide") != "NO":
            logger.info("Comprobante con firma detectada por el sistema: se descarta '%s'", resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", firma_paciente="SI", ajuste_firma=True)

    # RESULTADOS: si el paciente coincide, un hallazgo solo se mantiene si hay una DIFERENCIA CLARA
    # (otro tipo de estudio, otra región/lateralidad/contraste en imágenes, otra especialidad).
    # Falta del código CUPS, redacción distinta o detalle insuficiente NO son hallazgo.
    if ((tipo_documento or '').upper() == 'RESULTADO' and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and (not _diferencia_clara(resultado.get("estudio_documento"), resultado.get("estudio_admision"))
                 # Historia clínica de la MISMA especialidad de la consulta: los estudios que menciona
                 # (PSG, resonancias...) son antecedentes, no lo realizado
                 or _consulta_documentada(texto, datos_admision)
                 # Comparó el diagnóstico CIE-10 contra la consulta (escaneo sin texto, caso 7711)
                 or _diagnostico_como_procedimiento(resultado.get("descripcion"), datos_admision)
                 or (_imagen_documentada(texto, datos_admision)
                     and not _lateralidad_opuesta(resultado.get("estudio_documento"),
                                                  resultado.get("estudio_admision"))))):
        logger.info("RESULTADO sin diferencia clara de estudio: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_resultado=True)

    # Paciente: el sistema decide entre "otra persona", "misma persona con el nombre mal escrito"
    # y "no se leyó el nombre" (la IA a veces toma "RESULTADO" o "PACIENTE" como si fuera el nombre).
    # Si la IA aceptó el paciente pero el nombre del documento (PDF digital o escaneado) tiene letras
    # distintas a las de la admisión, es "nombre mal escrito".
    tipo_ia, descripcion_ia = resultado["tipo"], resultado.get("descripcion")
    if (resultado.get("paciente_coincide") == "SI" and (tipo_documento or '').upper() != 'RESULTADO'
            and (_nombre_en_texto(resultado.get("nombre_documento"), texto)
                 or (imagenes and len([t for t in _tokens_nombre(resultado.get("nombre_documento"))
                                       if t not in _NO_SON_NOMBRE]) >= 2))
            and not _mismo_paciente(resultado, datos_admision)
            and _clasificar_paciente(resultado, texto, datos_admision) == "nombre_mal_escrito"):
        resultado["paciente_coincide"] = "NO"

    if resultado.get("paciente_coincide") == "NO":
        clase = _clasificar_paciente(resultado, texto, datos_admision)
        # En el RESULTADO (lo genera el equipo/software del estudio) y en la historia clínica o los soportes
        # (los escribe otra institución) una letra o un dígito distinto en el nombre o el documento no es
        # error que corrija facturación: solo importa que no sea OTRA persona.
        if (((tipo_documento or '').upper() == 'RESULTADO' or (tipo_documento or '').upper() in TIPOS_SOLO_PACIENTE)
                and clase in ("nombre_mal_escrito", "documento_incorrecto")):
            clase = "misma_persona"
        if clase == "misma_persona":
            resultado["paciente_coincide"] = "SI"
            # Cualquier tipo de hallazgo (la IA a veces pone SOPORTES): si solo habla del paciente, no hay error
            if resultado["tipo"] != "OK" and _solo_motivo_paciente(resultado.get("descripcion")):
                resultado.update(tipo="OK", descripcion="Documento correcto")
        elif clase == "otra_persona":
            nombre_doc = resultado.get("nombre_documento") or ""
            if len([t for t in _tokens_nombre(nombre_doc) if t not in _NO_SON_NOMBRE]) >= 2:
                resultado.update(
                    tipo="INFORMACION",
                    descripcion=(f"Paciente no corresponde: documento '{nombre_doc}', "
                                 f"admisión '{datos_admision.get('paciente')}'."),
                )
        elif clase == "sin_datos_paciente":
            resultado.update(
                tipo="INFORMACION",
                descripcion=("Paciente no corresponde: el documento no contiene el nombre ni el documento de "
                             f"identidad del paciente de la admisión ({datos_admision.get('paciente')}, "
                             f"{datos_admision.get('identificacion')})."),
            )
        elif clase == "documento_incorrecto":
            resultado.update(
                tipo="INFORMACION",
                descripcion=(f"Número de documento incorrecto: documento '{resultado.get('identificacion_documento')}', "
                             f"admisión '{datos_admision.get('identificacion')}' "
                             f"(paciente {datos_admision.get('paciente')})."),
                paciente_coincide="DOCUMENTO_INCORRECTO",
            )
        elif clase == "nombre_mal_escrito":
            resultado.update(
                tipo="INFORMACION",
                descripcion=(f"Nombre del usuario incorrecto: documento '{resultado.get('nombre_documento')}', "
                             f"admisión '{datos_admision.get('paciente')}'."),
                paciente_coincide="NOMBRE_MAL_ESCRITO",
            )
    elif (resultado["tipo"] != "OK" and str(resultado.get("descripcion") or '').startswith("Paciente no corresponde")
          and _solo_motivo_paciente(resultado.get("descripcion")) and _mismo_paciente(resultado, datos_admision)):
        # La IA aceptó el paciente (o no lo marcó) pero igual escribió "Paciente no corresponde" con el mismo nombre
        logger.info("Mismo paciente: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", paciente_coincide="SI")

    # Escaneado con "nombre mal escrito": puede ser una mala lectura de la imagen (RIVERA por RIVEROS, y sin
    # URREA, caso 35228). Se pide solo el nombre (consulta corta); si la relectura es el nombre de Zeus, no hay error.
    # También con "Paciente no corresponde" en un escaneo: la IA pudo tomar el nombre del encabezado (médico o IPS)
    # y el NIT como documento (caso 35608: 'CAMILO HERNANDEZ RUBIO', NIT 16623180, paciente CABRERA JARAMILLO
    # CAMILO). La relectura debe traer el nombre COMPLETO de Zeus; el número leído antes no se usa.
    otra_persona = (resultado.get("paciente_coincide") == "NO"
                    and str(resultado.get("descripcion") or '').startswith("Paciente no corresponde: documento"))
    if (imagenes and not _reintento and (resultado.get("paciente_coincide") == "NOMBRE_MAL_ESCRITO" or otra_persona)
            and not _nombre_en_texto(resultado.get("nombre_documento"), texto)):
        # AUTORIZACION: el paciente siempre va ARRIBA; abajo va el funcionario de la EPS que la emite con fecha y
        # hora (caso 37421: 'WILSON GUTIERREZ CUBILLOS 20261106 Hora 09:33'). Se relee solo la parte de arriba
        para_nombre = imagenes
        if (tipo_documento or '').upper() == 'AUTORIZACION':
            para_nombre = [r for r in (_parte_superior(img) for img in imagenes) if r] or imagenes
        nombre, ids_impresos, tokens = _releer_nombre(client, modelo, para_nombre)
        logger.info("%s: relectura del nombre '%s' %s", tipo_documento, nombre, ids_impresos)
        id_adm = re.sub(r'\D', '', datos_admision.get('identificacion') or '')
        resultado["tokens"] = [a + b for a, b in zip(resultado["tokens"], tokens)]
        resultado["llamadas"] = resultado.get("llamadas", 1) + 1
        if otra_persona and not (
                (nombre and (_mismo_paciente({'nombre_documento': nombre}, datos_admision)
                             or _contiene_todo_el_nombre(nombre, datos_admision)))
                or (len(id_adm) >= 6 and id_adm in ids_impresos)):
            # La relectura volvió a tomar el nombre manuscrito de quien firma (abajo de la hoja; caso 35533:
            # 'Leidy Cardona' 1121853266). Se relee solo la parte de ARRIBA, donde van los datos impresos
            recortes = [r for r in (_parte_superior(img) for img in imagenes) if r]
            if recortes:
                nombre_2, ids_2, tokens = _releer_nombre(client, modelo, recortes)
                resultado["tokens"] = [a + b for a, b in zip(resultado["tokens"], tokens)]
                resultado["llamadas"] += 1
                logger.info("Relectura de la parte superior: '%s' %s", nombre_2, ids_2)
                if nombre_2:
                    nombre = nombre_2
                ids_impresos = ids_impresos + ids_2
        if nombre and _mismo_paciente({'nombre_documento': nombre,
                                       'identificacion_documento': ('' if otra_persona
                                                                    else resultado.get('identificacion_documento'))},
                                      datos_admision):
            logger.info("Relectura del nombre '%s' coincide con Zeus: se descarta '%s'", nombre,
                        resultado.get("descripcion"))
            otro_motivo = tipo_ia != "OK" and not _solo_motivo_paciente(descripcion_ia)
            resultado.update(tipo=tipo_ia if otro_motivo else "OK",
                             descripcion=_sin_motivo_paciente(descripcion_ia) if otro_motivo else "Documento correcto",
                             paciente_coincide="SI", nombre_documento=nombre, ajuste_relectura_nombre=True)
        elif otra_persona and nombre and _contiene_todo_el_nombre(nombre, datos_admision):
            # La relectura trae el nombre de Zeus con un apellido de MÁS (caso 35533: la IA tomó el nombre
            # manuscrito de quien firma, 'LEIDY CATALINA VILLAMIL CARDONA'; el impreso es 'NICOL XIMENA VILLAMIL
            # CARDONA' y SIESA 'NICOL XIMENA VILLAMIL'): es el paciente, y a SIESA le falta un apellido
            logger.info("Relectura '%s': mismo paciente con un apellido de más que Zeus", nombre)
            resultado.update(
                tipo="INFORMACION", paciente_coincide="NOMBRE_MAL_ESCRITO", nombre_documento=nombre,
                descripcion=(f"Nombre del usuario incorrecto: documento '{nombre}', "
                             f"admisión '{datos_admision.get('paciente')}'."),
                ajuste_relectura_nombre=True)
        elif otra_persona and _es_profesional(resultado.get("nombre_documento"),
                                              getattr(_releer_nombre, 'profesionales', [])) and (
                not nombre or _es_profesional(nombre, getattr(_releer_nombre, 'profesionales', []))):
            # El "paciente" que leyó la IA es el médico que firma (R.M., especialidad; caso 34508: la última hoja
            # de la orden solo trae la firma de la cardióloga) y la relectura no encuentra otro nombre de paciente
            logger.info("'%s' es el profesional que firma, no el paciente: se descarta '%s'",
                        resultado.get("nombre_documento"), resultado.get("descripcion"))
            otro_motivo = tipo_ia != "OK" and not _solo_motivo_paciente(descripcion_ia)
            resultado.update(tipo=tipo_ia if otro_motivo else "OK",
                             descripcion=_sin_motivo_paciente(descripcion_ia) if otro_motivo else "Documento correcto",
                             paciente_coincide="SI", ajuste_nombre_profesional=True)
        elif otra_persona and len(id_adm) >= 6 and id_adm in ids_impresos:
            # El número de documento de la admisión está IMPRESO en el documento: es el paciente. El nombre
            # 'de otra persona' es el de quien firma a mano (caso 35533: 'Leidy Cardona' 1121853266, acompañante;
            # impreso 'TI 1,122,520,760 NICOL XIMENA VILLAMIL CARDONA'), aunque la relectura también lo tome
            logger.info("Documento %s de la admisión impreso: se descarta '%s'", id_adm, resultado.get("descripcion"))
            otro_motivo = tipo_ia != "OK" and not _solo_motivo_paciente(descripcion_ia)
            resultado.update(tipo=tipo_ia if otro_motivo else "OK",
                             descripcion=_sin_motivo_paciente(descripcion_ia) if otro_motivo else "Documento correcto",
                             paciente_coincide="SI", identificacion_documento=id_adm, ajuste_relectura_nombre=True)

    # Mismo código CUPS en el documento y en la admisión: el procedimiento coincide, aunque la
    # descripción esté escrita distinto ("...TITULACION DE DISPOSITIVO MEDICO" vs "...DE CPAP NASAL").
    if (resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_procedimiento(resultado.get("descripcion"))
            and _mismo_codigo_cups(texto, resultado.get("procedimientos_documento"), datos_admision)
            and not _lateralidad_opuesta(resultado.get("estudio_documento"), resultado.get("estudio_admision"))):
        logger.info("Mismo código CUPS en documento y admisión: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_codigo_cups=True)

    # Orden/autorización ESCANEADA en la que la IA dice que falta el procedimiento de la admisión: a veces
    # no lee una fila de la tabla (ej. la consulta en la última fila, caso 31807). Se pide solo la
    # transcripción de la tabla (consulta corta) y se busca el código CUPS de la admisión.
    if ((tipo_documento or '').upper() in ('ORDEN', 'AUTORIZACION') and imagenes and not _reintento
            and resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_procedimiento(resultado.get("descripcion"))):
        procedimientos, tokens = _transcribir_procedimientos(client, modelo, imagenes)
        resultado["tokens"] = [a + b for a, b in zip(resultado["tokens"], tokens)]
        resultado["llamadas"] = resultado.get("llamadas", 1) + 1

        def en_tabla(texto_tabla):
            # ...o la consulta de la admisión por su descripción (especialidad y tipo), con el código mal leído (35639)
            return (_mismo_codigo_cups('', texto_tabla, datos_admision)
                    or _consulta_en_orden(texto_tabla, datos_admision))

        if not en_tabla(procedimientos):
            # La transcripción completa a veces se salta una fila (caso 36893: la consulta 890375 en la primera
            # fila, con la descripción en dos renglones). Pregunta puntual por los CUPS de la admisión; solo vale
            # si la fila devuelta trae el código o la misma consulta (no basta un "sí").
            filas, tokens = _buscar_cups_en_tabla(client, modelo, imagenes, datos_admision)
            resultado["tokens"] = [a + b for a, b in zip(resultado["tokens"], tokens)]
            resultado["llamadas"] += 1
            if filas and en_tabla(filas):
                procedimientos = f"{procedimientos}; {filas}" if procedimientos else filas
        if en_tabla(procedimientos):
            logger.info("La transcripción de la tabla trae el CUPS de la admisión: se descarta '%s'",
                        resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                             procedimientos_documento=procedimientos, ajuste_transcripcion=True)
        else:
            # Mensaje claro para el admisionista: qué CUPS trae el documento y cuál tiene la admisión (caso
            # 36691: la IA escribió "incluye resonancia y otros" cuando la diferencia era consulta de control
            # 890374 en la orden y de primera vez 890274 en la admisión)
            claro = _descripcion_cups_distintos(tipo_documento, procedimientos, datos_admision)
            if claro:
                resultado.update(descripcion=claro, procedimientos_documento=procedimientos)

    # ÓRDENES y AUTORIZACIONES: un hallazgo cuyo ÚNICO motivo es el procedimiento ("no se especifican
    # procedimientos", "no aparece el CUPS"...) se descarta si no hay diferencia clara de estudio.
    # Otros motivos (vencida, sin número, ilegible, cantidades, firma) se mantienen.
    if (not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_procedimiento(resultado.get("descripcion"))
            and not _diferencia_clara(resultado.get("estudio_documento"), resultado.get("estudio_admision"))):
        logger.info("%s: motivo solo de procedimiento sin diferencia clara, se descarta '%s'",
                    tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_procedimiento_orden=True)

    # Orden, autorización o resultado con un procedimiento de más (además de los de la admisión): no es
    # error (no se toman todos los de la orden; un informe puede traer varios estudios juntos)
    if (not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and _solo_procedimiento_adicional(resultado.get("descripcion"))):
        logger.info("%s: solo trae un procedimiento adicional, se descarta '%s'",
                    tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_procedimiento_adicional=True)

    # Paciente particular: en la orden/autorización no se exige el procedimiento de la admisión
    if (resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and _procedimiento_libre_particular(tipo_documento, resultado.get("descripcion"), datos_admision)):
        logger.info("%s de paciente particular: se descarta '%s'", tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_particular=True)

    # Abdomen y pelvis van juntos: un documento de abdomen y pelvis sirve para el CUPS de cualquiera de los dos
    if (not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_abdomen_pelvis(resultado.get("descripcion"))):
        logger.info("%s: abdomen y pelvis van juntos, se descarta '%s'", tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_abdomen_pelvis=True)

    # Orden vencida: no es hallazgo, lo que debe estar vigente es la autorización (regla del usuario 2026-12-17,
    # caso 42013: "ORDEN VENCIDA MAYOR DE 3 MESES para varios procedimientos")
    if (tipo_documento or '').upper() == 'ORDEN' and resultado["tipo"] != "OK" \
            and resultado.get("paciente_coincide") != "NO" and _solo_motivo_orden_vencida(resultado.get("descripcion")):
        logger.info("ORDEN: solo está vencida, se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_orden_vencida=True)

    # Contraste con un CUPS que no distingue simple de contrastado: NO es hallazgo (regla del usuario 2026-11-19).
    # El mismo CUPS se usa para simple y contrastado y la admisión puede irse sin observación de contrastada
    # (antes se exigía la observación, caso 35656; casos 36737 y otros: imposible de llevar)
    if (not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_contraste(resultado.get("descripcion"), datos_admision)):
        logger.info("%s: solo difiere el contraste, se descarta '%s'", tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", procedimientos_coinciden="SI",
                         ajuste_contraste=True)

    # Cantidad 0 leída para un CUPS que sí está en la autorización: mala lectura de la tabla (caso 35942)
    if (not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO" and _cantidad_cero_leida(resultado.get("descripcion"))):
        logger.info("%s: cantidad 0 leída, se descarta '%s'", tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad_cero=True)

    # Cantidad: la anotación "CANTIDAD N" al pie de la autorización (leída por la IA en cantidad_anotada,
    # o en el texto del PDF digital) prevalece sobre la tabla; si coincide con Zeus no es error
    if (not _es_comprobante(tipo_documento) and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_cantidad(resultado.get("descripcion"))):
        zeus = _cantidades_zeus(datos_admision)
        anotada = re.findall(r'\d+', str(resultado.get("cantidad_anotada") or ''))   # "2", "CANTIDAD 2"...
        if ((zeus and len(set(zeus)) == 1 and len(set(anotada)) == 1 and int(anotada[0]) == zeus[0])
                or (len(set(anotada)) == 1 and _anotacion_son_horas(anotada[0], datos_admision))
                or _cantidad_anotada(texto, zeus)
                or _anotacion_texto_igual_zeus(texto, resultado.get("descripcion"), datos_admision)
                or _cantidades_iguales(resultado.get("descripcion"), datos_admision)
                or _bilateral_cubre(resultado.get("descripcion"), texto, resultado)
                or _orden_con_mas_cantidad(tipo_documento, resultado.get("descripcion"))
                or _orden_cubre_zeus(tipo_documento, resultado.get("descripcion"),
                                     resultado.get("cantidades_documento"), datos_admision)
                or _orden_aplicacion_medicamento(tipo_documento, resultado.get("descripcion"), datos_admision,
                                                 resultado.get("cantidades_documento"))):
            logger.info("%s: la cantidad anotada coincide con Zeus, se descarta '%s'",
                        tipo_documento, resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad=True)

    # Soportes del paciente (HC, adicionales): si es del paciente correcto, cualquier otro motivo se descarta
    if ((tipo_documento or '').upper() in TIPOS_SOLO_PACIENTE and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") not in ("NO", "NOMBRE_MAL_ESCRITO", "DOCUMENTO_INCORRECTO")
            and _solo_motivo_paciente(resultado.get("descripcion")) is False):
        logger.info("%s: soporte del paciente, se descarta '%s'", tipo_documento, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_soporte=True)

    # Cantidad autorizada de cada CUPS (la anotación "CANTIDAD N" de cada autorización) frente a Zeus: la IA
    # la transcribe y el sistema compara, porque con varias autorizaciones en un PDF la IA no lo nota sola
    if ((tipo_documento or '').upper() == 'AUTORIZACION' and resultado["tipo"] == "OK"
            and resultado.get("paciente_coincide") != "NO"):
        # La anotación "CANTIDAD N" también cuenta si está en el texto del PDF digital aunque la IA no la haya
        # puesto en cantidad_anotada (caso 38907: Capital Salud, tabla "Cantidad 1" y "CANTIDAD 10" al pie)
        import unicodedata
        en_texto = re.findall(_ANOTACION_CANTIDAD, unicodedata.normalize('NFKD', texto or '').upper())
        distintas = _cantidades_distintas_zeus(resultado.get("cantidades_documento"), datos_admision,
                                               f"{resultado.get('cantidad_anotada') or ''} {' '.join(en_texto)}")
        # Autorizado como BILATERAL con cantidad 1: cubre los dos lados que factura la admisión (caso 37273)
        if distintas and _es_bilateral(texto, resultado) and all(z == 2 * doc for _, doc, z in distintas):
            distintas = []
        if distintas:
            logger.info("AUTORIZACION: cantidad distinta a Zeus %s", distintas)
            resultado.update(tipo="AUTORIZACION", ajuste_cantidad_cups=True, descripcion="; ".join(
                f"Cantidad autorizada en el documento es {doc}, se esperaba {zeus} para el procedimiento {cups}"
                for cups, doc, zeus in distintas) + ".")

    # AUTORIZACION escaneada: documento 1 y admisión 2 puede ser un procedimiento autorizado como BILATERAL que la
    # IA no relacionó con la cantidad (caso 37273, "Tipo de intervención: BILATERAL"). Se pregunta solo eso.
    if ((tipo_documento or '').upper() == 'AUTORIZACION' and imagenes and not _reintento
            and resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and _bilateral_cubre(resultado.get("descripcion"), 'BILATERAL')):
        bilaterales, tokens = _releer_bilateral(client, modelo, imagenes)
        resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
        # Todos los CUPS del hallazgo deben estar autorizados como bilaterales
        del_hallazgo = set(re.findall(r'\b(\d{6})\b', str(resultado.get("descripcion") or '')))
        del_hallazgo = del_hallazgo or set(_cantidades_por_cups(datos_admision))
        if bilaterales and {c.split('-')[0] for c in del_hallazgo} <= bilaterales:
            logger.info("AUTORIZACION: autorizado como BILATERAL, se descarta '%s'", resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad=True,
                             cantidad_anotada="BILATERAL")

    # ORDEN escaneada con hallazgo de cantidad: la IA a veces toma mal la columna "Cant" (caso 37805: a la
    # IZQUIERDA de la descripción, leyó 1 y 1 donde dice 2 EMG y 8 neuroconducción). Se pide solo la cantidad de
    # cada servicio de la admisión, sin decirle la de Zeus; si la orden pide lo mismo o más, no es error.
    if ((tipo_documento or '').upper() == 'ORDEN' and imagenes and not _reintento
            and resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and _solo_motivo_cantidad(resultado.get("descripcion"))):
        leidas, tokens = _releer_cantidades_tabla(client, modelo, imagenes, datos_admision)
        resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
        resultado["llamadas"] = resultado.get("llamadas", 1) + 1
        zeus = {}
        for c, n in _cantidades_por_cups(datos_admision).items():
            zeus[c.split('-')[0]] = zeus.get(c.split('-')[0], 0) + n
        if zeus and all(leidas.get(c, 0) >= n for c, n in zeus.items()):
            logger.info("ORDEN: relectura de cantidades %s cubre Zeus %s, se descarta '%s'",
                        leidas, zeus, resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad=True,
                             cantidades_documento='; '.join(f"{c}:{n}" for c, n in leidas.items()))

    # AUTORIZACION escaneada con hallazgo de cantidad y sin anotación leída: la IA suele tomar la columna de la
    # tabla (1) y no ver "CANTIDAD 8" al pie (caso 35377). Se pide solo la anotación; si es la de Zeus, no hay error.
    if ((tipo_documento or '').upper() == 'AUTORIZACION' and imagenes and not _reintento
            and resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and (resultado.get("ajuste_cantidad_cups") or _solo_motivo_cantidad(resultado.get("descripcion")))
            and _releer_anotacion(resultado.get("cantidad_anotada"), datos_admision)):
        anotada, tokens = _releer_cantidad(client, modelo, imagenes)
        resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
        logger.info("AUTORIZACION: relectura de la anotación de cantidad: '%s'", anotada)
        if (_anotada_igual_zeus(anotada, datos_admision, resultado.get("descripcion"))
                or _anotacion_son_horas(anotada, datos_admision)):
            logger.info("AUTORIZACION: relectura 'CANTIDAD %s' coincide con Zeus, se descarta '%s'",
                        anotada, resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", cantidad_anotada=anotada,
                             ajuste_cantidad=True)
        elif _cups_por_horas(datos_admision):
            # Monitorización por horas: la relectura general toma la tabla (1) y no relaciona "12 HORAS" con la
            # cantidad (caso 37121). Se pregunta solo por las horas; si son las de Zeus, no hay error
            horas, tokens = _releer_horas(client, modelo, imagenes)
            resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
            por_horas = "; ".join(f"{str(c).split(' - ')[0].strip().split('-')[0]}:{horas}"
                                  for c in datos_admision.get('cups') or []
                                  if re.search(r'\bHORAS?\b', _plano_texto(str(c))))
            if horas and (_anotada_igual_zeus(por_horas, datos_admision, resultado.get("descripcion"))
                          or _anotacion_son_horas(por_horas, datos_admision)):
                logger.info("AUTORIZACION: '%s HORAS' coincide con Zeus, se descarta '%s'",
                            horas, resultado.get("descripcion"))
                resultado.update(tipo="OK", descripcion="Documento correcto", cantidad_anotada=f"{horas} HORAS",
                                 ajuste_cantidad=True)
        if resultado["tipo"] != "OK" and _zeus_con_cantidad(datos_admision):
            # La relectura "interpretada" no es estable: con la misma imagen a veces devuelve tabla (1) y anotación
            # (10), y a veces solo el 1 (caso 38907, Capital Salud). Se pide transcribir LITERAL cada renglón que
            # diga "CANTIDAD" y el sistema saca los números: si están TODAS las cantidades de Zeus, la autorización
            # las cubre. Con varias autorizaciones en el PDF también (caso 39142: "CANTIDAD 2" de la EMG y
            # "CANTIDAD 8" de la neuroconducción; la relectura interpretada dio 930860:1, la tabla)
            renglones, tokens = _releer_renglones_cantidad(client, modelo, imagenes)
            resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
            numeros = _numeros_anotados_lista(renglones)
            logger.info("AUTORIZACION: renglones con CANTIDAD %s -> %s", renglones, numeros)
            if _anotaciones_cubren_zeus(numeros, datos_admision):
                logger.info("AUTORIZACION: 'CANTIDAD %s' transcritas coinciden con Zeus, se descarta '%s'",
                            sorted(numeros), resultado.get("descripcion"))
                resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad=True,
                                 cantidad_anotada="; ".join(str(n) for n in sorted({x for x in numeros if x > 1})))

    # Varias AUTORIZACIONES en el PDF (una por hoja) del mismo CUPS, cada una con cantidad 1: la IA las junta en una
    # sola (caso 39860: FOMAG, dos órdenes distintas de 952303 cantidad 1; Zeus 2). Se lee cada hoja por separado
    # (número de autorización, CUPS y cantidad) y el sistema suma las autorizaciones DISTINTAS de cada CUPS
    if ((tipo_documento or '').upper() == 'AUTORIZACION' and len(imagenes or []) >= 2 and not _reintento
            and resultado["tipo"] != "OK" and resultado.get("paciente_coincide") != "NO"
            and (resultado.get("ajuste_cantidad_cups") or _solo_motivo_cantidad(resultado.get("descripcion")))):
        por_hoja, tokens = _releer_autorizaciones_por_hoja(imagenes)
        resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
        zeus = {}
        for c, n in _cantidades_por_cups(datos_admision).items():
            zeus[c.split('-')[0]] = zeus.get(c.split('-')[0], 0) + n
        sumadas = _sumar_autorizaciones([(h, num, _cups_de_zeus(c, zeus), n) for h, num, c, n in por_hoja])
        logger.info("AUTORIZACION: lectura por hoja %s -> %s (Zeus %s)", por_hoja, sumadas, zeus)
        if zeus and all(sumadas.get(c, 0) >= n for c, n in zeus.items()):
            logger.info("AUTORIZACION: las autorizaciones del PDF suman lo de Zeus, se descarta '%s'",
                        resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad=True,
                             cantidades_documento='; '.join(f"{c}:{n}" for c, n in sumadas.items()))

    # PDF digital con varias autorizaciones del mismo CUPS (caso 40964, Salud Total: 891509 x6 y x10 en dos órdenes de
    # direccionamiento; Zeus 16): la IA toma una sola. Se leen del TEXTO número de orden, CUPS y cantidad de cada una
    if ((tipo_documento or '').upper() == 'AUTORIZACION' and resultado["tipo"] != "OK" and (texto or '').strip()
            and resultado.get("paciente_coincide") != "NO"
            and (resultado.get("ajuste_cantidad_cups") or _solo_motivo_cantidad(resultado.get("descripcion")))):
        zeus = {}
        for c, n in _cantidades_por_cups(datos_admision).items():
            zeus[c.split('-')[0]] = zeus.get(c.split('-')[0], 0) + n
        sumadas = _sumar_autorizaciones(_autorizaciones_en_texto(texto, zeus))
        logger.info("AUTORIZACION: autorizaciones del texto %s (Zeus %s)", sumadas, zeus)
        if zeus and all(sumadas.get(c, 0) >= n for c, n in zeus.items()):
            logger.info("AUTORIZACION: las autorizaciones del texto suman lo de Zeus, se descarta '%s'",
                        resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad=True,
                             cantidades_documento='; '.join(f"{c}:{n}" for c, n in sumadas.items()))

    # La autorización trae MÁS cantidad que la admisión y la ORDEN pide lo mismo que la admisión: el error es de
    # la autorización y la admisión está bien (caso 36734: autorización 883101 x2, orden y admisión x1)
    if ((tipo_documento or '').upper() == 'AUTORIZACION' and resultado["tipo"] != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and (_autorizacion_de_mas_con_orden(resultado.get("descripcion"), datos_admision,
                                                resultado.get("cantidades_documento"))
                 # Aplicación de medicamentos: la autorización cubre varias aplicaciones (caso 33971)
                 or _autorizacion_aplicacion_de_mas(resultado.get("descripcion"), datos_admision,
                                                    resultado.get("cantidades_documento"))
                 # Se puede facturar menos de lo autorizado; solo es hallazgo facturar más (caso 35852)
                 or _autorizacion_de_mas(resultado.get("descripcion"), datos_admision,
                                         resultado.get("cantidades_documento")))):
        logger.info("AUTORIZACION con más cantidad que la admisión: se descarta '%s'",
                    resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cantidad_orden=True)

    # ORDEN escaneada con hallazgo que la IA no marcó como manuscrita: formatos impresos llenados a mano (fórmula
    # de Colsanitas, caso 36508: 'TI 1029993091' leído '702996901'). Se pregunta solo eso (consulta corta)
    if ((tipo_documento or '').upper() == 'ORDEN' and resultado["tipo"] != "OK" and imagenes and not _reintento
            and len((texto or '').strip()) < MIN_CARACTERES_TEXTO
            and str(resultado.get("manuscrito") or '').strip().upper() != 'SI'):
        a_mano, tokens = _releer_manuscrito(client, modelo, imagenes)
        resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
        if a_mano:
            resultado["manuscrito"] = "SI"
    # Escaneado con "número de documento incorrecto": la IA pudo tomar el número ESCRITO A MANO junto a la firma (de
    # quien firma, caso 39651: el número manuscrito de quien firma en vez del impreso). Se releen los números IMPRESOS
    if (imagenes and not _reintento and resultado.get("paciente_coincide") == "DOCUMENTO_INCORRECTO"
            and resultado["tipo"] != "OK" and not (texto or '').strip()
            and ((tipo_documento or '').upper() != 'ORDEN'
                 or str(resultado.get("manuscrito") or '').strip().upper() != 'SI')):
        id_adm = re.sub(r'\D', '', datos_admision.get('identificacion') or '')
        # gpt-4o: separa mejor lo impreso de lo manuscrito y en imágenes cuesta menos tokens que el modelo base
        modelo_impresos = (getattr(settings, 'OPENAI_MODEL_FIRMA', '') or os.environ.get('OPENAI_MODEL_FIRMA', '')
                           or MODELO_FIRMA)
        # Primero solo la parte de ARRIBA (datos impresos, sin la firma ni el número escrito a mano junto a ella);
        # si ahí no está el documento de la admisión, la hoja completa
        ids_impresos = []
        for fuente in ([_parte_superior(i, 0.45) for i in imagenes], imagenes):
            fuente = [i for i in fuente if i]
            if not fuente:
                continue
            nombre, leidos, tokens = _releer_nombre(client, modelo_impresos, fuente)
            resultado["tokens"] = [a + b for a, b in zip(resultado["tokens"], tokens)]
            resultado["llamadas"] = resultado.get("llamadas", 1) + 1
            ids_impresos = ids_impresos + leidos
            if id_adm in ids_impresos:
                break
        logger.info("%s: relectura de documentos impresos %s (admisión %s)", tipo_documento, ids_impresos, id_adm)
        if len(id_adm) >= 5 and id_adm in ids_impresos:
            otro_motivo = tipo_ia != "OK" and not _solo_motivo_paciente(descripcion_ia)
            resultado.update(tipo=tipo_ia if otro_motivo else "OK",
                             descripcion=_sin_motivo_paciente(descripcion_ia) if otro_motivo else "Documento correcto",
                             paciente_coincide="SI", identificacion_documento=id_adm,
                             ajuste_relectura_documento=True)

    # ORDEN escrita a mano: la letra del especialista no se lee bien (nombre, procedimiento, fecha); cualquier
    # hallazgo de ese documento se descarta (caso 19671: "Antonio Caicedo" leído como "MARIO CAICEDO")
    if ((tipo_documento or '').upper() == 'ORDEN' and resultado["tipo"] != "OK"
            and str(resultado.get("manuscrito") or '').strip().upper() == 'SI'):
        logger.info("ORDEN manuscrita: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto (orden manuscrita: no se valida)",
                         paciente_coincide="SI", ajuste_manuscrita=True)

    # Hallazgo de procedimientos/cantidades que repite lo mismo de Zeus (caso 34448)
    if resultado["tipo"] != "OK" and _cups_y_cantidades_como_zeus(resultado.get("descripcion"), datos_admision):
        logger.info("CUPS y cantidades iguales a Zeus: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_cups_iguales=True)

    # La IA marcó hallazgo pero sus comparaciones dicen lo mismo en documento y admisión
    if resultado["tipo"] != "OK" and _sin_diferencias(resultado.get("descripcion")):
        logger.info("Hallazgo sin diferencias: se descarta '%s'", resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto", ajuste_sin_diferencias=True)

    _coherencia_tipo_descripcion(resultado)
    return resultado


def _lateralidad_cups(datos_admision: dict) -> str:
    """DERECHA / IZQUIERDA solo si el texto de los CUPS lo dice; 'AP. LATERAL' es proyección, no lado."""
    import re
    import unicodedata
    t = ' '.join(str(c) for c in (datos_admision.get('cups') or []))
    t = unicodedata.normalize('NFKD', t).encode('ascii', 'ignore').decode().upper()
    der, izq = bool(re.search(r'\bDERECH', t)), bool(re.search(r'\bIZQUIERD', t))
    if der and not izq:
        return 'DERECHA'
    if izq and not der:
        return 'IZQUIERDA'
    return 'NO_ESPECIFICA'


def _ajustar_lateralidad_admision(resultado: dict, datos_admision: dict) -> None:
    adm = resultado.get("estudio_admision")
    if isinstance(adm, dict):
        adm["lateralidad"] = _lateralidad_cups(datos_admision)


def _coherencia_tipo_descripcion(resultado: dict) -> None:
    """
    La IA a veces devuelve un tipo de hallazgo con la descripción "Documento correcto"
    (sobre todo tras la re-consulta). Si la descripción dice que está correcto y no hay
    problema de paciente, procedimiento ni firma, el resultado es OK.
    """
    import unicodedata

    def norm(t):
        return unicodedata.normalize('NFKD', str(t or '')).encode('ascii', 'ignore').decode().lower().strip(' .')

    desc = norm(resultado.get("descripcion"))
    sin_problemas = (
        resultado.get("paciente_coincide") != "NO"
        and resultado.get("procedimientos_coinciden") != "NO"
        and not str(resultado.get("firma_paciente", "")).upper() == "NO"
    )
    if resultado.get("tipo") != "OK" and desc in ("documento correcto", "ok", "correcto", "sin hallazgos") and sin_problemas:
        resultado["tipo"] = "OK"
        resultado["descripcion"] = "Documento correcto"
    elif resultado.get("tipo") == "OK":
        resultado["descripcion"] = "Documento correcto"


# Encabezados de secciones con procedimientos ORDENADOS para después (no realizados)
_INICIO_ORDENES = (
    r'plan de tratamiento', r'procedimientos ordenados', r'ordenes medicas', r'ordenes externas',
    r'solicitud(?:es)? de (?:procedimientos|ordenes|examenes)', r'se solicita[n]?', r'se ordena[n]?',
    r'examenes solicitados', r'paraclinicos solicitados', r'conducta',
)
# Encabezados que cierran esa sección
_FIN_ORDENES = (
    r'impresion (?:clinica|diagnostica)', r'diagnostico(?:s)?(?: principal)?', r'atendido por',
    r'firma', r'\[pagina \d+\]', r'revision por sistemas', r'examen fisico', r'conclusion(?:es)?',
)


def _quitar_secciones_ordenes(texto: str) -> str:
    """
    En RESULTADOS/historias clínicas, las secciones "Plan de tratamiento", "Procedimientos
    ordenados", "Se solicita"... son órdenes para después, no lo realizado. Se reemplazan por
    una nota para que la IA no las compare con los CUPS de la admisión.
    """
    import re
    import unicodedata

    def sin_tildes(t):
        return unicodedata.normalize('NFKD', t).encode('ascii', 'ignore').decode()

    lineas = texto.split('\n')
    salida, omitiendo = [], False
    inicio = re.compile(r'^\s*\W*\s*(?:' + '|'.join(_INICIO_ORDENES) + r')\b', re.I)
    fin = re.compile(r'^\s*\W*\s*(?:' + '|'.join(_FIN_ORDENES) + r')\b', re.I)
    for linea in lineas:
        plano = sin_tildes(linea)
        if not omitiendo and inicio.search(plano):
            omitiendo = True
            salida.append("[Sección de procedimientos ORDENADOS para después omitida por el sistema: "
                          "no es lo realizado y no se compara con la admisión]")
            continue
        if omitiendo and fin.search(plano):
            omitiendo = False
        if not omitiendo:
            salida.append(linea)
    return '\n'.join(salida)


def _sin_dato(valor) -> bool:
    v = (str(valor or '')).strip().lower()
    return v in ('', 'no aplica', 'no aparece', 'ninguno', 'n/a', 'na', '-') or v.startswith('no ')


def _tokens_nombre(texto) -> list[str]:
    """'MARQUEZ_ACERO,PEDRO_JULIO' -> ['marquez', 'acero', 'pedro', 'julio'] (sin tildes ni signos)."""
    import re
    import unicodedata
    t = _reparar_texto(str(texto or ''))
    # Apellido con apóstrofo ("PACHON D`ACHIARDI", "D' ACHIARDI", "O'CONNOR"): la partícula va pegada
    # (en SIESA se escribe DACHIARDI, caso 33220)
    t = re.sub(r"(?<![A-Za-z])([A-Za-z])\s*['`\u00b4\u2018\u2019]\s*(?=[A-Za-z])", r"\1", t)
    # Vocal tildada dañada por la codificación de Zeus ("HERNÃ?NDEZ" = HERNÁNDEZ): una sola letra ilegible
    t = re.sub(r'Ã[\?�\u0081\u008d\u008f\u0090\u009d]', '#', t)
    # Letras ilegibles por la codificación ("CASTA?EDA", "CASTA\ufffdEDA") quedan como comodín '#'
    t = re.sub(r'(?<=[A-Za-z\u00C0-\u017F])[\?\ufffd](?=[A-Za-z\u00C0-\u017F])', '#', t)
    t = unicodedata.normalize('NFKD', t).encode('ascii', 'ignore').decode().lower()
    t = re.sub(r'[^a-z#\s]', ' ', t.replace('_', ' '))
    return [p for p in t.split() if len(p) >= 3 and p not in ('del', 'los', 'las', 'cc', 'ti', 'rc')]


def _misma_palabra(a: str, b: str) -> bool:
    """Igualdad de palabras de un nombre; '#' (letra ilegible) vale por cualquier letra."""
    import re
    if a == b:
        return True
    if '#' not in a and '#' not in b:
        return False
    patron, otra = (a, b) if '#' in a else (b, a)
    return bool(re.fullmatch('.'.join(re.escape(parte) for parte in patron.split('#')), otra))


def _buscar_palabra(palabra: str, lista: list) -> str | None:
    return next((x for x in lista if _misma_palabra(palabra, x)), None)


# Palabras que la IA a veces devuelve como "nombre" y no lo son
_ROTULOS_NOMBRE = {'primer', 'primero', 'segundo', 'apellido', 'apellidos', 'nombres'}

_NO_SON_NOMBRE = {'resultado', 'documento', 'informe', 'reporte', 'paciente', 'nombre', 'aparece', 'examen',
                  'estudio', 'historia', 'clinica', 'usuario', 'aplica', 'identificacion', 'datos',
                  # Rótulos de columnas que se pegan al nombre en autorizaciones ("MARTI-TR EDAD")
                  'edad', 'sexo', 'genero', 'fecha', 'nacimiento', 'tipo', 'telefono', 'direccion',
                  'regimen', 'afiliado', 'afiliacion', 'anos', 'meses', 'ciudad', 'municipio'}


def _contiene_todo_el_nombre(nombre: str, datos_admision: dict) -> bool:
    """El nombre leído tiene MÁS palabras que el de Zeus y contiene todas las de Zeus (un apellido de más)."""
    leido = [t for t in _tokens_nombre(nombre) if t not in _NO_SON_NOMBRE]
    zeus = _tokens_nombre(datos_admision.get('paciente'))
    if len(zeus) < 2 or len(leido) <= len(zeus):
        return False
    disponibles = list(leido)
    for z in zeus:
        igual = _buscar_palabra(z, disponibles)
        if igual is None:
            return False
        disponibles.remove(igual)
    return True


def _es_recien_nacido(nombre) -> bool:
    """'HIJA DE MARILYN', 'HIJO DE ...', 'RN DE ...', 'RECIEN NACIDO', 'NN': bebé aún sin nombre registrado."""
    import unicodedata
    n = unicodedata.normalize('NFKD', str(nombre or '')).encode('ascii', 'ignore').decode().upper()
    # 'HIJADEANGI' (pegado en el escaneo, caso 40800)
    return bool(re.search(r'\b(HIJ[OA]|RN|R\.N\.?|NN)\s+(DE|DEL)\b|\bHIJ[OA]DEL?[A-Z]{2,}|\bRECIEN\s+NACID[OA]\b|'
                          r'^\s*(RN|NN)\b', n))


def _es_profesional(nombre, profesionales) -> bool:
    """
    El nombre leído es el de uno de los profesionales del documento (médico que firma con R.M./especialidad),
    tolerando la mala lectura del escaneo (dos nombres leídos pegados y con letras cambiadas): mismos apellidos o nombre
    completo muy parecido.
    """
    from difflib import SequenceMatcher
    leido = [t for t in _tokens_nombre(nombre) if t not in _NO_SON_NOMBRE]
    if len(leido) < 2:
        return False
    for p in profesionales or []:
        prof = [t for t in _tokens_nombre(p) if t not in _NO_SON_NOMBRE]
        if len(prof) < 2:
            continue
        if leido[-2:] == prof[-2:] or SequenceMatcher(None, ''.join(leido), ''.join(prof)).ratio() >= 0.85:
            return True
    return False


_PROFESIONAL_CERCA = re.compile(r'\bR\.?\s*M\b|REGISTRO\s+MEDICO|\bT\.?\s*P\b|TARJETA\s+PROFESIONAL|'
                                r'ESPECIALIDAD|ESPECIALISTA|CARDIOLOG|NEUROLOG|FISIATR|PEDIATR|ORTOPED|RADIOLOG|'
                                r'MEDIC[OA]\s+(GENERAL|ESPECIALISTA|TRATANTE)|MEDICINA\s+(GENERAL|INTERNA|FISICA)')


_medicos_zeus = {'hasta': 0.0, 'nombres': []}


def _nombres_medicos_zeus() -> list:
    """Nombres (tokens) de la tabla Medicos de Zeus, en caché una hora."""
    import time
    from django.db import connections
    if time.monotonic() < _medicos_zeus['hasta']:
        return _medicos_zeus['nombres']
    try:
        with connections['zeussalud'].cursor() as cursor:
            cursor.execute("SELECT nombre FROM Medicos WHERE ISNULL(LTRIM(RTRIM(nombre)), '') <> ''")
            nombres = [_tokens_nombre(_reparar_texto(r[0])) for r in cursor.fetchall()]
    except Exception as exc:
        logger.warning("No se pudo leer la tabla Medicos de Zeus: %s", exc)
        return []
    _medicos_zeus.update(hasta=time.monotonic() + 3600, nombres=[n for n in nombres if len(n) >= 2])
    return _medicos_zeus['nombres']


def _es_nombre_de_medico(nombre, datos_admision: dict, medicos: list | None = None) -> bool:
    """
    True si el nombre leído como paciente es el de un médico de Zeus (todas sus palabras, 2 o más, están en el nombre
    del médico, o comparten 3 o más) y no es el paciente de la admisión.
    """
    leido = {t for t in _tokens_nombre(nombre) if t not in _NO_SON_NOMBRE}
    if len(leido) < 2 or leido <= set(_tokens_nombre(datos_admision.get('paciente'))):
        return False
    for m in (medicos if medicos is not None else _nombres_medicos_zeus()):
        propio = set(m)
        if leido <= propio or len(leido & propio) >= 3:
            return True
    return False


def _nombre_de_profesional_en_texto(nombre, texto) -> bool:
    """PDF digital: el nombre leído aparece en el texto seguido (o precedido) de R.M., registro o especialidad."""
    import unicodedata
    leido = [t for t in _tokens_nombre(nombre) if t not in _NO_SON_NOMBRE]
    if len(leido) < 2 or not texto:
        return False
    t = unicodedata.normalize('NFKD', texto).encode('ascii', 'ignore').decode().upper()
    patron = r'\W+'.join(re.escape(x.upper()) for x in leido[-2:])
    for m in re.finditer(patron, t):
        if _PROFESIONAL_CERCA.search(t[max(0, m.start() - 60):m.end() + 120]):
            return True
    return False


def _documento_de_la_mama(nombre, datos_admision: dict) -> bool:
    """
    Paciente menor de 1 año (a la fecha de la admisión) y el documento está a nombre de otra persona que comparte
    un apellido con él: la orden del recién nacido se hace a nombre de la mamá (caso 33358: orden a nombre de la
    mamá con observación RECIEN NACIDO; el primer apellido de la mamá es el segundo del bebé).
    """
    from difflib import SequenceMatcher
    if not _menor_de_un_ano(datos_admision):
        return False
    apellidos = set(_tokens_nombre(datos_admision.get('apellidos')))
    doc = set(_tokens_nombre(nombre)) - set(_NO_SON_NOMBRE)
    # El escaneo lee mal el apellido ('HERNANDEZ' leído 'HERNAN', caso 40800): comienzo de 5+ letras o muy parecido
    return any(a == d or (min(len(a), len(d)) >= 5 and (a.startswith(d) or d.startswith(a)))
               or (len(a) >= 5 and SequenceMatcher(None, a, d).ratio() >= 0.8)
               for a in apellidos for d in doc)


def _menor_de_un_ano(datos_admision: dict) -> bool:
    """Paciente con menos de un año a la fecha de la admisión."""
    from datetime import date
    try:
        nacimiento = date.fromisoformat(str(datos_admision.get('fecha_nacimiento') or '')[:10])
        referencia = date.fromisoformat(str(datos_admision.get('fecha') or '')[:10] or str(date.today()))
    except ValueError:
        return False
    return 0 <= (referencia - nacimiento).days < 366


def _con_certificado_nacido_vivo(resultado: dict, texto: str) -> bool:
    """El documento identifica al paciente con CN (certificado de nacido vivo): número provisional del bebé."""
    import unicodedata
    ident = unicodedata.normalize('NFKD', str(resultado.get('identificacion_documento') or '')).upper()
    t = unicodedata.normalize('NFKD', texto or '').upper()
    return bool(re.match(r'\s*C\.?\s*N\b', ident) or re.search(r'\bC\.?N\.?\s*\d{8,}', t))


def _clasificar_paciente(resultado: dict, texto: str, datos_admision: dict) -> str:
    """
    Cuando la IA dice que el paciente NO coincide, decide con reglas fijas:
      "misma_persona"      -> mismo nombre en otro formato, o el nombre no se leyó pero el número de
                              documento / el nombre de la admisión aparecen en el texto
      "documento_incorrecto" -> mismo nombre pero otro número de documento
      "nombre_mal_escrito" -> misma persona (mismo número de documento o nombre casi igual) pero con
                              letras distintas en el nombre (PAULA vs PAOLA, RICON vs RINCON)
      "otra_persona"       -> no hay evidencia de que sea el mismo paciente
    """
    import re
    from difflib import SequenceMatcher

    if _mismo_paciente(resultado, datos_admision):
        return "misma_persona"

    # Recién nacido sin registro civil: la orden lo nombra por la mamá ('HIJA DE MARILYN', 'RN DE ...', 'RECIEN
    # NACIDO') y con un número provisional (CN); en SIESA ya tiene su nombre. No es otra persona (caso 36536)
    if _es_recien_nacido(resultado.get('nombre_documento') or resultado.get('paciente_documento')):
        return "misma_persona"
    if _documento_de_la_mama(resultado.get('nombre_documento') or resultado.get('paciente_documento'),
                             datos_admision):
        return "misma_persona"
    # Bebé menor de un año y el documento trae su número de nacido vivo (CN): la orden es del recién nacido
    # aunque el nombre (de la mamá, leído mal del escaneo) no coincida (caso 40800)
    if _menor_de_un_ano(datos_admision) and _con_certificado_nacido_vivo(resultado, texto):
        return "misma_persona"

    # PDF digital: el "paciente" leído es el médico que firma (va con R.M., registro o especialidad, caso 34508)
    if _nombre_de_profesional_en_texto(resultado.get('nombre_documento') or resultado.get('paciente_documento'),
                                       texto):
        return "misma_persona"
    # El "paciente" leído es un médico de Zeus (caso 16218: LORENA LUCIA PLAZAS RUIZ, neuróloga): no es otra persona
    if _es_nombre_de_medico(resultado.get('nombre_documento') or resultado.get('paciente_documento'), datos_admision):
        return "misma_persona"

    # El nombre COMPLETO del paciente de la admisión está escrito en el documento: es su documento,
    # aunque la IA haya tomado otro nombre (el médico que firma, el tecnólogo, quien imprime...).
    adm_completo = _tokens_nombre(datos_admision.get('paciente'))
    if len(adm_completo) >= 2:
        del_texto = _tokens_nombre(texto)
        if all(_buscar_palabra(t, del_texto) for t in adm_completo):
            return "misma_persona"

    adm = _tokens_nombre(datos_admision.get('paciente'))
    doc = [t for t in _tokens_nombre(resultado.get('nombre_documento') or resultado.get('paciente_documento'))
           if t not in _NO_SON_NOMBRE]
    id_adm = re.sub(r'\D', '', datos_admision.get('identificacion') or '')
    id_doc = _id_documento(resultado, id_adm)
    numeros_texto = set(re.findall(r'\d{5,}', re.sub(r'[.,](?=\d{3})', '', texto or '')))
    mismo_id = bool(id_adm) and (id_doc == id_adm or id_adm in numeros_texto)
    # Nombre CORTADO por la EPS (Capital Salud: 'YEIDY ANDREA RIVERA CASTI-TR', caso 36811; 'BENEF. MIA SALOME
    # HERNANDEZ ROJA-HI EDAD 01 MES', caso 36270): la última palabra es el comienzo de un apellido de la admisión o
    # termina en '-' con un pedazo de la siguiente columna. Si lo demás coincide (con una palabra parecida a lo
    # sumo), es el paciente con el nombre de la EPS. Va antes del número: ese formato trae también el documento
    # del cotizante (la mamá), que la IA puede tomar como el del paciente
    nombre_doc = re.sub(r'(?i)^\s*BENEF\w*\.?\s*', '', str(resultado.get('nombre_documento')
                                                       or resultado.get('paciente_documento') or ''))
    nombre_doc = re.sub(r'(?i)\s+EDAD\b.*$', '', nombre_doc).strip()
    sin_corte = [t for t in _tokens_nombre(re.sub(r'-\s*\w{0,3}\s*$', '', nombre_doc))
                 if t not in _NO_SON_NOMBRE]
    cortado = bool(sin_corte) and (re.search(r'-\s*\w{0,3}\s*$', nombre_doc) is not None or any(
        len(sin_corte[-1]) >= 4 and a.startswith(sin_corte[-1]) and a != sin_corte[-1] for a in adm))
    if cortado and len(sin_corte) >= 3 and _nombre_casi_igual(sin_corte, adm):
        return "misma_persona"

    if id_adm and id_doc and len(id_doc) >= 5 and id_doc != id_adm and id_adm not in numeros_texto:
        # Mismo nombre (o casi: una letra distinta) con otro número: es el paciente, pero con el
        # número de documento errado
        if len(doc) >= 2 and (_mismo_paciente(dict(resultado, identificacion_documento=''), datos_admision)
                              or _nombre_casi_igual(doc, adm)):
            return "documento_incorrecto"
        return "otra_persona"

    if len(doc) < 2:
        # El nombre no se leyó (ej. la IA devolvió "RESULTADO").
        # - Escaneado/imagen (sin texto): no hay forma de verificar → no es hallazgo.
        # - PDF digital: el nombre o el documento del paciente deben estar en el texto; si no están,
        #   el documento es de otra persona (ej. PDF de enfermería generado con el paciente equivocado).
        if len((texto or '').strip()) < 50 or mismo_id:
            return "misma_persona"
        return "sin_datos_paciente"

    if _nombre_casi_igual(doc, adm) or mismo_id:
        return "nombre_mal_escrito"
    return "otra_persona"


def _separar_pegadas(doc: list, adm: list) -> list:
    """
    Apellidos o nombres escritos pegados en el documento ('alvarezrodriguez') se separan en las dos palabras
    de la admisión ('alvarez', 'rodriguez'): es una diferencia de formato, no de ortografía.
    """
    salida = []
    for palabra in doc:
        partes = None
        if _buscar_palabra(palabra, adm) is None:
            partes = next(((adm[i], adm[j]) for i in range(len(adm)) for j in range(len(adm))
                           if i != j and adm[i] + adm[j] == palabra), None)
        salida.extend(partes or [palabra])
    return salida


def _nombre_casi_igual(doc: list, adm: list) -> bool:
    """Cada palabra del documento se parece (≥ 0.8) a una distinta de la admisión (URAN / HURAN)."""
    from difflib import SequenceMatcher
    doc = _separar_pegadas(doc, adm)
    disponibles = list(adm)
    if len(doc) < 2:
        return False
    def parecido(palabra, a):
        # Nombre cortado por el ancho del campo de la EPS ('CASTI' por 'CASTILLO', caso 36811): es la misma palabra
        if len(palabra) >= 4 and a.startswith(palabra):
            return 1.0
        return SequenceMatcher(None, palabra, a).ratio()

    # Una sola palabra puede parecerse menos (≥ 0.7) si las demás son iguales: 'RIVERA' por 'RIVEROS' con
    # 'YEIDY ANDREA ... CASTILLO' iguales (caso 36811)
    flojas = 0
    for palabra in doc:
        mejor = max(disponibles, key=lambda a: parecido(palabra, a), default=None)
        r = parecido(palabra, mejor) if mejor is not None else 0
        if r < 0.8:
            flojas += 1
            if r < 0.7 or flojas > 1 or len(doc) < 3:
                return False
        disponibles.remove(mejor)
    return True


def _nombre_en_texto(nombre, texto) -> bool:
    """True si todas las palabras del nombre (≥ 2) aparecen tal cual en el texto del PDF."""
    palabras = [t for t in _tokens_nombre(nombre) if t not in _NO_SON_NOMBRE]
    del_texto = _tokens_nombre(texto)
    return len(palabras) >= 2 and all(_buscar_palabra(p, del_texto) for p in palabras)


def _sin_motivo_paciente(descripcion) -> str:
    """
    La descripción sin las frases sobre el paciente, cuando el sistema ya confirmó que es el mismo (caso 37421:
    "Paciente no corresponde: documento 'X', admisión 'Y'. Procedimiento no coincide: documento '891901',
    admisión '891901'." -> solo la frase del procedimiento, que luego se revisa por su cuenta).
    """
    import re
    partes = [p.strip() for p in re.split(r"(?<=[.;|])\s+(?=[A-ZÁÉÍÓÚÑ])", str(descripcion or '')) if p.strip()]
    quedan = [p for p in partes if not re.match(r"(?i)\s*(paciente no corresponde|nombre del (usuario|paciente)|"
                                                r"n[uú]mero de documento incorrecto)", p)]
    return " ".join(quedan) if quedan else str(descripcion or '')


def _solo_motivo_paciente(descripcion) -> bool:
    """True si el hallazgo solo habla del paciente (para poder anularlo cuando el sistema confirma que es el mismo)."""
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    sobre_paciente = re.search(r'paciente|nombre|usuario|identificacion|documento de identidad|numero de documento', d)
    otros = re.search(r'procedimiento|cups|estudio|firma|vencid|autorizacion|cantidad|legib|lateralidad', d)
    return bool(sobre_paciente and not otros)


def _solo_motivos_corregidos(resultado: dict, ajustes: dict) -> bool:
    """
    True si el sistema corrigió UN solo dato (paciente, procedimiento o firma) y la descripción de la IA
    no habla de nada más: el hallazgo queda resuelto sin volver a llamar a la IA. Con varios ajustes o con
    otros motivos en la descripción se repite la consulta, para que la IA diga si queda algún problema.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(resultado.get("descripcion") or '')).encode('ascii', 'ignore').decode().lower()
    if not d or len(ajustes) != 1:
        return False
    if "paciente_coincide" in ajustes:
        return _solo_motivo_paciente(d)
    if "procedimientos_coinciden" in ajustes:
        return _solo_motivo_procedimiento(d) and not re.search(r'derech|izquierd|lateralidad', d)
    if "firma_paciente" in ajustes:
        return 'firma' in d and not _hay_otros_motivos(d, _OTROS_MOTIVOS.replace('firma|', ''))
    return False


def sin_grupo_inicial(id_doc: str, id_adm: str) -> bool:
    """
    True si el número leído es el de la admisión SIN el primer grupo de miles: "CC 17,325,674" leído como
    "325674" (caso 39423). La IA se come el grupo antes de la primera coma o punto; no es otro documento.
    """
    id_doc, id_adm = str(id_doc or ''), str(id_adm or '')
    return (len(id_doc) >= 6 and len(id_doc) % 3 == 0 and id_adm.endswith(id_doc)
            and 1 <= len(id_adm) - len(id_doc) <= 3)


def _id_documento(resultado: dict, id_adm: str) -> str:
    """
    Número de documento que leyó la IA, solo dígitos. Más de 12 dígitos no es una cédula, TI ni registro
    civil (máximo 11): es un número de fórmula, orden o código de barras tomado por error → se ignora
    (salvo que la admisión también tenga un número así de largo, ej. PEP). Si solo le faltó el primer grupo de
    miles ("17,325,674" leído "325674"), es el de la admisión.
    """
    import re
    id_doc = re.sub(r'\D', '', str(resultado.get('identificacion_documento') or ''))
    if len(id_doc) > 12 and len(id_adm) <= 12:
        return ''
    if sin_grupo_inicial(id_doc, id_adm):
        return id_adm
    return id_doc


def _mismo_paciente(resultado: dict, datos_admision: dict) -> bool:
    """
    True si el documento es del paciente de la admisión aunque la IA diga que no, por
    diferencias solo de FORMATO: nombres en otro orden, guiones, comas, tildes, mayúsculas
    o un nombre/apellido faltante. Un error de ORTOGRAFÍA (PAULA vs PAOLA) NO se tolera:
    es un hallazgo INFORMACION (nombre del usuario incorrecto), aunque el documento coincida.
    """
    import re

    id_adm = re.sub(r'\D', '', datos_admision.get('identificacion') or '')
    id_doc = _id_documento(resultado, id_adm)
    if id_adm and id_doc and len(id_doc) >= 5 and id_doc != id_adm:
        return False  # número distinto: es otra persona aunque el nombre se parezca

    adm = _tokens_nombre(datos_admision.get('paciente'))
    doc = [t for t in _tokens_nombre(resultado.get('nombre_documento') or resultado.get('paciente_documento'))
           if t not in _NO_SON_NOMBRE]
    if not doc:
        # Sin nombre legible: solo el número de documento decide
        return bool(id_adm and id_doc == id_adm)
    # Rótulos del formulario leídos como nombre ("Primer Nombre: LUIS Segundo Nombre: JORGE" leído 'LUIS SEGUNDO
    # JORGE', caso 40623). Solo si no están en el nombre de Zeus (Segundo también es un nombre de pila)
    doc = [t for t in doc if not (t in _ROTULOS_NOMBRE and t not in adm)]
    doc = _separar_pegadas(doc, adm)
    # Nombre repetido para llenar el segundo nombre ("MARIANGEL MARIANGEL GARZON SANCHEZ" de una paciente
    # con un solo nombre): es formato del documento, no otra persona ni error de ortografía
    if len(set(adm)) == len(adm):
        doc = list(dict.fromkeys(doc))
    # Nombre del servicio pegado al nombre del paciente (autorizaciones con el nombre en dos campos:
    # "MIREYA FISICA Y REHABILITACION 1A VEZ CONSUL"): se quitan las palabras del procedimiento
    servicio = set(_tokens_nombre(' '.join(str(c) for c in (datos_admision.get('cups') or []))))
    del_servicio = [t for t in doc if t not in adm and (
        t in servicio or (len(t) >= 4 and any(s.startswith(t) for s in servicio)))]
    pegado_servicio = len(del_servicio) >= 2
    if pegado_servicio:
        doc = [t for t in doc if t not in del_servicio]
    if not adm or not doc or (len(doc) < 2 and not pegado_servicio):
        return False
    disponibles = list(adm)
    # Nombre abreviado (firma o campo corto: "Ann G Carrizo" de ANNY GICED CARRIZO CHOURIO, caso 35838): con
    # menos palabras que Zeus, cada palabra puede ser el comienzo de un nombre o apellido
    abreviado = len(doc) < len(adm)
    for i, palabra in enumerate(doc):
        igual = _buscar_palabra(palabra, disponibles)
        if igual is None and (abreviado or i == len(doc) - 1) and len(palabra) >= 3:
            # Última palabra cortada por el ancho del campo del formulario ("MARTI" de MARTINEZ)
            igual = next((a for a in disponibles if a.startswith(palabra)), None)
        if igual is None:
            return False  # palabra que no está en el nombre de la admisión (otra persona o mal escrita)
        disponibles.remove(igual)
    return True


ALTO_MIN_TRAZO_FIRMA = 18   # pt; las letras vectorizadas de un comprobante miden ~7-12 pt


def _trazos_de_firma(pagina, en_cualquier_altura: bool = False) -> list:
    """
    Curvas con forma de firma manuscrita: altas, no de ancho de página, con varios puntos. En la 1.ª página
    deben estar abajo de la mitad (arriba van el título y los datos); cuando la firma pasa a la 2.ª página
    queda al inicio de la hoja (en_cualquier_altura).
    """
    return [c for c in (pagina.curves or [])
            if ALTO_MIN_TRAZO_FIRMA <= (c['bottom'] - c['top']) <= pagina.height * 0.25
            and (c['x1'] - c['x0']) < pagina.width * 0.6
            and len(c.get('pts') or []) >= 10
            and (en_cualquier_altura or c['top'] >= pagina.height * 0.35)]


def _detectar_firma_pdf(ruta_absoluta: str) -> bool | None:
    """
    Comprobantes digitales de Zeus: la firma del paciente va como imagen dentro del PDF.
    Devuelve True si alguna imagen pequeña (tamaño de firma) tiene trazo visible,
    False si las hay pero están en blanco, None si no se puede saber (escaneado, sin imágenes).
    """
    if not ruta_absoluta.lower().endswith('.pdf'):
        return None
    try:
        import pdfplumber
        with pdfplumber.open(ruta_absoluta) as pdf:
            vistas = 0
            for n, pagina in enumerate(pdf.pages[:3]):
                for img in pagina.images:
                    ancho, alto = img['x1'] - img['x0'], img['bottom'] - img['top']
                    # Una página escaneada completa no es una firma
                    if ancho > pagina.width * 0.6 or alto > pagina.height * 0.4 or ancho < 15 or alto < 8:
                        continue
                    vistas += 1
                    region = pagina.crop((max(img['x0'], 0), max(img['top'], 0),
                                          min(img['x1'], pagina.width), min(img['bottom'], pagina.height)))
                    gris = region.to_image(resolution=100).original.convert('L')
                    pixeles = list(gris.getdata())
                    oscuros = sum(1 for v in pixeles if v < 128)
                    if pixeles and oscuros / len(pixeles) > 0.004:
                        return True
                # Firma dibujada como trazos (vectores) cerca del rótulo "Firma del paciente"
                rotulos = [w for w in pagina.extract_words() if w['text'].lower().startswith('firma')]
                for w in rotulos:
                    trazos = [c for c in (pagina.curves or [])
                              if w['top'] - 120 <= c['top'] <= w['bottom'] + 120
                              and (c['x1'] - c['x0']) < pagina.width * 0.6
                              and len(c.get('pts') or []) >= 4]
                    if trazos:
                        return True
                # PDF "impreso" con todo convertido a vectores (sin texto ni imágenes, caso 33421): las letras
                # son curvas pequeñas (< 15 pt de alto); un trazo de firma es una curva alta en la mitad inferior
                if not rotulos and not pagina.chars and _trazos_de_firma(pagina):
                    return True
                # La firma pasó a la 2.ª página (casos 32828, 35203): queda arriba de la hoja, que solo trae la
                # firma y el rótulo "Firma del paciente: {{FirmaPaciente(0)}}" (puede venir como texto)
                if n > 0 and len(pagina.chars or []) < 120 and _trazos_de_firma(pagina, en_cualquier_altura=True):
                    return True
            return False if vistas else None
    except Exception as exc:
        logger.warning("No se pudo analizar la firma de %s: %s", ruta_absoluta, exc)
        return None


def _consulta_documentada(texto: str, datos_admision: dict) -> bool:
    """
    True si la admisión tiene una CONSULTA de especialista y el documento es la historia clínica
    de esa misma especialidad (ej. CUPS "consulta de primera vez por especialista en medicina física
    y rehabilitación" y documento "CONTROL MEDICINA FISICA Y REHABILITACION").
    """
    import re
    import unicodedata

    def plano(t):
        t = unicodedata.normalize('NFKD', t or '').encode('ascii', 'ignore').decode().upper()
        return ' '.join(re.sub(r'[^A-Z]+', ' ', t).split())

    doc = plano(texto)
    if not doc or not re.search(r'HISTORIA CLINICA|MOTIVO DE CONSULTA|CONSULTA|ENFERMEDAD ACTUAL', doc):
        return False
    for cups in datos_admision.get('cups') or []:
        c = plano(cups)
        if 'CONSULTA' not in c:
            continue
        m = (re.search(r'ESPECIALISTA EN (.+?)(?: CANT.*)?$', c)
             or re.search(r'CONSULTA .*? POR (.+?)(?: CANT.*)?$', c)
             or re.search(r'CONSULTA (.+?)(?: CANT.*)?$', c))
        if not m:
            continue
        especialidad = _norm_especialidad(m.group(1))
        if not especialidad:
            continue
        raices = dict(ESPECIALIDADES).get(especialidad)
        if raices:
            if any(re.search(r, doc) for r in raices):
                return True
        elif especialidad in doc:
            return True
    return False


# Raíces sin tildes: funcionan aunque Zeus entregue "FÃ?SICA" o "NEUROLOGÃ\x8dA".
# El orden importa (neurocirugía y neuropediatría antes que neurología).
ESPECIALIDADES = (
    ('FISIATRIA',        (r'REHABILIT', r'FISIATR')),
    ('NEUROCIRUGIA',     (r'NEUROCIRUG',)),
    ('NEUROPEDIATRIA',   (r'NEUROLOG\w*\W*\w*\W*PEDI', r'NEUROPEDIAT')),
    ('NEUROLOGIA',       (r'NEUROLOG',)),
    ('PSIQUIATRIA',      (r'PSIQUIAT',)),
    ('ANESTESIOLOGIA',   (r'ANESTESIOLOG',)),
    ('ORTOPEDIA',        (r'ORTOPED',)),
    ('MEDICINA_INTERNA', (r'MEDICINA\W+INTERNA',)),
    ('DOLOR',            (r'\bDOLOR\b.*\bPALIATIV', r'CLINICA\W+DEL\W+DOLOR')),
    ('MEDICINA_GENERAL', (r'MEDICINA\W+GENERAL',)),
)


# Procedimientos (no imágenes): palabras equivalentes con que se documentan
_GRUPOS_PROCEDIMIENTO = (
    ('INFILTRAC', 'INYECC', 'INFUSI', 'VISCOSUPLEMENT', 'APLICACION DE', 'BLOQUEO'),
    ('ELECTROMIOGRAF', 'EMG', 'NEUROCONDUC', 'CONDUCCION NERVIOSA'),
    ('ELECTROENCEFALOGRAF', 'EEG', 'VIDEOTELEMETR', 'VIDEO EEG'),
    ('POLISOMNOGRAF', 'ESTUDIO DEL SUENO', 'TITULACION'),
    ('POTENCIALES EVOCADOS', 'POTENCIAL EVOCADO', 'PEATC', 'BERA'),
    ('TERAPIA FISICA', 'FISIOTERAPIA', 'TERAPIA OCUPACIONAL'),
)
_IMAGENES = r'TOMOGRAF|RESONANCIA|RADIOGRAF|ECOGRAF|ULTRASONID|MAMOGRAF|DENSITOMETR|DOPPLER|\bRX\b|\bTAC\b'
_PALABRAS_VACIAS = {'CON', 'SIN', 'DE', 'DEL', 'LA', 'LAS', 'LOS', 'EL', 'EN', 'POR', 'PARA', 'CADA', 'UNO', 'MAS',
                    'O', 'Y', 'A', 'HASTA', 'OTRA', 'OTRO', 'MEDICAMENTO', 'LESIONES', 'SUSTANCIA', 'CANT'}


def _procedimiento_documentado(texto: str, datos_admision: dict) -> bool:
    """
    True si un CUPS de la admisión que NO es imagen ni consulta está documentado en el texto,
    por su palabra principal o un equivalente (ej. CUPS "INFILTRACIÓN INTRALESIONAL" y documento
    "VISCOSUPLEMENTACION (INFILTRACION INTRARTICULAR)"). Las imágenes no se validan así porque
    en ellas importan la región y la lateralidad (eso lo compara _mismo_estudio).
    """
    import re
    import unicodedata

    def plano(t):
        t = unicodedata.normalize('NFKD', t or '').encode('ascii', 'ignore').decode().upper()
        return ' '.join(re.sub(r'[^A-Z]+', ' ', t).split())

    doc = plano(texto)
    if not doc:
        return False
    for cups in datos_admision.get('cups') or []:
        c = plano(re.sub(r'^\s*\S+\s*-\s*', '', cups))  # quita el código
        if not c or 'CONSULTA' in c or re.search(_IMAGENES, c):
            continue
        for grupo in _GRUPOS_PROCEDIMIENTO:
            if any(r in c for r in grupo):
                if any(r in doc for r in grupo):
                    return True
                break
        else:
            palabras = [w for w in c.split() if len(w) >= 5 and w not in _PALABRAS_VACIAS]
            if palabras and palabras[0][:7] in doc:
                return True
    return False


def _norm_especialidad(texto: str) -> str:
    """'MEDICINA FÍSICA Y REHABILITACIÓN' / 'FISIATRIA' / 'MEDICINA FÃ?SICA Y REHABILITACIÃ?N' -> 'FISIATRIA'."""
    import re
    import unicodedata
    t = unicodedata.normalize('NFKD', texto or '').encode('ascii', 'ignore').decode().upper()
    if not t.strip() or t.strip() in ('NO_APLICA', 'NO APLICA', 'NO_ESPECIFICA', 'NO ESPECIFICA'):
        return ''
    for nombre, raices in ESPECIALIDADES:
        if any(re.search(r, t) for r in raices):
            return nombre
    t = re.sub(r'[^A-Z]+', ' ', t)
    for palabra in ('ESPECIALISTA', 'MEDICINA', 'EN', 'POR', 'DE', 'Y'):
        t = re.sub(rf'\b{palabra}\b', ' ', t)
    return ' '.join(t.split())


def _es_comprobante(tipo_documento) -> bool:
    return (tipo_documento or '').upper() in TIPOS_CON_FIRMA


def _descripcion_cups_distintos(tipo_documento, procedimientos, datos_admision) -> str:
    """
    "La orden no trae el CUPS de la admisión: admisión 890274 (CONSULTA DE PRIMERA VEZ...); la orden trae
    890374 (CONSULTA DE CONTROL...)". Del documento se muestran los CUPS parecidos (mismos 4 primeros dígitos,
    o 3) o, si no hay, los primeros. '' si la transcripción no trae códigos.
    """
    filas = {}
    for parte in re.split(r'[;\n]', str(procedimientos or '')):
        codigos = sorted(_codigos_cups(parte))
        if codigos and codigos[0] not in filas:
            nombre = re.sub(r'^\W*' + codigos[0] + r'\W*', '', parte.strip().upper())
            nombre = re.sub(r'\s*\(#?\d+\).*$', '', nombre).strip(' -/')
            filas[codigos[0]] = nombre[:70]
    admision = []
    for c in datos_admision.get('cups') or []:
        partes = str(c).split(' - ', 1)
        codigos = sorted(_codigos_cups(partes[0]))
        if codigos:
            nombre = re.sub(r'\s*\(cant\.\s*\d+\)\s*$', '', _reparar_texto(partes[1] if len(partes) > 1 else ''))
            admision.append((codigos[0], nombre.strip()[:70]))
    if not filas or not admision:
        return ''
    # Consulta: primero la consulta de la MISMA especialidad (caso 38688: admisión 890374 control de neurología; la
    # orden trae control de otorrino 890382 y primera vez de neurología 890274: se muestra la de neurología)
    especialidades = {_norm_especialidad(n) for a, n in admision if a.startswith(('8902', '8903'))} - {''}
    parecidos = ([c for c in filas if c.startswith(('8902', '8903')) and especialidades
                  and _norm_especialidad(filas[c]) in especialidades]
                 or [c for c in filas if any(c[:4] == a[:4] for a, _ in admision)]
                 or [c for c in filas if any(c[:3] == a[:3] for a, _ in admision)])
    mostrar = parecidos or list(filas)[:4]
    resto = len(filas) - len(mostrar)
    doc = {'ORDEN': 'orden', 'AUTORIZACION': 'autorización'}.get((tipo_documento or '').upper(), 'documento')
    del_documento = "; ".join(f"{c} ({filas[c]})" if filas[c] else c for c in mostrar)
    return (f"Procedimiento no coincide: la {doc} no trae el CUPS de la admisión. Admisión: "
            + "; ".join(f"{c} ({n})" if n else c for c, n in admision)
            + f". La {doc} trae: {del_documento}"
            + (f" y {resto} procedimiento(s) más" if resto > 0 and not parecidos else "")
            + f". Corrija el CUPS en la admisión o cargue la {doc} correcta.")


def _codigos_cups(texto) -> set:
    """Códigos CUPS (6 caracteres que empiezan por dígito, ej. 891703, 89070A) presentes en un texto."""
    import re
    return set(re.findall(r'(?<![0-9A-Z])(\d{5}[0-9A-Z])(?![0-9A-Z])', str(texto or '').upper()))


def _mismo_codigo_cups(texto, procedimientos_documento, datos_admision) -> bool:
    """True si el documento trae al menos un código CUPS que también está en la admisión."""
    admision = set()
    for cups in datos_admision.get('cups') or []:
        admision |= _codigos_cups(str(cups).split(' - ')[0])
    return bool(admision & (_codigos_cups(texto) | _codigos_cups(procedimientos_documento)))


def _consulta_en_orden(procedimientos, datos_admision: dict) -> bool:
    """
    True si cada CUPS de la admisión está en la transcripción de la orden/autorización, por código o, si es una
    CONSULTA, por su descripción: misma especialidad y mismo tipo (control / primera vez). En el escaneo el
    código se lee mal ("890374" → "950374") pero la fila dice "NEUROLOGÍA CONTROL" (caso 35639). Un tipo
    distinto sigue siendo hallazgo (caso 36691: control en la orden y primera vez en la admisión).
    """
    import unicodedata

    def plano(t):
        t = unicodedata.normalize('NFKD', _reparar_texto(str(t or ''))).encode('ascii', 'ignore').decode().upper()
        return ' '.join(re.sub(r'[^A-Z]+', ' ', t).split())

    filas = [plano(re.sub(r'\b\d{5,6}(-\d+)?\b', ' ', f)) for f in re.split(r'[;\n]', str(procedimientos or ''))]
    filas = [f for f in filas if f]
    codigos_doc = _codigos_cups(procedimientos)
    cups_adm = datos_admision.get('cups') or []
    if not filas or not cups_adm:
        return False
    hubo_consulta = False
    for cups in cups_adm:
        partes = str(cups).split(' - ', 1)
        codigos = _codigos_cups(partes[0])
        if codigos & codigos_doc:
            continue
        codigo = min(codigos) if codigos else ''
        if not codigo.startswith(('8902', '8903')):
            return False
        desc = plano(partes[1] if len(partes) > 1 else '')
        m = re.search(r'ESPECIALISTA EN (.+?)(?: CANT.*)?$', desc) or re.search(r' POR (.+?)(?: CANT.*)?$', desc)
        especialidad = _norm_especialidad(m.group(1)) if m else ''
        if not especialidad:
            return False
        control = codigo.startswith('8903')
        tipo_si, tipo_no = ((r'\bCONTROL\b|SEGUIMIENTO', r'PRIMERA') if control
                            else (r'PRIMERA', r'\bCONTROL\b|SEGUIMIENTO'))
        if not any(_norm_especialidad(f) == especialidad and re.search(tipo_si, f) and not re.search(tipo_no, f)
                   and not re.search(_IMAGENES, f) for f in filas):
            return False
        hubo_consulta = True
    return hubo_consulta


def _lateralidad_opuesta(doc, adm) -> bool:
    if not isinstance(doc, dict) or not isinstance(adm, dict):
        return False
    lados = {str(doc.get('lateralidad') or '').upper(), str(adm.get('lateralidad') or '').upper()}
    return lados == {'DERECHA', 'IZQUIERDA'}


def _solo_motivo_procedimiento(descripcion) -> bool:
    """True si la descripción del hallazgo solo habla del procedimiento/CUPS y de ningún otro motivo."""
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    # También "El documento reporta RESONANCIA DE CADERA..., mientras que la admisión es RESONANCIA..." (35203)
    sobre_procedimiento = re.search(r'procedimiento|cups|estudio|servicio|no se especifica|no incluye|no aparece|'
                                    r'resonancia|tomograf|radiograf|ecograf|\brx\b|\btac\b|\brm\b', d)
    return bool(sobre_procedimiento and not _hay_otros_motivos(d))


def _diagnostico_como_procedimiento(descripcion, datos_admision: dict) -> bool:
    """
    True si la IA comparó el DIAGNÓSTICO (código CIE-10: letra + 2-3 dígitos, ej. H818, M545, G43X) de una historia
    clínica contra la consulta de la admisión: "Procedimiento realizado no corresponde al de la admisión: documento
    'H818 - OTROS TRASTORNOS DE LA FUNCION VESTIBULAR', admisión '890374 ...'" (caso 7711, escaneado sin texto).
    Un diagnóstico nunca es el procedimiento realizado. Solo para admisiones de consulta.
    """
    import re
    if not _solo_motivo_procedimiento(descripcion):
        return False
    if not any('CONSULTA' in _plano_cups(c) for c in datos_admision.get('cups') or []):
        return False
    m = re.search(r"documento\s*(?:trae|tiene|reporta|es)?\s*:?\s*['\"‘“]?\s*([A-Za-z]\d{2}[0-9Xx]?)\b",
                  str(descripcion or ''), re.IGNORECASE)
    return bool(m and not re.fullmatch(r'\d+', m.group(1)))


def _plano_cups(c) -> str:
    import unicodedata
    return unicodedata.normalize('NFKD', str(c or '')).encode('ascii', 'ignore').decode().upper()


def _cups_y_cantidades_como_zeus(descripcion, datos_admision: dict) -> bool:
    """
    True si un hallazgo de procedimientos/cantidades no tiene ninguna diferencia real con Zeus: los CUPS que
    la IA dice que tiene el documento son los mismos de la admisión y cada "N para CUPS" es la cantidad de
    Zeus. Caso 34448: "Procedimientos no coinciden: documento tiene 871070 y 871040, admisión tiene 871040 y
    871070. Cantidad anotada en documento es 2 para 871070, pero solo 1 para 871040" con Zeus 871070 x2 y
    871040 x1.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    if not d or ' | ' in d or 'se esperaba' in d:
        return False
    if re.search(r'vencid|vigencia|caducad|numero de autorizacion|sin numero|legib|firma|paciente|nombre|'
                 r'identificacion|fecha|tachon|enmendad|lateralidad|izquierd|derech|bilateral|contraste|'
                 r'no cubre|no incluye|falta|no aparece|no se encuentra|valor|copago|cuota', d):
        return False
    zeus = {}
    for c in datos_admision.get('cups') or []:
        m = re.match(r'\s*(\d{5}[0-9A-Za-z])\b.*?(?:\(cant\.\s*(\d+)\))?\s*$', str(c))
        if m:
            zeus[m.group(1).lower()] = int(m.group(2)) if m.group(2) else None

    def codigos(t):
        return set(re.findall(r'\b\d{5}[0-9a-z]\b', t))

    if not zeus or not codigos(d) or not codigos(d) <= set(zeus):
        return False
    comprobado = False
    m = re.search(r'documento\s+tiene\s+(.+?),?\s+(?:y\s+)?(?:la\s+)?admision\s+tiene\s+(.+?)(?:[.;]|$)', d)
    if m:
        if not (codigos(m.group(1)) == codigos(m.group(2)) == set(zeus)):
            return False
        comprobado = True
    cantidades = re.findall(r'\b(\d{1,3})\s+para\s+(?:el\s+)?(?:procedimiento\s+|cups\s+)?(\d{5}[0-9a-z])\b', d)
    for n, cups in cantidades:
        if zeus.get(cups) != int(n):
            return False
    if cantidades:
        comprobado = True
    elif 'cantidad' in d:
        return False   # habla de cantidades sin decir de qué CUPS: no se puede comprobar
    return comprobado


def _sin_diferencias(descripcion) -> bool:
    """
    True si el hallazgo solo compara datos IGUALES: en cada "documento 'X', admisión 'Y'" X e Y tienen las mismas
    palabras (sin importar orden, mayúsculas, tildes ni signos) y no hay otro motivo fuera de esas comparaciones.
    Ej. "Cantidad autorizada incorrecta: documento 'CANTIDAD 2', admisión 'CANTIDAD 2'; procedimientos no
    coinciden: documento '930860, 891509', admisión '930860, 891509'" o "Paciente coincide: documento
    'ROMERO_MORENO,GLADYS_', admisión 'GLADYS ROMERO MORENO'".
    """
    import re
    import unicodedata

    def palabras(t):
        t = unicodedata.normalize('NFKD', t or '').encode('ascii', 'ignore').decode().lower()
        return sorted(re.findall(r'[a-z0-9]+', t))

    d = str(descripcion or '')
    pares = re.findall(r"documento\s*'([^']*)'\s*,?\s*(?:y\s+)?(?:la\s+)?admisi[oó]n\s*'([^']*)'", d, re.IGNORECASE)
    if not pares or any(not palabras(doc) or palabras(doc) != palabras(adm) for doc, adm in pares):
        return False
    # Cada frase debe ser una de esas comparaciones; una frase sin comparación es otro motivo
    # (salvo las que solo confirman que está bien: "Documento correcto", "Sin observaciones", "Todo coincide")
    neutra = re.compile(r'^(?:el\s+)?(?:documento\s+)?(?:es\s+)?correct[oa]s?$|^sin\s+(?:observaciones|hallazgos)$|'
                        r'^todo\s+(?:coincide|correcto)$|^(?:los\s+datos\s+)?coinciden?$', re.IGNORECASE)
    for frase in re.split(r'[;.|]\s+|[;|]', d):
        frase = frase.strip(' .')
        if frase and not neutra.match(frase) and not re.search(r"documento\s*'[^']*'", frase, re.IGNORECASE):
            return False
    return True


_OTROS_MOTIVOS = (r'vencid|vigencia|caducad|numero de autorizacion|sin numero|no cuenta con numero|'
                  r'legib|cantidad|firma|paciente no|nombre|documento de identidad|identificacion|'
                  r'fecha|tachon|enmendad')

# La IA a veces confirma lo que está bien antes del motivo real ("Nombre del usuario correcto; procedimiento
# coincide. Contraste en admisión es SIN...", caso 35656): esas afirmaciones no son otro motivo.
_AFIRMACIONES = (r'\b(el\s+|la\s+)?(nombre(\s+del?\s+(usuario|paciente))?|paciente|documento(\s+de\s+identidad)?|'
                 r'identificacion|fecha|firma|cantidad(es)?|procedimientos?|cups|numero\s+de\s+autorizacion)'
                 r'\s+(es\s+|son\s+|esta\s+|estan\s+)?(correct[oa]s?|coincide[n]?|vigente|presente|legible)\b')


def _hay_otros_motivos(d: str, patron: str = None) -> bool:
    """Busca otros motivos (vencida, nombre, firma...) en la descripción ya normalizada, sin las afirmaciones."""
    import re
    return bool(re.search(patron or _OTROS_MOTIVOS, re.sub(_AFIRMACIONES, ' ', d)))


def _plano(t) -> str:
    import unicodedata
    return unicodedata.normalize('NFKD', str(t or '')).encode('ascii', 'ignore').decode().lower()


def _procedimientos_admision(datos_admision) -> list:
    """Líneas de la admisión con código CUPS (sin insumos de código None ni líneas revertidas), normalizadas."""
    import re
    return [_plano(c) for c in (datos_admision.get('cups') or [])
            if re.match(r'\s*\d', str(c)) and '(revertido)' not in _plano(c)]


def _pide_contraste(texto) -> bool:
    """El texto pide o indica contraste (contrastada, con contraste, con gadolinio...), no 'sin contraste'."""
    import re
    t = re.sub(r'\b(sin|no)\s+(medio\s+de\s+)?contrast\w*', ' ', _plano(texto))
    return bool(re.search(r'contrast|gadolin', t))


def _cups_distingue_contraste(datos_admision) -> bool:
    import re
    return bool(re.search(r'contrast|simple', ' '.join(_procedimientos_admision(datos_admision))))


def _admision_contrastada(datos_admision) -> bool:
    """La observación de la admisión en SIESA (o la descripción del servicio) indica contrastada."""
    return _pide_contraste(datos_admision.get('observacion')) or any(
        _pide_contraste(c) for c in _procedimientos_admision(datos_admision))


def _documento_pide_contraste(descripcion) -> bool:
    """La descripción del hallazgo dice que el DOCUMENTO es contrastado (y la admisión no)."""
    import re
    d = _plano(descripcion)
    return bool(re.search(r'(en\s+(el\s+)?)?(documento|orden|autorizacion)\s+(es|:)\s*con\b'
                          r'|(documento|orden|autorizacion)\s+(\w+\s+){0,2}(incluye|pide|indica|solicita|especifica|'
                          r'menciona|tiene|refiere|dice)\w*\s+(\w+\s+){0,3}(contrast|gadolin)'
                          r'|(documento|orden|autorizacion)\s+(\w+\s+){0,3}contrastad', d))


def _falta_observacion_contraste(tipo_documento, resultado, texto, datos_admision) -> bool:
    """
    Orden o autorización que pide el estudio CONTRASTADO, con un CUPS que no distingue simple de contrastado,
    y la admisión en SIESA sin la observación de contrastada: es hallazgo (caso 35656).
    """
    if (tipo_documento or '').upper() not in ('ORDEN', 'AUTORIZACION'):
        return False
    if _cups_distingue_contraste(datos_admision) or _admision_contrastada(datos_admision):
        return False
    leido = resultado.get('contraste_documento')
    return _pide_contraste(leido) and (not (texto or '').strip() or _pide_contraste(texto))


def _solo_motivo_contraste(descripcion, datos_admision) -> bool:
    """
    True si el único motivo es el contraste ("la orden incluye contraste… la admisión no especifica
    contraste") y los CUPS de la admisión no dicen simple / sin contraste / con contraste: ese CUPS se usa
    igual para el estudio simple y el contrastado (en la orden se anota como observación).
    """
    import re
    import unicodedata

    def plano(t):
        return unicodedata.normalize('NFKD', str(t or '')).encode('ascii', 'ignore').decode().lower()

    d = plano(descripcion)
    cups = ' '.join(_procedimientos_admision(datos_admision))
    # "no aparece / no incluye contraste" habla del contraste mismo, no de otro procedimiento
    sin_contraste = re.sub(r'\bno\s+(se\s+)?(aparece|incluye|especifica|menciona|indica|registra|refiere|cubre|tiene)'
                           r'\s+((el|la|un|uso|medio|de|del)\s+)*contrast\w*', ' ', d)
    otro = re.search(r'no incluye|no aparece|no cubre|no corresponde|en lugar de|en vez de|otra region|'
                     r'lateralidad|derech|izquierd', _quitar_procedimiento_de_mas(sin_contraste))
    return bool(re.search(r'contrast', d) and not re.search(r'contrast|simple', cups)
                and not otro and not _hay_otros_motivos(d))


# Frases que dicen que el documento trae un procedimiento que NO está en la admisión (de más, no faltante):
# "la RM de pelvis no está en la admisión", "no fue facturada", "solo se tomó…"
_PROCEDIMIENTO_DE_MAS = (
    r'\bno\s+(esta|estan|aparece|aparecen|se\s+encuentran?|figuran?|se\s+incluyen?|estan?\s+incluid[oa]s?|'
    r'fue\s+facturad[oa]|fueron\s+facturad[oa]s|se\s+facturo)\s+'
    r'((en|dentro|de|la|los|las|el|lo)\s+)*admision\w*'
    r'|\bno\s+(fue|fueron)\s+(tomad|realizad|facturad)\w*'
    r'|\bsolo\s+se\s+(tomo|realizo|facturo)')


def _quitar_procedimiento_de_mas(d: str) -> str:
    import re
    return re.sub(_PROCEDIMIENTO_DE_MAS, ' ', d)


def _cantidades_esperadas(descripcion) -> list:
    """
    Cantidades de la admisión en un hallazgo cuyo único motivo es la cantidad ("Cantidad autorizada para
    RADIOGRAFÍA DE CADERA es 1, se esperaba 2; ..."); [] si el hallazgo trae otro motivo.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    if not _solo_motivo_cantidad(d):
        return []
    return [int(n) for n in re.findall(r'se esperaba(?:n)?\s+(\d+)', d)]


def _es_bilateral(texto='', resultado=None) -> bool:
    """El documento autoriza el procedimiento como BILATERAL (tipo de intervención, lateralidad u observación)."""
    import re
    import unicodedata
    resultado = resultado or {}
    estudio = resultado.get("estudio_documento") or {}
    lat = str(estudio.get("lateralidad") or '') if isinstance(estudio, dict) else ''
    fuentes = " ".join([texto or '', lat, str(resultado.get("procedimientos_documento") or '')])
    t = unicodedata.normalize('NFKD', fuentes).encode('ascii', 'ignore').decode().upper()
    # "LATERALIDAD DERECHO E IZQUIERDO" (Capital Salud, caso 37017) también son los dos lados
    return bool(re.search(r'\bBILATERAL\b|\bAMBOS (OIDOS|OJOS|LADOS|MIEMBROS)\b|'
                          r'\bDERECH[OA]S?\s*(E|Y|-|/|,)\s*IZQUIERD[OA]S?\b|'
                          r'\bIZQUIERD[OA]S?\s*(E|Y|-|/|,)\s*DERECH[OA]S?\b', t))


def _bilateral_cubre(descripcion, texto='', resultado=None) -> bool:
    """
    Hallazgo de cantidad en el que el documento autoriza 1 y la admisión factura 2, y el procedimiento está
    autorizado como BILATERAL: un estudio por cada lado, cantidad 1 bilateral = 2 (caso 37273, 954626 Sanitas).
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    if not _solo_motivo_cantidad(d) or not _es_bilateral(texto, resultado):
        return False
    pares = [(int(a), int(b)) for a, b in re.findall(r'\bes\s+(\d{1,3}),?\s*(?:y\s+|pero\s+)?se esperaba(?:n)?\s+(\d{1,3})', d)]
    pares += [(int(a), int(b)) for a, b in re.findall(r"documento\s*'(\d{1,3})',\s*admision\s*'(\d{1,3})'", d)]
    return bool(pares) and all(b == 2 * a for a, b in pares)


def _solo_motivo_cantidad(descripcion) -> bool:
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    # "Procedimiento coincide en nombre, pero no en cantidad": el nombre del procedimiento, no el del paciente
    # (caso 37965; antes de quitar las afirmaciones, que dejarían suelto "en nombre")
    d = re.sub(r'\bcoincide[n]?\s+en\s+(el\s+)?nombre\b', ' coincide ', d)
    # "Nombre del usuario correcto; procedimiento ... coincide" confirma, no es otro motivo (caso 35704)
    d = re.sub(_AFIRMACIONES, ' ', d)
    # "cantidad (2) no corresponde a la admisión (1)" habla de la cantidad, no de otro motivo (caso 37439)
    d = re.sub(r'(cantidad[^.;]{0,40}?)\bno (corresponde|coincide)\b', r'\1 distinta', d)
    return 'cantidad' in d and not re.search(r'vencid|vigencia|nombre|identificacion|firma|legib|no cubre|'
                                             r'no incluye|no corresponde|numero de autorizacion|sin numero', d)


def _cantidad_cero_leida(descripcion) -> bool:
    """
    El único motivo es que la IA leyó cantidad 0 para un CUPS que SÍ está en el documento ("no cubre el
    procedimiento, ya que la cantidad autorizada es 0 para el CUPS 879420, se esperaba 1", caso 35942). Una
    autorización aprobada nunca autoriza 0: la columna está corrida o el número no se leyó.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    # "no cubre ... ya que/porque la cantidad..." habla de la cantidad, no de otro procedimiento
    d = re.sub(r'no (cubre|incluye)[^.;]*?(ya que|porque|pues|debido a que|dado que)', ' ', d)
    # "... es 0, lo que no cubre la admisión que requiere 1" (caso 40143): la consecuencia de la cantidad
    d = re.sub(r'(cantidad[^.;]*?),?\s*(lo que|por lo que|que)\s+no (cubre|incluye)\b[^.;]*', r'\1', d)
    # El 0 puede ir seguido de coma o punto ("es 0, mientras que...", caso 38243), no de decimales (0,5 / 0.0)
    cero = re.search(r'cantidad[^.;\d]{0,40}?\b(es|de|:|=|en el documento es)?\s*[\'"(]?0[\'")]?(?!\d|[.,]\d)', d) \
        or re.search(r'documento\s*[\'"(]0[\'")]', d)
    return bool(cero) and _solo_motivo_cantidad(d)


def _orden_con_mas_cantidad(tipo_documento, descripcion) -> bool:
    """
    ORDEN que pide MÁS de lo que factura la admisión ("cantidad es 6, se esperaba 1"; "Cantidad en documento
    (4) ... admisión (1)"): la orden cubre varias sesiones y cada admisión factura las suyas; no es error.
    """
    import re
    if (tipo_documento or '').upper() != 'ORDEN' or not _solo_motivo_cantidad(descripcion):
        return False
    numeros = [int(n) for n in re.findall(r'(?<!\d)(?<!\d[.,])(\d{1,3})(?!\d)(?![.,]\d)', str(descripcion))]
    return len(numeros) == 2 and numeros[0] > numeros[1]


def _orden_cubre_zeus(tipo_documento, descripcion, cantidades_documento, datos_admision: dict) -> bool:
    """
    ORDEN con hallazgo solo de cantidad cuyas cantidades leídas por la IA ('930860:4; 891509:16') cubren las de
    Zeus para cada CUPS: no hay error, aunque la descripción diga otra cosa (caso 38055: "Cantidad en la orden
    excede la admisión: documento 'ORDEN', admisión '38055'", con la orden igual a Zeus).
    """
    if (tipo_documento or '').upper() != 'ORDEN' or not _solo_motivo_cantidad(descripcion):
        return False
    leidas = _parsear_cantidades(cantidades_documento)
    zeus = {}
    for c, n in _cantidades_por_cups(datos_admision).items():
        zeus[c.split('-')[0]] = zeus.get(c.split('-')[0], 0) + n
    return bool(leidas and zeus) and all(leidas.get(c, 0) >= n for c, n in zeus.items())


def _cups_aplicacion_medicamento(datos_admision: dict) -> set:
    """CUPS de la admisión que son aplicación de medicamentos (9929xx, inyección, infusión...)."""
    import re
    import unicodedata
    zeus = _cantidades_por_cups(datos_admision)
    textos = {}
    for c in datos_admision.get('cups') or []:
        m = re.search(r'^\s*(\S+)\s*-\s*(.*)', str(c))
        if m:
            textos[m.group(1).upper()] = unicodedata.normalize('NFKD', m.group(2)).encode('ascii', 'ignore').decode().upper()
    return {c for c in zeus if c.startswith('9929') or re.search(_APLICACION_MEDICAMENTO, textos.get(c, ''))}


def _orden_aplicacion_medicamento(tipo_documento, descripcion, datos_admision: dict, cantidades_documento='') -> bool:
    """
    ORDEN de aplicación de medicamentos (992990 inyección, infusión...): el médico ordena varias aplicaciones y
    cada admisión factura la del día. La cantidad distinta no es hallazgo, aunque la IA no diga cuánto pide la
    orden ("Procedimiento 992990 en el documento no coincide con el de la admisión (cantidad 1)", caso 37873).
    Solo sigue siendo hallazgo si la orden leída pide MENOS que la admisión.
    """
    import re
    if (tipo_documento or '').upper() != 'ORDEN' or not _solo_motivo_cantidad(descripcion):
        return False
    zeus = _cantidades_por_cups(datos_admision)
    aplicacion = _cups_aplicacion_medicamento(datos_admision)
    if not aplicacion:
        return False
    reclamados = [c for c in re.findall(r'\b(\d{6})\b', str(descripcion)) if c in zeus] or list(zeus)
    if not set(reclamados) <= aplicacion:
        return False   # habla de otro procedimiento
    leidas = _parsear_cantidades(cantidades_documento)
    return all(leidas.get(c, zeus[c]) >= zeus[c] for c in reclamados)


def _cantidades_iguales(descripcion, datos_admision: dict) -> bool:
    """
    La IA marca hallazgo de cantidad pero su propia descripción dice que son iguales ("Cantidad autorizada en
    el documento es 2, mientras que la admisión es 2. Documento correcto") y Zeus tiene esa cantidad.
    Un "Procedimiento no coincide: documento 'X', admisión 'X'" con X idéntico tampoco es motivo.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    d = re.sub(r"procedimiento no coincide: documento '([^']*)', admision '\1'\.?", ' ', d)
    if not _solo_motivo_cantidad(d) or re.search(r'procedimiento|no coincide con el', d):
        return False
    numeros = [int(n) for n in re.findall(r'(?<!\d)(?<!\d[.,])(\d{1,3})(?!\d)(?![.,]\d)', d)]
    zeus = _cantidades_zeus(datos_admision)
    return len(numeros) >= 2 and len(set(numeros)) == 1 and numeros[0] in zeus


def _cantidad_documento_en_zeus(descripcion, datos_admision: dict) -> bool:
    """
    Hallazgo de cantidad ("Cantidad autorizada en el documento es 2, se esperaba 1 para el procedimiento
    873420") en el que la cantidad del DOCUMENTO es la que hoy tiene Zeus para ese CUPS: la admisión se
    corrigió en SIESA (o la IA comparó con un dato viejo).
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    if not _solo_motivo_cantidad(d):
        return False
    por_cups = _cantidades_por_cups(datos_admision)
    pares =re.findall(r'(?<!\d)(\d{1,3})(?![\d.,]\d)[^;]{0,40}?se esperaba(?:n)?\s+(\d{1,3})([^;]*)', d)
    if not pares or not por_cups:
        return False
    for doc, _, resto in pares:
        codigos = [c for c in _codigos_cups(resto) if c in por_cups]
        if codigos:
            if int(doc) not in (por_cups[codigos[0]], _cantidad_familia(codigos[0], por_cups)):
                return False
        elif len(por_cups) != 1 or int(doc) not in por_cups.values():
            return False
    return True


def _cantidades_por_cups(datos_admision: dict) -> dict:
    """{CUPS: cantidad total en la admisión} (suma las filas repetidas del mismo CUPS)."""
    import re
    por_cups = {}
    for c in datos_admision.get('cups') or []:
        m = re.search(r'^\s*(\S+)\s*-.*\(cant\.\s*(\d+)\)', str(c))
        if m:
            por_cups[m.group(1).upper()] = por_cups.get(m.group(1).upper(), 0) + int(m.group(2))
    return por_cups


def _parsear_cantidades(texto) -> dict:
    """'883101:1; 891509:8' → {'883101': 1, '891509': 8} (el mismo CUPS repetido se suma)."""
    import re
    salida = {}
    for cups, cantidad in re.findall(r'(\d{6})(?:-\d{1,2})?\s*[:=]\s*(\d{1,3})(?!\d)', str(texto or '')):
        salida[cups] = salida.get(cups, 0) + int(cantidad)
    return salida


def _autorizacion_de_mas_con_orden(descripcion, datos_admision: dict, cantidades_autorizacion='') -> bool:
    """
    Hallazgo de cantidad de la AUTORIZACION que trae MÁS que la admisión, y la ORDEN de la admisión (sus
    cantidades en datos_admision['cantidades_orden']) pide exactamente lo de Zeus: la autorización está mal y la
    admisión bien; no es hallazgo de facturación. Si la orden no se conoce o pide más, sigue (caso 33030).
    """
    import re
    if not _solo_motivo_cantidad(descripcion):
        return False
    orden = _parsear_cantidades(datos_admision.get('cantidades_orden'))
    zeus = _cantidades_por_cups(datos_admision)
    if not orden or not zeus:
        return False
    # Qué CUPS reclama el hallazgo: los de la descripción, o los de la autorización, o todos los de Zeus
    reclamados = [c for c in re.findall(r'\b(\d{6})\b', str(descripcion)) if c in zeus]
    autorizacion = _parsear_cantidades(cantidades_autorizacion)
    if not reclamados:
        reclamados = [c for c in autorizacion if c in zeus] or list(zeus)
    for cups in set(reclamados):
        if orden.get(cups) != zeus[cups]:
            return False
        if cups in autorizacion and autorizacion[cups] <= zeus[cups]:
            return False   # la autorización trae menos: sigue siendo hallazgo
    # La descripción debe decir que el documento trae MÁS ("es 2, se esperaba 1"; "documento '2', admisión '1'")
    numeros = [int(n) for n in re.findall(r'(?<!\d)(?<!\d[.,])(\d{1,3})(?!\d)(?![.,]\d)', str(descripcion))]
    if autorizacion:
        return any(autorizacion.get(c, 0) > zeus[c] for c in reclamados)
    return len(numeros) == 2 and numeros[0] > numeros[1]


_APLICACION_MEDICAMENTO = r'INYECC|INFUSI|APLICACION DE|ADMINISTRACION DE MEDICAMENTO'


def _autorizacion_aplicacion_de_mas(descripcion, datos_admision: dict, cantidades_autorizacion='') -> bool:
    """
    Aplicación de medicamentos (CUPS 9929xx "inyección o infusión de otra sustancia terapéutica"): la EPS
    autoriza VARIAS aplicaciones y cada admisión factura la que se aplicó ese día. Si la autorización trae MÁS
    que la admisión no es hallazgo, aunque la orden no diga cantidad (caso 33971: FOMAG autoriza 992990 x2,
    admisión x1). Si trae menos, sigue siendo hallazgo.
    """
    import re
    import unicodedata
    if not _solo_motivo_cantidad(descripcion):
        return False
    zeus = _cantidades_por_cups(datos_admision)
    textos = {}
    for c in datos_admision.get('cups') or []:
        m = re.search(r'^\s*(\S+)\s*-\s*(.*)', str(c))
        if m:
            textos[m.group(1).upper()] = unicodedata.normalize('NFKD', m.group(2)).encode('ascii', 'ignore').decode().upper()
    aplicacion = {c for c in zeus if c.startswith('9929') or re.search(_APLICACION_MEDICAMENTO, textos.get(c, ''))}
    if not aplicacion:
        return False
    reclamados = [c for c in re.findall(r'\b(\d{6})\b', str(descripcion)) if c in zeus]
    autorizacion = _parsear_cantidades(cantidades_autorizacion)
    if not reclamados:
        reclamados = [c for c in autorizacion if c in zeus] or list(zeus)
    if not set(reclamados) <= aplicacion:
        return False   # el hallazgo habla de otro procedimiento
    if autorizacion and any(c in autorizacion for c in reclamados):
        return all(autorizacion.get(c, zeus[c]) >= zeus[c] for c in reclamados) and \
            any(autorizacion.get(c, 0) > zeus[c] for c in reclamados)
    # Sin cantidades leídas: la descripción debe decir que el documento trae MÁS ("es 2, se esperaba 1")
    pares = re.findall(r'(?<!\d)(\d{1,3})(?![\d.,]\d)[^;]{0,40}?se esperaba(?:n)?\s+(\d{1,3})', str(descripcion))
    if pares:
        return all(int(doc) > int(esp) for doc, esp in pares)
    numeros = [int(n) for n in re.findall(r'(?<!\d)(?<!\d[.,])(\d{1,3})(?!\d)(?![.,]\d)', str(descripcion))]
    return len(numeros) == 2 and numeros[0] > numeros[1]


def _autorizacion_de_mas(descripcion, datos_admision: dict, cantidades_autorizacion='') -> bool:
    """
    La AUTORIZACION trae MÁS cantidad que la admisión: no es hallazgo, se puede facturar menos de lo autorizado
    (caso 35852: Salud Total autoriza 930860 x8 y la admisión factura 930860-4 x4). Solo es hallazgo cuando la
    admisión factura MÁS de lo autorizado. Compara por código base (Zeus '930860-4' = '930860').
    """
    import re
    if not _solo_motivo_cantidad(descripcion):
        return False
    zeus = {}
    for c, n in _cantidades_por_cups(datos_admision).items():
        zeus[c.split('-')[0]] = zeus.get(c.split('-')[0], 0) + n
    if not zeus:
        return False
    # "documento '2' para EMG, admisión '2'; documento '8' para neuroconducción, admisión '1'" (caso 38747,
    # Capital Salud con "CANTIDAD 8" al pie): los números de la descripción son los de las anotaciones; las
    # cantidades guardadas pueden ser las de la tabla (1). Si en todos el documento trae lo mismo o más, no es error
    pares_doc = [(int(d), int(a)) for d, a in re.findall(
        r"documento\s*'(\d{1,3})'[^;']{0,60}?admisi[oó]n\s*'(\d{1,3})'", str(descripcion), re.IGNORECASE)]
    if pares_doc:
        return all(d >= a for d, a in pares_doc) and any(d > a for d, a in pares_doc)
    reclamados = [c for c in re.findall(r'\b(\d{6})\b', str(descripcion)) if c in zeus]
    autorizacion = _parsear_cantidades(cantidades_autorizacion)
    if autorizacion and any(c in autorizacion for c in (reclamados or zeus)):
        cups = [c for c in (reclamados or zeus) if c in autorizacion]
        return all(autorizacion[c] >= zeus[c] for c in cups) and any(autorizacion[c] > zeus[c] for c in cups)
    # Sin cantidades leídas: la descripción debe decir que el documento trae MÁS ("es 8, se esperaba 4")
    pares = re.findall(r'(?<!\d)(\d{1,3})(?![\d.,]\d)[^;]{0,40}?se esperaba(?:n)?\s+(\d{1,3})', str(descripcion))
    if pares:
        return all(int(doc) > int(esp) for doc, esp in pares)
    numeros = [int(n) for n in re.findall(r'(?<!\d)(?<!\d[.,])(\d{1,3})(?!\d)(?![.,]\d)',
                                          re.sub(r'\b\d{6}(?:-\d{1,2})?\b', ' ', str(descripcion)))]
    return len(numeros) == 2 and numeros[0] > numeros[1]


def _cantidad_familia(cups: str, por_cups: dict, en_documento=()) -> int:
    """
    Cantidad de Zeus del CUPS más la de los CUPS de la misma familia (mismos 5 primeros dígitos) que no están
    en el documento. Caso 34348: la autorización da 873420 (rodilla AP-lateral) x2 y la admisión factura
    873420 x1 + 873422 (rodillas comparativas) x1.
    """
    return por_cups.get(cups, 0) + sum(n for c, n in por_cups.items()
                                       if c != cups and c[:5] == cups[:5] and c not in en_documento)


def _cantidades_distintas_zeus(cantidades_documento, datos_admision: dict, cantidad_anotada='') -> list:
    """
    [(cups, cantidad_documento, cantidad_zeus)] de los CUPS que están en la autorización y en la admisión con
    distinta cantidad ('930860:2; 891509:8' frente a 891509 cant. 1). Los CUPS que no están en ambos los
    revisa la verificación de procedimientos.
    """
    import re
    por_cups = _cantidades_por_cups(datos_admision)
    documento = {}   # el mismo CUPS en dos autorizaciones del PDF se suma
    for cups, cantidad in re.findall(r'(\d{6})(?:-\d{1,2})?\s*[:=]\s*(\d{1,3})(?!\d)', str(cantidades_documento or '')):
        documento[cups] = documento.get(cups, 0) + int(cantidad)
    # La anotación "CANTIDAD N" prevalece sobre la tabla: si la IA la leyó y es la cantidad de Zeus, ese CUPS
    # está bien aunque en cantidades_documento haya puesto la de la tabla (caso 35215: tabla 1, "CANTIDAD 2")
    anotadas = {int(n) for n in re.findall(r'\d{1,3}', str(cantidad_anotada or ''))}
    return [(cups, cantidad, por_cups[cups]) for cups, cantidad in documento.items()
            # Solo cuando la admisión factura MÁS de lo autorizado: facturar menos no es hallazgo (caso 35852)
            if cups in por_cups and cantidad > 0 and cantidad < por_cups[cups] and por_cups[cups] not in anotadas
            and cantidad != _cantidad_familia(cups, por_cups, documento)]


def _cantidades_zeus(datos_admision: dict) -> list:
    """Cantidades de cada CUPS de la admisión ('873411 - RADIOGRAFÍA ... (cant. 2)')."""
    import re
    return [int(m.group(1)) for c in (datos_admision.get('cups') or [])
            for m in [re.search(r'\(cant\.\s*(\d+)\)', str(c))] if m]


def _cantidad_anotada(texto: str, esperadas: list) -> bool:
    """True si el PDF trae "CANTIDAD N" (anotación al pie) con la cantidad esperada para cada procedimiento."""
    import re
    import unicodedata
    if not esperadas or len(set(esperadas)) != 1:
        return False
    n = esperadas[0]
    t = unicodedata.normalize('NFKD', texto or '').upper()
    # "CANTIDAD 8", o las horas de una monitorización ("12 HORAS", "8H"): las horas son la cantidad (caso 37121)
    # "CANTIDAD #8" / "CANTIDAD No. 8" también (caso 37874)
    anotadas = re.findall(rf'\bCANTIDAD\s*(?:[:=#]|N[O°º]\.?)?\s*{n}\b|\b{n}\s*(?:HORAS?|HRS?|H)\b', t)
    return len(anotadas) >= len(esperadas)


_ANOTACION_CANTIDAD = r'\bC?CANTIDAD\s*(?:[:=#]|N[O°º]\.?)?\s*(\d{1,3})\b(?![.,]\d)'


def _anotadas_por_autorizacion(texto: str) -> str:
    """
    Anotación "CANTIDAD N" de cada autorización de un PDF digital, por CUPS ('891509:8; 930860:2'). El PDF puede
    traer varias autorizaciones, cada una con su anotación al pie (caso 37874: "CANTIDAD #8" para 891509).
    """
    import unicodedata
    t = unicodedata.normalize('NFKD', texto or '').upper()
    partes = []
    for bloque in re.split(r'AUTORIZACION DE SERVICIOS', t)[1:] or [t]:
        servicios = re.search(r'SERVICIOS\s+AUTORIZADOS(.*)', bloque, re.DOTALL)
        anotadas = re.findall(_ANOTACION_CANTIDAD, servicios.group(1) if servicios else '')
        codigos = re.findall(r'(?m)^\s*(\d{6})\b', servicios.group(1)) if servicios else []
        if codigos and anotadas:
            partes += [f"{c}:{anotadas[-1]}" for c in dict.fromkeys(codigos)]
    return '; '.join(partes)


def _anotacion_texto_igual_zeus(texto: str, descripcion, datos_admision: dict) -> bool:
    """
    Hallazgo de cantidad en un PDF digital cuya anotación "CANTIDAD N" de cada autorización es la cantidad de Zeus
    para ese CUPS. Si el hallazgo no nombra el CUPS por código, todas las de la admisión deben tener su anotación.
    """
    if not texto or not _solo_motivo_cantidad(descripcion):
        return False
    anotadas = _anotadas_por_autorizacion(texto)
    if not anotadas or not _anotada_igual_zeus(anotadas, datos_admision, descripcion):
        return False
    if re.search(r'\b\d{6}\b', str(descripcion or '')):
        return True
    zeus = {c.split('-')[0] for c in _cantidades_por_cups(datos_admision)}
    return zeus <= set(_parsear_cantidades(anotadas))


def _es_particular(datos_admision: dict) -> bool:
    """Admisión facturada a un contrato PARTICULAR (tarifa plena, descuentos, bono): el paciente paga."""
    contrato = str(datos_admision.get('contrato') or '').upper()
    if contrato:
        return 'PARTICULAR' in contrato
    return 'PARTICULAR' in str(datos_admision.get('entidad') or '').upper()


def _es_anestesia(datos_admision: dict) -> bool:
    """
    Admisión que solo factura anestesiología (consulta 890226/890326, soporte anestésico 998701 o sedación 998702):
    complemento de la resonancia bajo sedación, se factura aparte y sus documentos no se validan (caso 15798).
    """
    import re
    from gedocumental.services.validacion_paciente import CUPS_ANESTESIA
    codigos = [m.group(1) for c in (datos_admision.get('cups') or [])
               if (m := re.match(r'\s*(\d{6})', str(c)))]
    return bool(codigos) and all(c in CUPS_ANESTESIA for c in codigos)


def _es_soat(datos_admision: dict) -> bool:
    """Admisión de una aseguradora SOAT (accidente de tránsito): su 'autorización' es el radicado de SIRAS."""
    import re
    texto = ' '.join(str(datos_admision.get(k) or '') for k in ('contrato', 'contrato_nombre', 'entidad')).upper()
    return bool(re.search(r'\bSOAT\b', texto))


def _autorizacion_soat(tipo_documento, datos_admision: dict) -> bool:
    """La AUTORIZACION de una admisión SOAT (radicado SIRAS) se anexa tal cual: no se revisa."""
    return (tipo_documento or '').upper() == 'AUTORIZACION' and _es_soat(datos_admision)


def _procedimiento_libre_particular(tipo_documento, descripcion, datos_admision: dict) -> bool:
    """
    Paciente PARTICULAR: puede tomarse cualquier examen (ej. la orden es una consulta de ortopedia con la
    anotación "CON RX DE RODILLAS" y se factura la RX). En ORDEN/AUTORIZACION la diferencia de
    procedimiento no es hallazgo; otros motivos (paciente, vencida, cantidad...) sí.
    """
    return ((tipo_documento or '').upper() in ('ORDEN', 'AUTORIZACION') and _es_particular(datos_admision)
            and _solo_motivo_procedimiento(descripcion))


def _solo_procedimiento_adicional(descripcion) -> bool:
    """
    True si el único motivo es que el documento trae un procedimiento DE MÁS ("incluye ECOCARDIOGRAMA, no
    esperado en admisión que solo tiene TOMOGRAFÍA"). Una orden o autorización puede traer varios
    procedimientos: lo que importa es que traiga los de la admisión, y el hallazgo no dice que falten.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    de_mas = re.search(r'(?<!no )\bincluye\b.*\b(no esperad|no solicitad|no ordenad|adicional)'
                       r'|\badicional(es)?\b|\bademas de\b|' + _PROCEDIMIENTO_DE_MAS, d)
    falta = re.search(r'no incluye|no aparece|no se especifica|no cubre|no corresponde|no coincide|en lugar de|'
                      r'en vez de|distint|diferente|falta|lateralidad|derech|izquierd', _quitar_procedimiento_de_mas(d))
    return bool(de_mas and not falta and not _hay_otros_motivos(d))


def _modalidad_base(m: str) -> str:
    """Agrupa modalidades equivalentes: PET/PET-CT con TAC; EMG con neuroconducción."""
    m = (m or '').upper().replace('-', '_').replace(' ', '_')
    if m in ('PET', 'PET_CT', 'PET_TC', 'PETCT', 'MEDICINA_NUCLEAR', 'TOMOGRAFIA', 'TC'):
        return 'TAC'
    if m in ('EMG', 'NEUROCONDUCCION', 'EMG_NEUROCONDUCCION'):
        return 'EMG'
    if m in ('RMN', 'RESONANCIA'):
        return 'RM'
    if m in ('RADIOGRAFIA', 'RAYOS_X'):
        return 'RX'
    return m


def _abdomen_y_pelvis(region_doc: str, region_adm: str) -> bool:
    """Abdomen y pelvis se toman y se informan juntos: un estudio de uno corresponde al CUPS del otro."""
    return {(region_doc or '').upper(), (region_adm or '').upper()} == {'ABDOMEN', 'PELVIS'}


_VENCIDA = r'vencid|vigencia|caducad|mayor(?:es)?\s+(?:de|a)\s+\d+\s+mes|mas\s+de\s+\d+\s+mes|antiguedad'
_MOTIVO_NO_VENCIDA = (r'contraste|nombre|paciente no|no corresponde|identificacion|documento de identidad|cantidad|'
                      r'firma|legib|tachon|enmendad|lateralidad|derech|izquierd|bilateral|no incluye|no trae|'
                      r'no aparece|no se encuentra|no coincide|falta|en lugar de|no esperad|adicional|diferente|'
                      r'distint|\babdom|\bpelvi|torax|rodill|cerebr|autorizacion vencida')


def _solo_motivo_orden_vencida(descripcion) -> bool:
    """
    True si el único motivo del hallazgo de la ORDEN es que está vencida (fecha de más de N meses). La vigencia
    de la orden no se valida: lo que debe estar vigente es la autorización (regla del usuario 2026-12-17).
    Cada frase debe hablar del vencimiento y de nada más ("ORDEN VENCIDA MAYOR DE 3 MESES para varios
    procedimientos, incluyendo el de la admisión"); con otro motivo (contraste, cantidad, nombre...) se mantiene.
    """
    import re
    d = _plano(descripcion).strip()
    if not d or ' | ' in d or not re.search(_VENCIDA, d):
        return False
    for frase in re.split(r'[;.]\s+|[;.]$|;', d):
        frase = frase.strip(' .,')
        if not frase:
            continue
        if not re.search(_VENCIDA, frase) and not re.match(
                r'^(?:la\s+)?(?:orden|fecha)[^,]*$|^(?:documento\s+)?correct[oa]$', frase):
            return False
        if re.search(_MOTIVO_NO_VENCIDA, re.sub(_AFIRMACIONES, ' ', frase)):
            return False
    return True


def _solo_motivo_abdomen_pelvis(descripcion) -> bool:
    """
    True si el hallazgo solo dice que el documento es de abdomen y/o pelvis y la admisión de la otra región
    ("la orden es de RM de abdomen y pelvis, la admisión solo de abdomen"): van juntos, no es error.
    """
    import re
    import unicodedata
    d = unicodedata.normalize('NFKD', str(descripcion or '')).encode('ascii', 'ignore').decode().lower()
    otra_region = re.search(r'crane|cerebr|encefal|cuello|torax|column|cervical|dorsal|lumbar|rodill|cadera|'
                            r'hombro|mano|pie\b|tobillo|muslo|pierna|brazo|codo|muñeca|muneca|silla turca|orbita|'
                            r'lateralidad|derech|izquierd', d)
    modalidades = [m for m in (r'resonancia|\brm\b|\brmn\b', r'tomograf|\btac\b|\btc\b|escanograf',
                               r'ecograf|ultrason', r'radiograf|\brx\b') if re.search(m, d)]
    return bool(re.search(r'abdom', d) and re.search(r'pelvi', d) and not otra_region
                and len(modalidades) <= 1 and not _hay_otros_motivos(d))


def _region_base(r: str) -> str:
    """Regiones vecinas que la IA etiqueta indistintamente (cadera = pelvis o miembro inferior)."""
    r = (r or '').upper()
    if r in ('PELVIS', 'MIEMBRO_INFERIOR', 'CADERA'):
        return 'PELVIS_MIEMBRO_INFERIOR'
    if r.startswith('COLUMNA'):
        return 'COLUMNA'
    if r in ('TORAX', 'ABDOMEN', 'CUERPO_ENTERO'):
        return r if r != 'CUERPO_ENTERO' else ''  # cuerpo entero (PET) no se compara por región
    return r


# Imágenes: palabras con que se nombra cada modalidad y zonas anatómicas (sin tildes)
_MODALIDADES_IMAGEN = {
    'RX':  ('RADIOGRAF', 'RAYOS X', ' RX '),
    'TAC': ('TOMOGRAF', 'ESCANOGRAF', ' TAC ', ' TC ', 'PET', 'POSITRONES'),
    'RM':  ('RESONANCIA', ' RM ', ' RMN '),
    'ECO': ('ECOGRAF', 'ULTRASONID', 'DOPPLER', 'ECOCARDIOGRAF'),
}
_ZONAS = ('CRANEO', 'CEREBRO', 'ENCEFALO', 'CARA', 'SENOS PARANASALES', 'ORBITA', 'SILLA TURCA', 'CUELLO',
          'TORAX', 'ABDOMEN', 'PELVIS', 'COLUMNA', 'CERVICAL', 'DORSAL', 'LUMBAR', 'LUMBOSACRA', 'SACRO',
          'CADERA', 'COXO', 'RODILLA', 'TOBILLO', 'PIE', 'HOMBRO', 'CODO', 'MUNECA', 'MANO', 'FEMUR', 'TIBIA',
          'HUMERO', 'ANTEBRAZO', 'PIERNA', 'MAMA', 'TIROIDES', 'RENAL', 'RINON', 'HIGADO', 'PROSTATA',
          'OBSTETRIC', 'ARTICULACION', 'VESICULA', 'TESTICUL', 'CAROTID')
# CUPS genéricos por miembro ("RM de articulaciones de miembro inferior (específico)"): el informe nombra la
# articulación o segmento concreto (cadera, rodilla...), caso 35203
_ZONAS_MIEMBRO = {
    'MIEMBRO INFERIOR': ('CADERA', 'COXO', 'RODILLA', 'TOBILLO', 'PIE', 'PIES', 'FEMUR', 'TIBIA', 'PERONE',
                         'PIERNA', 'MUSLO', 'CALCANE', 'TARSO', 'METATARS', 'ARTICULACION SACROILIACA'),
    'MIEMBRO SUPERIOR': ('HOMBRO', 'CODO', 'MUNECA', 'MANO', 'MANOS', 'HUMERO', 'ANTEBRAZO', 'BRAZO', 'RADIO',
                         'CUBITO', 'CARPO', 'METACARP', 'DEDO', 'CLAVICULA', 'ESCAPULA'),
}


def _imagen_documentada(texto: str, datos_admision: dict) -> bool:
    """
    True si un CUPS de imagen de la admisión está documentado: el texto menciona su tipo de estudio
    (radiografía / tomografía o PET / resonancia / ecografía) y, si el CUPS nombra una zona, al
    menos una de esas zonas. Ej. "PET/CT" para "tomografía por emisión de positrones", o
    "RX de cadera y rodillas" para CUPS de radiografía de cadera y de rodilla.
    """
    import re
    import unicodedata

    def plano(t):
        t = unicodedata.normalize('NFKD', t or '').encode('ascii', 'ignore').decode().upper()
        return ' ' + ' '.join(re.sub(r'[^A-Z]+', ' ', t).split()) + ' '

    doc = plano(texto)
    if len(doc) < 10:
        return False
    for cups in datos_admision.get('cups') or []:
        c = plano(re.sub(r'^\s*\S+\s*-\s*', '', str(cups)))
        for raices in _MODALIDADES_IMAGEN.values():
            if any(r in c for r in raices):
                if not any(r in doc for r in raices):
                    break
                zonas = [z for z in _ZONAS if z in c]
                if not zonas or any(z in doc for z in zonas):
                    return True
                # Miembro inferior/superior: vale cualquier articulación o segmento de ese miembro
                for miembro, partes in _ZONAS_MIEMBRO.items():
                    if miembro in c and any(f' {p}' in doc for p in partes):
                        return True
                break
    return False


def _diferencia_clara(doc, adm) -> bool:
    """
    True solo si el estudio del documento es CLARAMENTE otro que el de la admisión:
    otra modalidad (resonancia vs tomografía, EMG vs EEG...), y en imágenes otra región,
    lateralidad opuesta o contraste opuesto; en consultas, otra especialidad.
    Si falta información (NO_APLICA, OTRO, vacío), no hay diferencia clara.
    """
    if not isinstance(doc, dict) or not isinstance(adm, dict):
        return False

    def val(d, k):
        return str(d.get(k) or '').upper().strip()

    # Lateralidad opuesta (derecha vs izquierda) es diferencia clara en cualquier estudio o procedimiento
    if {val(doc, 'lateralidad'), val(adm, 'lateralidad')} == {'DERECHA', 'IZQUIERDA'}:
        return True

    desconocidos = {'', 'OTRO', 'NO_APLICA', 'NO_ESPECIFICA', 'OTRA', 'PROCEDIMIENTO'}
    mod_d, mod_a = _modalidad_base(val(doc, 'modalidad')), _modalidad_base(val(adm, 'modalidad'))
    if mod_d in desconocidos or mod_a in desconocidos:
        return False
    if mod_d != mod_a:
        return True

    if mod_d == 'CONSULTA':
        esp_d, esp_a = _norm_especialidad(val(doc, 'especialidad')), _norm_especialidad(val(adm, 'especialidad'))
        return bool(esp_d and esp_a and esp_d != esp_a)

    if mod_d in ('TAC', 'RM', 'RX', 'ECOGRAFIA'):
        reg_d, reg_a = _region_base(val(doc, 'region')), _region_base(val(adm, 'region'))
        if (reg_d not in desconocidos and reg_a not in desconocidos and reg_d != reg_a
                and not _abdomen_y_pelvis(val(doc, 'region'), val(adm, 'region'))):
            return True
        lat = {val(doc, 'lateralidad'), val(adm, 'lateralidad')}
        if lat == {'DERECHA', 'IZQUIERDA'}:
            return True
        if {val(doc, 'contraste'), val(adm, 'contraste')} == {'CON', 'SIN'}:
            return True
    return False


def _mismo_estudio(doc, adm) -> bool:
    """True si la IA describió el estudio del documento y el de la admisión como el mismo."""
    if not isinstance(doc, dict) or not isinstance(adm, dict):
        return False

    def val(d, k):
        return str(d.get(k) or '').upper().strip()

    mod_d, mod_a = val(doc, 'modalidad'), val(adm, 'modalidad')
    if not mod_d or not mod_a or 'OTRO' in (mod_d, mod_a) or 'NO_APLICA' in (mod_d, mod_a):
        return False
    combinado = {'EMG', 'NEUROCONDUCCION', 'EMG_NEUROCONDUCCION'}
    if mod_d != mod_a and not (mod_d in combinado and mod_a in combinado):
        return False

    def compatibles(a, b, comodines):
        return a == b or a in comodines or b in comodines

    if mod_d == 'CONSULTA':
        # Primera vez / control / seguimiento da igual: cuenta la especialidad
        esp_d, esp_a = _norm_especialidad(val(doc, 'especialidad')), _norm_especialidad(val(adm, 'especialidad'))
        return not esp_d or not esp_a or esp_d == esp_a

    return ((compatibles(val(doc, 'region'), val(adm, 'region'), {'', 'NO_APLICA'})
             or _abdomen_y_pelvis(val(doc, 'region'), val(adm, 'region')))
            and compatibles(val(doc, 'lateralidad'), val(adm, 'lateralidad'), {'', 'NO_ESPECIFICA'})
            and compatibles(val(doc, 'contraste'), val(adm, 'contraste'), {'', 'NO_ESPECIFICA'}))


def analizar_documento(ruta_absoluta: str, tipo_documento: str, datos_admision: dict) -> dict | None:
    """
    Lee el PDF o la imagen y lo envía a la IA. No toca la base de datos.
    Devuelve None si no se pudo leer. Puede lanzar excepciones de la API.
    """
    firma = _detectar_firma_pdf(ruta_absoluta) if _es_comprobante(tipo_documento) else None
    # Firma ya detectada por el sistema: el comprobante digital va solo como texto (sin imagen)
    texto, imagenes = _leer_documento(ruta_absoluta, tipo_documento, ver_firma=firma is not True)
    # Hoja escaneada de lado: la IA lee mal el nombre (caso 39229)
    imagenes = _enderezar(imagenes)
    if (tipo_documento or '').upper() == 'RESULTADO' and texto:
        texto = _quitar_secciones_ordenes(texto)
    if not texto and not imagenes:
        logger.info("PDF sin contenido legible: %s", ruta_absoluta)
        return None
    resultado = _llamar_openai(texto, imagenes, tipo_documento, datos_admision, firma_detectada=firma)
    # Escaneo con capa de texto (OCR del escáner) incompleta: el texto no trae el nombre ni el documento del
    # paciente, pero la imagen sí (caso 11999, orden de Sanitas). Antes de dar el hallazgo se revisa la imagen.
    descripcion = str(resultado.get("descripcion") or '')
    sin_datos = descripcion.startswith("Paciente no corresponde: el documento no contiene")
    # Escaneo con OCR del escáner MAL hecho (hoja de lado, caso 39229: el texto trae otro nombre): con un
    # hallazgo de nombre se revisa la IMAGEN (enderezada) sin ese texto, que no es confiable
    # También "Número de documento incorrecto" (caso 39651: escaneo con capa de texto; la IA toma el número escrito
    # a mano junto a la firma y la relectura de los números impresos solo corre sobre la imagen)
    ocr_dudoso = (not sin_datos and descripcion.startswith(("Nombre del usuario incorrecto",
                                                             "Paciente no corresponde: documento",
                                                             "Número de documento incorrecto"))
                  and ruta_absoluta.lower().endswith('.pdf') and _pdf_escaneado(ruta_absoluta))
    if (not imagenes and texto and ruta_absoluta.lower().endswith('.pdf') and (sin_datos or ocr_dudoso)):
        tipo = (tipo_documento or '').upper()
        _, imagenes = _leer_pdf(ruta_absoluta, siempre_imagen=True,
                                max_imagenes=MAX_PAGINAS_IMAGEN_POR_TIPO.get(tipo, MAX_PAGINAS_IMAGEN))
        imagenes = _enderezar(imagenes)
        if imagenes:
            logger.info("%s: se repite la revisión con la imagen (%s)",
                        "OCR del escáner dudoso" if ocr_dudoso else "Texto sin datos del paciente", ruta_absoluta)
            primera = resultado
            if ocr_dudoso:
                texto = ''
            resultado = _llamar_openai(texto, imagenes, tipo_documento, datos_admision, firma_detectada=firma)
            resultado["tokens"] = [a + b for a, b in zip(primera["tokens"], resultado["tokens"])]
            resultado["llamadas"] = primera.get("llamadas", 1) + resultado.get("llamadas", 1)
    # Comprobante ESCANEADO: la IA ve la hoja completa reducida y no nota una firma de trazo delgado sobre el rótulo
    # "Firma del paciente" (caso 17915). Si dice que no hay firma, se mira solo la mitad de abajo ampliada.
    if (_es_comprobante(tipo_documento) and firma is not True and imagenes and resultado.get("tipo") != "OK"
            and resultado.get("paciente_coincide") != "NO"
            and _solo_motivos_corregidos(resultado, {"firma_paciente": "SI"})):
        firmado, tokens = _releer_firma(imagenes)
        resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
        if firmado:
            logger.info("Comprobante escaneado: la relectura de la firma la encuentra; se descarta '%s'",
                        resultado.get("descripcion"))
            resultado.update(tipo="OK", descripcion="Documento correcto", firma_paciente="SI", ajuste_firma=True)
    resultado["modo"] = ("mixto" if texto else "imagen") if imagenes else "texto"
    if (tipo_documento or '').upper() == 'AUTORIZACION':
        # La autorización de un servicio facturado en otra admisión (ej. la sedación de la resonancia) NO es
        # hallazgo: estudio y sedación siempre van en admisiones separadas (regla 2026-11-19; se quitó el hallazgo
        # 'La autorización trae servicios que no están en la admisión'). En esas admisiones el copago no se valida
        # (recaudo.con_sedacion)
        antes = {k: resultado.get(k) for k in ("tipo", "descripcion")}
        _agregar_hallazgo_recaudo(resultado, datos_admision, texto)
        # Pantallazo escaneado (Sanitas) con "no requiere pago": la IA suele tomar los ceros de "Porcentaje Copago" y
        # "Valor pesos pago compartido" y no ver "Recaudo de pago: 20100.0" (caso 38736). Se transcriben literal
        # los campos de pago y el sistema decide; si sí hay cobro, se vuelve a validar con esos datos.
        if imagenes and 'no requiere pago' in str(resultado.get("hallazgo_recaudo") or ''):
            campos, tokens = _releer_condiciones_pago(imagenes)
            resultado["tokens"] = [a + b for a, b in zip(resultado.get("tokens") or [0, 0], tokens)]
            releido = _condiciones_pago_transcritas(campos)
            logger.info("AUTORIZACION: condiciones de pago transcritas %s -> %s", campos, releido)
            if releido and releido["requiere_pago"] == "SI":
                leido = resultado.get("recaudo") if isinstance(resultado.get("recaudo"), dict) else {}
                resultado.update(antes, recaudo={**leido, **releido}, ajuste_recaudo_releido=True)
                resultado.pop("hallazgo_recaudo", None)
                _agregar_hallazgo_recaudo(resultado, datos_admision, texto)
    return resultado


PROMPT_CONDICIONES_PAGO = (
    "En esta autorización o validador de derechos, transcribe LITERALMENTE el valor escrito junto a cada uno de "
    "estos rótulos (puede estar a la derecha o en el renglón de abajo; si hay salto de página, el valor puede "
    "quedar en otra página que su rótulo): \"Condiciones de pago y recaudo de pago del Volante\" (o \"Condiciones "
    "de pago\"), \"Recaudo de pago\", \"Porcentaje Copago\" y \"Valor pesos pago compartido\". Si dice \"no requiere "
    "pago\" o \"exento\", ponlo en condiciones. No calcules ni interpretes; '' si el rótulo no aparece. "
    "Responde en JSON: {\"condiciones\": \"\", \"recaudo\": \"\", \"porcentaje\": \"\", \"pago_compartido\": \"\"}"
)


def _mitades(imagen_b64: str, solape: float = 0.08) -> list[str]:
    """La página en dos mitades (arriba y abajo) que se solapan, para que la IA lea el texto más grande."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(base64.b64decode(imagen_b64))) as img:
            alto = img.height
            cortes = [(0, int(alto * (0.5 + solape))), (int(alto * (0.5 - solape)), alto)]
            salida = []
            for y0, y1 in cortes:
                buffer = io.BytesIO()
                img.crop((0, y0, img.width, y1)).save(buffer, format='PNG')
                salida.append(base64.b64encode(buffer.getvalue()).decode())
        return salida
    except Exception as exc:
        logger.warning("No se pudo partir la imagen: %s", exc)
        return []


PROMPT_GIRO = (
    "Te muestro la misma hoja escaneada en 3 posiciones (imagen 1, 2 y 3). ¿En cuál se lee el texto DERECHO "
    "(renglones horizontales, de izquierda a derecha, no al revés)? Responde en JSON: {\"derecha\": 1 | 2 | 3}"
)


def _pdf_escaneado(ruta_absoluta: str) -> bool:
    """True si alguna de las primeras páginas del PDF es una imagen de casi toda la hoja (escaneo con capa de OCR)."""
    try:
        import pdfplumber
        with pdfplumber.open(ruta_absoluta) as pdf:
            for pagina in pdf.pages[:3]:
                area = float(pagina.width * pagina.height) or 1.0
                if any((i['x1'] - i['x0']) * (i['bottom'] - i['top']) >= area * 0.6 for i in pagina.images):
                    return True
    except Exception as exc:
        logger.warning("No se pudo revisar si %s es escaneado: %s", ruta_absoluta, exc)
    return False


def _girada_de_lado(imagen_b64: str) -> bool:
    """
    True si la hoja parece girada 90°: los renglones de texto van en vertical. En una hoja derecha el perfil de las
    FILAS (proporción de tinta por fila) cambia mucho más que el de las columnas, por los renglones y los espacios
    entre ellos; girada es al revés (caso 39229: filas 0.22, columnas 0.44; comprobante derecho: 0.27 / 0.17).
    """
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(base64.b64decode(imagen_b64))) as img:
            g = ImageOps.grayscale(img)
            g.thumbnail((800, 800))
            tinta = g.point(lambda v: 255 if v < 140 else 0)
            filas = list(tinta.resize((1, tinta.height), Image.BOX).getdata())
            columnas = list(tinta.resize((tinta.width, 1), Image.BOX).getdata())

        def variacion(perfil):
            return sum(abs(perfil[i + 1] - perfil[i]) for i in range(len(perfil) - 1)) / max(1, sum(perfil))
        f, c = variacion(filas), variacion(columnas)
        return f > 0 and c > f * 1.4
    except Exception as exc:
        logger.warning("No se pudo revisar la orientación de la hoja: %s", exc)
        return False


def _girar(imagen_b64: str, grados: int) -> str:
    """La imagen girada (grados en sentido contrario a las manecillas del reloj)."""
    from PIL import Image
    with Image.open(io.BytesIO(base64.b64decode(imagen_b64))) as img:
        buffer = io.BytesIO()
        img.rotate(grados, expand=True).save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode()


def _enderezar(imagenes: list[str]) -> list[str]:
    """
    Endereza las hojas escaneadas de lado. Las que parecen giradas se muestran a gpt-4o (baja resolución, ~85
    tokens por imagen) derecha y giradas a cada lado, y se toma la posición en que se lee derecho.
    """
    if not imagenes or not any(_girada_de_lado(img) for img in imagenes):
        return imagenes
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    modelo = getattr(settings, 'OPENAI_MODEL_FIRMA', '') or os.environ.get('OPENAI_MODEL_FIRMA', '') or MODELO_FIRMA
    salida = []
    for img in imagenes:
        if not _girada_de_lado(img):
            salida.append(img)
            continue
        try:
            opciones = [img, _girar(img, 90), _girar(img, 270)]
            contenido = [{"type": "text", "text": "Imágenes 1, 2 y 3 en orden."}]
            contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{o}", "detail": "low"}}
                          for o in opciones]
            respuesta = OpenAI(api_key=api_key).chat.completions.create(
                model=modelo,
                messages=[{"role": "system", "content": PROMPT_GIRO}, {"role": "user", "content": contenido}],
                response_format={"type": "json_object"},
                max_tokens=15,
                temperature=0,
                timeout=60,
            )
            n = int(json.loads(respuesta.choices[0].message.content).get("derecha") or 1)
            logger.info("Hoja escaneada de lado: se usa la posición %s (1 = sin girar)", n)
            salida.append(opciones[n - 1] if 1 <= n <= 3 else img)
        except Exception as exc:
            logger.warning("No se pudo enderezar la hoja: %s", exc)
            salida.append(img)
    return salida


PROMPT_AUTORIZACION_HOJA = (
    "Esta imagen es UNA hoja de una autorización de servicios de salud. Transcribe el NÚMERO de la autorización "
    "(\"Número de Orden\", \"Número de autorización\" o similar, en el ENCABEZADO; solo dígitos; NO el teléfono, el "
    "NIT, el código de habilitación ni la identificación) y, para CADA "
    "procedimiento autorizado, su código CUPS (6 caracteres) y la cantidad (columna Cantidad; si al pie hay una "
    "anotación \"CANTIDAD N\", usa N). Si la hoja no es una autorización, procedimientos = []. Responde en JSON: "
    "{\"numero\": \"<dígitos>\", \"procedimientos\": [{\"cups\": \"<código>\", \"cantidad\": <número>}]}"
)


def _releer_autorizaciones_por_hoja(imagenes: list[str]) -> tuple[list, list]:
    """
    Lee cada hoja por separado (gpt-4o: ~1.000 tokens por hoja en alta resolución). Devuelve
    ([(hoja, numero, cups, cantidad)], [tokens]).
    """
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    modelo = getattr(settings, 'OPENAI_MODEL_FIRMA', '') or os.environ.get('OPENAI_MODEL_FIRMA', '') or MODELO_FIRMA
    filas, total = [], [0, 0]
    for hoja, img in enumerate(imagenes, start=1):
        try:
            respuesta = OpenAI(api_key=api_key).chat.completions.create(
                model=modelo,
                messages=[{"role": "system", "content": PROMPT_AUTORIZACION_HOJA},
                          {"role": "user", "content": [
                              {"type": "text", "text": "Hoja de la autorización: ver imagen adjunta."},
                              {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_parte_superior(img, 0.6) or img}",
                                                                  "detail": "high"}}]}],
                response_format={"type": "json_object"},
                max_tokens=200,
                temperature=0,
                timeout=60,
            )
            uso = getattr(respuesta, 'usage', None)
            total = [total[0] + int(getattr(uso, 'prompt_tokens', 0) or 0),
                     total[1] + int(getattr(uso, 'completion_tokens', 0) or 0)]
            datos = json.loads(respuesta.choices[0].message.content or '{}')
        except Exception as exc:
            logger.warning("No se pudo leer la hoja %s de la autorización: %s", hoja, exc)
            continue
        numero = re.sub(r'\D', '', str(datos.get("numero") or ''))
        for p in datos.get("procedimientos") or []:
            m = re.search(r'\d{5}[0-9A-Z]', str((p or {}).get("cups") or '').upper())
            n = re.search(r'\d{1,3}', str((p or {}).get("cantidad") or ''))
            if m and n:
                filas.append((hoja, numero, m.group(0), int(n.group(0))))
    return filas, total


def _cups_de_zeus(cups: str, zeus) -> str:
    """El CUPS leído con UN dígito distinto de un CUPS de la admisión (y que no es otro de ella) se toma como ese
    (caso 39860: '952203' leído por '952303')."""
    if cups in zeus:
        return cups
    parecidos = [z for z in zeus if len(z) == len(cups) and sum(a != b for a, b in zip(z, cups)) == 1]
    return parecidos[0] if len(parecidos) == 1 else cups


_ENCABEZADO_AUTORIZACION = re.compile(
    r'(?i)(?:orden\s+de\s+direccionamiento|n[uú]mero\s+de\s+(?:orden|autorizaci[oó]n))\s*:?\s*([\d][\d-]{5,})')


def _autorizaciones_en_texto(texto: str, zeus: dict) -> list:
    """
    [(segmento, número, cups, cantidad)] de las filas "CUPS CANT NOMBRE" del texto de un PDF digital
    ('8915090000 6 NEUROCONDUCCION'), separadas por el encabezado de cada autorización (número de orden de
    direccionamiento / autorización). Solo los CUPS de la admisión (zeus: {cups base: cantidad}).
    """
    texto = texto or ''
    cortes = list(_ENCABEZADO_AUTORIZACION.finditer(texto))
    segmentos = ([(m.group(1), texto[m.start():(cortes[i + 1].start() if i + 1 < len(cortes) else len(texto))])
                  for i, m in enumerate(cortes)] if cortes else [('', texto)])
    filas = []
    for n, (numero, segmento) in enumerate(segmentos, 1):
        for m in re.finditer(r'(?<![\d-])(\d{6})\d{0,4}(?:-\d{1,2})?\s+(\d{1,3})(?!\d)[ \t]+[A-ZÁÉÍÓÚÑ(]', segmento):
            if m.group(1) in zeus:
                filas.append((n, numero, m.group(1), int(m.group(2))))
    return filas


def _sumar_autorizaciones(filas: list) -> dict:
    """
    {cups: cantidad} sumando las autorizaciones DISTINTAS: la misma autorización (mismo número) en dos hojas no se
    suma dos veces; sin número legible, cada hoja cuenta como una autorización.
    """
    vistas, suma = set(), {}
    for hoja, numero, cups, cantidad in filas:
        clave = (numero or f'hoja{hoja}', cups)
        if clave in vistas:
            continue
        vistas.add(clave)
        suma[cups] = suma.get(cups, 0) + cantidad
    return suma


PROMPT_FIRMA = (
    "Estas imágenes son recortes de la parte de ABAJO de las hojas de un comprobante de atención escaneado (cada "
    "mitad inferior partida en izquierda y derecha, con el contraste realzado). Busca el rótulo \"Firma del "
    "paciente\" (o \"Firma\") y mira justo ENCIMA de él, sobre la línea y a su lado. ¿Hay una firma o rúbrica hecha "
    "A MANO (trazo de lapicero, aunque sea delgado, corto, un garabato o una rayita con curva)? El texto impreso "
    "solo NO es una firma. Primero describe en pocas palabras lo que ves encima del rótulo y después responde. "
    "Responde en JSON: {\"encima_del_rotulo\": \"...\", \"firma\": \"SI\" | \"NO\"}"
)

# Modelo para la relectura de la firma: gpt-4o ve mucho mejor los trazos delgados que gpt-4o-mini y en imágenes
# cobra menos tokens (el mini multiplica los tokens de cada imagen); caso 17915
MODELO_FIRMA = 'gpt-4o'


def _recortes_firma(imagen_b64: str) -> list[str]:
    """Mitad inferior de la hoja partida en izquierda y derecha (se solapan), en gris y con el contraste realzado."""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(base64.b64decode(imagen_b64))) as img:
            gris = ImageOps.autocontrast(img.convert('L'), cutoff=1)
            ancho, alto = gris.size
            abajo = gris.crop((0, int(alto * 0.45), ancho, alto))
            salida = []
            for x0, x1 in ((0, int(ancho * 0.6)), (int(ancho * 0.4), ancho)):
                buffer = io.BytesIO()
                abajo.crop((x0, 0, x1, abajo.height)).save(buffer, format='PNG')
                salida.append(base64.b64encode(buffer.getvalue()).decode())
        return salida
    except Exception as exc:
        logger.warning("No se pudo recortar la zona de la firma: %s", exc)
        return []


def _releer_firma(imagenes: list[str]) -> tuple[bool, list]:
    """Consulta corta: si la parte de abajo de las hojas trae la firma manuscrita del paciente. (bool, [tokens])."""
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    por_defecto = getattr(settings, 'OPENAI_MODEL', '') or os.environ.get('OPENAI_MODEL', '') or MODELO_POR_DEFECTO
    modelo_firma = getattr(settings, 'OPENAI_MODEL_FIRMA', '') or os.environ.get('OPENAI_MODEL_FIRMA', '') or MODELO_FIRMA
    recortes = [r for img in imagenes[-2:] for r in _recortes_firma(img)]
    if not recortes:
        return False, [0, 0]
    contenido = [{"type": "text", "text": "Recortes de la parte de abajo de las hojas: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in recortes]
    for modelo in dict.fromkeys((modelo_firma, por_defecto)):
        try:
            respuesta = OpenAI(api_key=api_key).chat.completions.create(
                model=modelo,
                messages=[{"role": "system", "content": PROMPT_FIRMA}, {"role": "user", "content": contenido}],
                response_format={"type": "json_object"},
                max_tokens=120,
                temperature=0,
                timeout=60,
            )
            uso = getattr(respuesta, 'usage', None)
            tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
            datos = json.loads(respuesta.choices[0].message.content)
            logger.info("Relectura de la firma (%s): %s", modelo, datos)
            return str(datos.get("firma") or '').strip().upper() == 'SI', tokens
        except Exception as exc:
            logger.warning("No se pudo releer la firma del comprobante con %s: %s", modelo, exc)
    return False, [0, 0]


def _releer_condiciones_pago(imagenes: list[str]) -> tuple[dict, list]:
    """Consulta corta: transcripción literal de los campos de pago de la autorización (caso 38736). ({}, [tokens])."""
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    modelo = getattr(settings, 'OPENAI_MODEL', '') or os.environ.get('OPENAI_MODEL', '') or MODELO_POR_DEFECTO
    # Cada página en dos mitades: a página completa la IA reduce la imagen y lee mal los números pequeños del
    # bloque de pago ("Recaudo de pago: 20100.0" leído como "20.00" o "0.0", caso 38736)
    partes = [m for img in imagenes for m in _mitades(img)] or imagenes
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas (cada página partida en dos "
                                          "mitades, arriba y abajo, que se solapan)."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in partes]
    try:
        respuesta = OpenAI(api_key=api_key).chat.completions.create(
            model=modelo,
            messages=[{"role": "system", "content": PROMPT_CONDICIONES_PAGO}, {"role": "user", "content": contenido}],
            response_format={"type": "json_object"},
            max_tokens=120,
            temperature=0,
        )
        uso = getattr(respuesta, 'usage', None)
        tokens = [int(getattr(uso, 'prompt_tokens', 0) or 0), int(getattr(uso, 'completion_tokens', 0) or 0)]
        datos = json.loads(respuesta.choices[0].message.content or '{}')
        return (datos if isinstance(datos, dict) else {}), tokens
    except Exception as exc:
        logger.warning("No se pudieron transcribir las condiciones de pago: %s", exc)
        return {}, [0, 0]


def _condiciones_pago_transcritas(campos: dict) -> dict | None:
    """
    Condiciones de pago a partir de los campos transcritos, con las reglas del validador de Sanitas
    (_recaudo_validador_sanitas): "Recaudo de pago" >= 1 es el valor en pesos; entre 0 y 1 es el copago en fracción
    (0.173 = 17.3 %). None si no se transcribió el tipo de cobro ni un valor.
    """
    def numero(v):
        m = re.search(r'\d+(?:[.,]\d+)?', str(v or ''))
        try:
            return float(m.group(0).replace(',', '.')) if m else None
        except ValueError:
            return None
    condiciones = _plano_texto((campos or {}).get("condiciones"))
    rec, pct = numero((campos or {}).get("recaudo")), numero((campos or {}).get("porcentaje"))
    if re.search(r'NO REQUIERE|EXENT', condiciones):
        return {'requiere_pago': 'NO', 'tipo_cobro': '', 'valor': '0', 'porcentaje': '0'}
    tipo = 'COPAGO' if 'COPAGO' in condiciones else 'CUOTA_MODERADORA' if 'MODERADORA' in condiciones else ''
    if not tipo or (rec is None and pct is None):
        return None
    pct = pct or 0
    rec = rec or 0
    if not pct and 0 < rec < 1:
        pct = rec * 100
    valor = rec if rec >= 1 else 0
    return {'requiere_pago': 'SI' if (pct or valor) else 'NO', 'tipo_cobro': tipo,
            'valor': str(int(valor)) if valor else '0', 'porcentaje': f"{pct:g}" if pct else '0'}


def _cups_de_admision(datos_admision: dict) -> set:
    admision = set()
    for c in datos_admision.get('cups') or []:
        admision |= _codigos_cups(str(c).split(' - ')[0])
    return admision


def _bloques_validador_sanitas(texto: str) -> list:
    """
    Autorizaciones SELECCIONADAS en los pantallazos del validador de derechos de Sanitas (PDF digital): una por
    pantallazo, con su número, el CUPS de su servicio (de la tabla de autorizaciones), el nombre del servicio y
    las condiciones de pago. [] si el texto no es de un validador de Sanitas.
    """
    t = texto or ''
    if 'recaudo de pago' not in t.lower() or 'autorizaci' not in t.lower():
        return []
    bloques = []
    for bloque in re.split(r'(?i)N[uú]mero de Autorizaci[oó]n', t)[1:]:
        numero = re.search(r'\b(\d{6,12})\b', bloque)
        cobro = re.search(r'(?i)Condiciones de pago y rec\w* de\s+(Copago|Cuota Moderadora)', bloque)
        recaudo = re.search(r'(?i)Recaudo de pago:\s*([\d.,]+)', bloque)
        porcentaje = re.search(r'(?i)Porcentaje Copago:\s*([\d.,]+)', bloque)
        # Salto de página (caso 35808): los VALORES quedan al final de la página 1, justo después del número
        # ("Seleccionada: 354748022 Cuota Moderadora 20100.0") y los RÓTULOS al inicio de la página 2
        # ("Condiciones de pago... Recaudo de pago: Porcentaje Copago: 0.0"): el valor suelto es el recaudo
        # (texto real: "Número de Autorización 354748022\nSeleccionada: Cuota Moderadora\n20100.0")
        suelto = re.search(r'(?is)^.{0,60}?\b\d{6,12}\b\s*(?:Seleccionada:?\s*)?(Copago|Cuota Moderadora)\s*'
                           r'(\d+(?:[.,]\d+)?)\b', bloque)
        if suelto and not cobro:
            cobro = suelto
            if not recaudo:
                recaudo = re.match(r'(.*)', suelto.group(2))
        if not (numero and cobro and (recaudo or porcentaje)):
            continue
        # Servicio de esa autorización: el primer CUPS después de su número en la tabla de autorizaciones
        servicio, nombre = set(), ''
        for m in re.finditer(re.escape(numero.group(1)), t):
            antes = t[max(0, m.start() - 40):m.start()].lower()
            if 'autorizaci' in antes:
                continue
            siguiente = re.search(r'\b\d{8,12}\b', t[m.end():])
            fila = t[m.end():m.end() + (siguiente.start() if siguiente else 400)]
            servicio = _codigos_cups(fila)
            del_servicio = re.search(r'\b\d{5}[0-9A-Z]\b\s+(.+?)(?:\s*-\s*[\d.]+\s*UVR|$)', fila.replace('\n', ' '))
            # Sin la cantidad que el PDF intercala entre las líneas del nombre ("SOPORTE DE 1 SEDACION")
            nombre = (' '.join(p for p in del_servicio.group(1).split() if not p.isdigit())[:60]
                      if del_servicio else '')
            break

        def numero_de(m):
            try:
                return float(m.group(1).replace(',', '.')) if m else None
            except ValueError:
                return None
        bloques.append(dict(numero=numero.group(1), servicio=servicio, nombre=nombre,
                            tipo='COPAGO' if cobro.group(1).lower() == 'copago' else 'CUOTA_MODERADORA',
                            recaudo=numero_de(recaudo), porcentaje=numero_de(porcentaje)))
    return bloques


def _recaudo_validador_sanitas(texto: str, datos_admision: dict) -> dict | None:
    """
    Condiciones de pago del validador de derechos de Sanitas en PDF digital, leídas del texto (no de la IA).
    El PDF puede traer un pantallazo por autorización (caso 36888: 362023461 resonancia con Copago 11.5 % y
    367288940 sedación con Cuota Moderadora 0; la IA tomó la segunda). Se usa la autorización cuyo servicio es
    un CUPS de la admisión. None si no es un validador de Sanitas o no se puede decidir.
    """
    admision = _cups_de_admision(datos_admision)
    bloques = _bloques_validador_sanitas(texto)
    if not bloques:
        return None
    if len(bloques) > 1:
        bloques = [b for b in bloques if b['servicio'] & admision]
        if not bloques or len({(b['tipo'], b['recaudo'], b['porcentaje']) for b in bloques}) > 1:
            return None
    b = bloques[0]
    pct = b['porcentaje'] or 0
    rec = b['recaudo'] or 0
    if not pct and 0 < rec < 1:
        pct = rec * 100
    valor = rec if rec >= 1 else 0
    return {'requiere_pago': 'SI' if (pct or valor) else 'NO', 'tipo_cobro': b['tipo'],
            'valor': str(int(valor)) if valor else '0', 'porcentaje': f"{pct:g}" if pct else '0'}


def _agregar_hallazgo_recaudo(resultado: dict, datos_admision: dict, texto: str = '') -> None:
    """Compara las condiciones de pago de la autorización con lo recaudado en SIESA (sin otra llamada a la IA)."""
    from gedocumental.services.recaudo import menciona_sedacion, verificar_recaudo
    if menciona_sedacion(texto) or menciona_sedacion(' '.join(str(c) for c in (datos_admision.get('cups') or []))):
        return   # todo lo que tenga que ver con sedación no es hallazgo de recaudo (regla 2026-12-30, caso 41916)
    del_texto = _recaudo_validador_sanitas(texto, datos_admision)
    if del_texto:
        leido = resultado.get("recaudo") if isinstance(resultado.get("recaudo"), dict) else {}
        if any(leido.get(k) != v for k, v in del_texto.items()):
            logger.info("Recaudo del validador Sanitas leído del texto %s (la IA leyó %s)", del_texto, leido)
        resultado["recaudo"] = {**leido, **del_texto}
    try:
        hallazgo = verificar_recaudo(resultado.get("recaudo"), datos_admision.get("consecutivo"))
    except Exception as exc:
        logger.warning("No se pudo verificar el recaudo de %s: %s", datos_admision.get("consecutivo"), exc)
        return
    if not hallazgo:
        return
    tipo, descripcion = hallazgo
    resultado["hallazgo_recaudo"] = descripcion
    if resultado["tipo"] == "OK":
        resultado.update(tipo=tipo, descripcion=descripcion)
    else:
        resultado["descripcion"] = f"{resultado.get('descripcion', '')} | {descripcion}"


def cantidades_orden(admision_id) -> str:
    """Cantidades que leyó la IA en la ORDEN vigente de la admisión ('883101:1'), o '' si no se conocen."""
    from gedocumental.models import RevisionIA
    try:
        r = (RevisionIA.objects.filter(AdmisionId=admision_id, TipoDocumento__iexact='ORDEN', IdArchivo__isnull=False)
             .exclude(Cantidades='').order_by('-IdRevision').first())
        return r.Cantidades if r else ''
    except Exception as exc:
        logger.warning("No se pudieron leer las cantidades de la orden de %s: %s", admision_id, exc)
        return ''


def revisar_archivo(archivo_obj, datos_admision: dict) -> dict | None:
    """
    Punto de entrada principal.

    Parámetros:
      archivo_obj   : instancia de ArchivoFacturacion ya guardada en DB
      datos_admision: dict de obtener_contexto_admision()

    Retorna:
      {"tipo": "AUTORIZACION", "descripcion": "...", "modo": "texto|imagen|mixto"} si hay observación
      {"tipo": "OK", "descripcion": "Documento correcto", ...}                si está bien
      None si la revisión no pudo ejecutarse (sin API key, PDF ilegible, error de red)

    Efectos secundarios:
      - Registra el resultado en RevisionIA (tabla revision_ia), incluso si es OK
      - Cierra las revisiones pendientes anteriores del mismo archivo
        (CORREGIDO si la nueva sale OK, REEMPLAZADO si no)
    No modifica EstadoRevision ni TipoHallazgo del archivo: la IA solo avisa,
    no bloquea el flujo de Cuentas Médicas.
    """

    # Facturas (de SIESA o de proveedor) no se revisan
    if (archivo_obj.Tipo or '').upper() in TIPOS_SIN_LLAMADA_IA:
        return None

    # PARTICULAR: el paciente se toma el examen con o sin orden (incluso una orden manuscrita); sus documentos
    # no se validan. Se registra OK sin llamar a la IA (sin costo) para que no quede como pendiente de revisión.
    if _es_particular(datos_admision):
        resultado = {"tipo": "OK", "descripcion": "Documento correcto (admisión particular: no se valida)",
                     "modo": "sistema"}
        _registrar_revision(archivo_obj, resultado)
        return resultado

    # Admisión ANULADA en SIESA: no se exige nada ni pasa a Cuentas Médicas; no se valida (caso 38996)
    if datos_admision.get('anulada'):
        resultado = {"tipo": "OK", "descripcion": "Documento correcto (admisión anulada en SIESA: no se valida)",
                     "modo": "sistema"}
        _registrar_revision(archivo_obj, resultado)
        return resultado

    # ORDEN o AUTORIZACION que el contrato no exige para esta admisión: no se valida (caso 16218)
    from gedocumental.services.documentos_requeridos import documento_no_exigido
    if documento_no_exigido(archivo_obj.Admision_id, archivo_obj.Tipo):
        resultado = {"tipo": "OK", "descripcion": "Documento correcto (no lo exige el contrato para esta admisión: "
                                                  "no se valida)", "modo": "sistema"}
        _registrar_revision(archivo_obj, resultado)
        return resultado

    # Solo anestesiología (consulta de anestesiología, soporte anestésico, sedación): no se valida (caso 15798)
    if _es_anestesia(datos_admision):
        resultado = {"tipo": "OK", "descripcion": "Documento correcto (admisión de anestesiología: no se valida)",
                     "modo": "sistema"}
        _registrar_revision(archivo_obj, resultado)
        return resultado

    # SOAT: la autorización es el radicado de SIRAS (no trae paciente ni servicios); se anexa tal cual
    if _autorizacion_soat(archivo_obj.Tipo, datos_admision):
        resultado = {"tipo": "OK", "descripcion": "Documento correcto (autorización SOAT: no se valida)",
                     "modo": "sistema"}
        _registrar_revision(archivo_obj, resultado)
        return resultado

    # Interruptor de emergencia — si REVISAR_CON_IA = False en settings, no hace nada
    if not _ia_disponible():
        return None
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')

    # Obtener la ruta absoluta del archivo en disco
    try:
        ruta_absoluta = archivo_obj.RutaArchivo.path
    except Exception:
        logger.warning("No se pudo obtener la ruta del archivo %s", archivo_obj.IdArchivo)
        return None

    if not os.path.exists(ruta_absoluta):
        logger.warning("Archivo no encontrado en disco: %s", ruta_absoluta)
        return None

    # Solo revisamos PDFs e imágenes
    if not ruta_absoluta.lower().endswith(EXTENSIONES_REVISABLES):
        return None

    # La autorización se compara también con lo que pide la orden (cantidad de más en la autorización)
    if (archivo_obj.Tipo or '').upper() == 'AUTORIZACION' and 'cantidades_orden' not in datos_admision:
        datos_admision = dict(datos_admision, cantidades_orden=cantidades_orden(archivo_obj.Admision_id))
    try:
        resultado = analizar_documento(ruta_absoluta, archivo_obj.Tipo, datos_admision)
    except Exception as exc:
        logger.error("Error al llamar a OpenAI para archivo %s: %s", archivo_obj.IdArchivo, exc)
        from gedocumental.services.alertas import alertar_error_openai
        alertar_error_openai(exc)
        return None
    if resultado is None:
        return None

    # La AUTORIZACIÓN pesa más que la orden: si la autorización ya revisada trae el CUPS de la admisión, la orden con
    # otro CUPS no es hallazgo (caso 38688: orden 890274 primera vez, autorización y admisión 890374 control)
    if ((archivo_obj.Tipo or '').upper() == 'ORDEN' and resultado.get("tipo") != "OK"
            and _solo_motivo_procedimiento(resultado.get("descripcion"))
            and autorizacion_cubre_cups(archivo_obj.Admision_id)):
        logger.info("Orden %s: la autorización trae el CUPS de la admisión; se descarta '%s'",
                    archivo_obj.Admision_id, resultado.get("descripcion"))
        resultado.update(tipo="OK", descripcion="Documento correcto (la autorización trae el CUPS de la admisión)",
                         ajuste_autorizacion=True)

    _registrar_revision(archivo_obj, resultado)
    return resultado


def autorizacion_cubre_cups(admision_id) -> bool:
    """
    True si la AUTORIZACIÓN actual de la admisión quedó OK en la revisión IA (trae los CUPS de la admisión).
    No cuenta la que quedó OK sin validarse (contrato que no la exige, admisión anulada, anestesiología).
    """
    from gedocumental.models import RevisionIA
    if not admision_id:
        return False
    ultima = (RevisionIA.objects.filter(AdmisionId=admision_id, TipoDocumento__iexact='AUTORIZACION',
                                        IdArchivo__isnull=False)
              .order_by('-IdRevision').values('TipoHallazgo', 'Descripcion').first())
    return bool(ultima) and ultima['TipoHallazgo'] == 'OK' and 'no se valida' not in (ultima['Descripcion'] or '').lower()


def _registrar_revision(archivo_obj, resultado: dict) -> None:
    from django.db import transaction
    from django.utils import timezone
    from gedocumental.models import ArchivoFacturacion

    # Dos o más revisiones del mismo archivo al tiempo (clic repetido en Guardar/Reemplazar/Revisar, o la subida
    # más el cron) creaban un hallazgo pendiente cada una (caso 38018: tres iguales a la misma hora). Se bloquea
    # el archivo para que se registren una tras otra: la última cierra las anteriores
    try:
        with transaction.atomic():
            ArchivoFacturacion.objects.select_for_update().filter(IdArchivo=archivo_obj.IdArchivo).first()
            _registrar_revision_bloqueada(archivo_obj, resultado, timezone.now())
    except Exception as exc:
        logger.error("Error guardando revisión IA del archivo %s: %s", archivo_obj.IdArchivo, exc)


def _registrar_revision_bloqueada(archivo_obj, resultado: dict, ahora) -> None:
    from gedocumental.models import RevisionIA

    tipo_doc = (archivo_obj.Tipo or '').upper()
    datos = dict(
        Modo=resultado.get("modo", ""),
        DatosRecaudo=(json.dumps(resultado.get("recaudo"), ensure_ascii=False)
                      if resultado.get("hallazgo_recaudo") else ''),
        Cantidades=(str(resultado.get("cantidades_documento") or '')[:500]
                    if tipo_doc in ('ORDEN', 'AUTORIZACION') else ''),
    )
    pendientes = RevisionIA.objects.filter(IdArchivo=archivo_obj, Resuelta=False)
    if resultado["tipo"] != "OK":
        # El mismo hallazgo ya está pendiente en el archivo: se conserva (y su fecha), no se duplica
        igual = pendientes.filter(TipoHallazgo=resultado["tipo"],
                                  Descripcion=resultado.get("descripcion", "")).order_by('-IdRevision').first()
        if igual:
            pendientes.exclude(pk=igual.pk).update(Resuelta=True, Resolucion='REEMPLAZADO', FechaResolucion=ahora)
            RevisionIA.objects.filter(pk=igual.pk).update(**datos)
            return
    pendientes.update(
        Resuelta=True,
        Resolucion='CORREGIDO' if resultado["tipo"] == "OK" else 'REEMPLAZADO',
        FechaResolucion=ahora,
    )
    # "Reemplazar" en GE Documental borra el archivo y sube uno nuevo del mismo tipo:
    # el hallazgo cerrado como ARCHIVO_ELIMINADO pasa a CORREGIDO (o REEMPLAZADO si el nuevo también falla)
    RevisionIA.objects.filter(
        AdmisionId=archivo_obj.Admision_id, TipoDocumento=archivo_obj.Tipo or '',
        Resolucion='ARCHIVO_ELIMINADO',
    ).exclude(TipoHallazgo='OK').update(
        Resolucion='CORREGIDO' if resultado["tipo"] == "OK" else 'REEMPLAZADO',
    )
    # Si llegó el RESULTADO, se cierra el hallazgo de "ausencia del reporte" de la admisión
    if tipo_doc == 'RESULTADO':
        RevisionIA.objects.filter(
            AdmisionId=archivo_obj.Admision_id, TipoDocumento='RESULTADO',
            IdArchivo__isnull=True, Resuelta=False,
        ).update(Resuelta=True, Resolucion='CORREGIDO', FechaResolucion=ahora)
    RevisionIA.objects.create(
        IdArchivo=archivo_obj,
        AdmisionId=archivo_obj.Admision_id,
        TipoDocumento=archivo_obj.Tipo or '',
        # Archivos cargados por el sistema (sin usuario) quedan a cargo de la coordinación médica
        UsuarioId=archivo_obj.Usuario_id or getattr(settings, 'USUARIO_COORDINACION_MEDICA_ID', None),
        TipoHallazgo=resultado["tipo"],
        Descripcion=resultado.get("descripcion", ""),
        # Un OK no deja nada pendiente
        Resuelta=resultado["tipo"] == "OK",
        **datos,
    )


def _ia_disponible() -> bool:
    """True si la IA está encendida y con clave; si no, avisa por Telegram (una vez cada pocas horas)."""
    from gedocumental.services.alertas import IA_APAGADA, IA_SIN_CLAVE, alertar
    if not getattr(settings, 'REVISAR_CON_IA', True):
        alertar(IA_APAGADA, "La revisión IA está APAGADA (REVISAR_CON_IA=False): los documentos que se suben "
                            "no se están revisando.")
        return False
    if not (getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')):
        alertar(IA_SIN_CLAVE, "La revisión IA no tiene OPENAI_API_KEY configurada: los documentos que se suben "
                              "no se están revisando.")
        return False
    return True


def revisar_en_segundo_plano(archivo_ids, consecutivo) -> bool:
    """
    Lanza la revisión IA de los archivos en un hilo aparte, para que la subida responda
    de inmediato. El resultado queda en RevisionIA y el frontend lo consulta después.
    Devuelve True si se lanzó (IA activa y con API key).
    """
    import threading
    from django.db import close_old_connections, transaction

    if not _ia_disponible():
        return False
    ids = list(archivo_ids)
    if not ids:
        return False

    def _trabajo():
        from gedocumental.models import ArchivoFacturacion
        close_old_connections()
        try:
            datos = obtener_contexto_admision(consecutivo)
            for archivo in ArchivoFacturacion.objects.filter(IdArchivo__in=ids):
                revisar_archivo(archivo, datos)
        except Exception as exc:
            logger.error("Error en revisión IA en segundo plano (admisión %s): %s", consecutivo, exc)
        finally:
            close_old_connections()

    # Se lanza cuando el archivo ya está confirmado en la BD
    transaction.on_commit(lambda: threading.Thread(target=_trabajo, daemon=True).start())
    return True


def reverificar_recaudo_con_zeus() -> int:
    """
    Hallazgos de recaudo pendientes: vuelve a comparar con SIESA lo que la IA leyó de la autorización
    (sin llamar a la IA). Si ya cuadra (se corrigió el cobro o el tipo de afiliado en Zeus):
      - hallazgo solo de recaudo → se cierra como CORREGIDO;
      - hallazgo con otros motivos → se quita la parte del recaudo de la descripción.
    """
    from django.utils import timezone
    from gedocumental.models import RevisionIA
    from gedocumental.services.recaudo import verificar_recaudo

    cerrados = 0
    for h in RevisionIA.objects.filter(Resuelta=False).exclude(DatosRecaudo=''):
        try:
            nuevo = verificar_recaudo(json.loads(h.DatosRecaudo), h.AdmisionId)
        except Exception as exc:
            logger.warning("No se pudo reverificar el recaudo del hallazgo %s: %s", h.IdRevision, exc)
            continue
        partes = (h.Descripcion or '').split(' | ')
        if nuevo:
            # Sigue habiendo un problema de recaudo, pero puede ser otro (ej. se dejó de validar el tipo de
            # afiliado y queda la diferencia de valor): la descripción se actualiza al motivo vigente
            solo_recaudo = h.TipoHallazgo in ('RECAUDO', 'INFORMACION') and len(partes) == 1
            descripcion = nuevo[1] if solo_recaudo else ' | '.join(partes[:-1] + [nuevo[1]])
            if descripcion != h.Descripcion:
                h.Descripcion = descripcion
                if solo_recaudo:
                    h.TipoHallazgo = nuevo[0]
                h.save(update_fields=['Descripcion', 'TipoHallazgo'])
                logger.info("Hallazgo %s: recaudo actualizado a '%s'", h.IdRevision, descripcion)
            continue
        if h.TipoHallazgo in ('RECAUDO', 'INFORMACION') and len(partes) == 1:
            h.Resuelta = True
            h.Resolucion = 'CORREGIDO'
            h.FechaResolucion = timezone.now()
            h.save(update_fields=['Resuelta', 'Resolucion', 'FechaResolucion'])
        else:
            h.Descripcion = partes[0]
            h.DatosRecaudo = ''
            h.save(update_fields=['Descripcion', 'DatosRecaudo'])
        cerrados += 1
        logger.info("Hallazgo %s: el recaudo ya cuadra con SIESA", h.IdRevision)
    return cerrados

