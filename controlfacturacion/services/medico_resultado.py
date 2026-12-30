"""
Médico que realizó / firma cada RESULTADO cargado en GE, para validar en la auditoría de honorarios (mes vencido)
que el médico al que se le paga la línea sea el del resultado (regla 2026-11-30).

- PDF con texto: se buscan en el texto los nombres de los médicos de Zeus (Medicos), sin contar los renglones del
  médico que remite / solicita, de quien imprime o transcribe.
- PDF escaneado o imagen: consulta corta a la IA ("¿quién firma?") y el nombre se asocia a Zeus con
  honorarios.asociar_medico.
Lo leído se guarda en MedicoResultado (una fila por archivo) para no volver a leer el PDF en cada consulta.
"""

import json
import logging
import os
import re

from django.conf import settings

from controlfacturacion.services import honorarios as h

logger = logging.getLogger(__name__)

# Renglones que nombran a un médico que NO es quien hizo el estudio
RENGLON_OTRO_MEDICO = re.compile(
    r'REMIT|SOLICIT|ORDENAD|ORDENA\b|TRATANTE|IMPRES|IMPRIM|TRANSCRI|REFIER|ENVIAD|ENVIA\b|USUARIO|REMISION|'
    r'INTERCONSULTA|DIRIGID|SE REMITE|REMITE A|CONTROL CON|VALORACION POR|CITA CON|'
    # Encabezado del equipo de polisomnografía (Cadwell): "Physician: SALINAS EDNA" es el médico de la agenda,
    # no quien lee; la que firma va en el sello (caso 14176, Dra. Karen Rizcala, 2026-12-30)
    r'PHYSICIAN|TECHNICIAN', re.IGNORECASE)
MIN_TEXTO = 80          # menos caracteres = PDF escaneado (se lee la imagen)
PRIMERAS_PAGINAS = 3    # el nombre se busca en las primeras páginas y en las últimas (polisomnografía: firma en la 2)
TIEMPO_IA = 90          # segundos máximos de espera a la IA (antes podía quedarse 10 min)
MAX_PAGINAS_IA = 3      # primera y últimas páginas (encabezado y firma)

PROMPT_MEDICO = (
    "Este documento es el resultado, informe o historia clínica de un servicio de salud. Escribe el nombre completo "
    "del médico o profesional que REALIZÓ el estudio o la consulta y firma el documento (normalmente al final, "
    "junto a la firma, el registro médico o la especialidad; o en \"Médico\", \"Profesional\", \"Atendido por\", "
    "\"Realizado por\", \"Médico informante\"). NO escribas el médico que remite o solicita, el médico tratante "
    "que ordenó el estudio, la persona que imprime o transcribe, ni el paciente. Si firman varios profesionales "
    "del mismo estudio, escríbelos todos. La firma suele ser una imagen pegada con un sello (\"Dr. ...\", R.M., "
    "especialidad): lee el nombre del sello. Si no aparece ninguno o no se alcanza a leer, deja la lista vacía; "
    "no adivines. Responde en JSON: "
    '{"medicos": ["<nombre tal como está escrito>", ...]}'
)
# Se agrega a PROMPT_MEDICO con los médicos de Zeus: ayuda a leer firmas borrosas ("Dr. Roberto Ortega") sin
# confundirlas con el paciente (caso 36673: leyó "ORTIZ MONTIJO, CARLOS" de la paciente)
PROMPT_CANDIDATOS = (
    "\nMédicos de la institución: {nombres}. Si el sello o el nombre corresponde a uno de ellos, escribe el nombre "
    "como está en esta lista. El nombre del paciente (\"Paciente:\") nunca es el médico."
)
FRACCION_FIRMA = 0.5    # mitad inferior de la última página: zona de la firma, ampliada para la IA


def _palabras(nombre) -> list[str]:
    return [t for t in h.tokens(nombre) if len(t) >= 3 and t not in ('DEL', 'LAS', 'LOS')]


def es_nombre_paciente(palabras, paciente: str) -> bool:
    """Las palabras halladas son todas del nombre del paciente (caso 37421: paciente WILSON CASTRO JAIME tomado
    como el Dr. WILSON EBERTO GUZMAN CASTRO)."""
    del_paciente = set(_palabras(paciente))
    return bool(del_paciente) and set(palabras) <= del_paciente


def medicos_en_texto(texto: str, medicos: list[dict], paciente: str = '') -> set[int]:
    """
    Códigos de Zeus de los médicos cuyo nombre aparece en el texto: al menos dos palabras del nombre en el mismo
    renglón (o en el renglón siguiente), y una de ellas un apellido (las dos últimas palabras del nombre en Zeus).
    No cuentan los renglones del médico que remite, de quien imprime, etc., ni las palabras que solo son del
    nombre del paciente.
    """
    renglones = [h.plano(r) for r in str(texto or '').splitlines()]
    renglones = [r for r in renglones if r and not RENGLON_OTRO_MEDICO.search(r)]
    ventanas = [' ' + ' '.join(re.split(r'[^A-Z0-9]+', a + ' ' + b)) + ' '
                for a, b in zip(renglones, renglones[1:] + [''])]
    encontrados = set()
    for m in medicos:
        if any(n in h.plano(m.get('especialidad')) for n in h._NO_MEDICOS):
            continue
        palabras = _palabras(m.get('nombre'))
        if len(palabras) < 2:
            continue
        apellidos = set(palabras[-2:]) if len(palabras) >= 3 else {palabras[-1]}
        # Dos palabras del nombre seguidas sin espacio (PDF del equipo con el texto pegado: "WILLINGTONCHONA")
        pegados = [(a + b, a, b) for i, a in enumerate(palabras) for b in palabras[i + 1:]
                   if ({a, b} & apellidos) and len(a + b) >= 10]
        for v in ventanas:
            presentes = {p for p in palabras if f' {p} ' in v}
            compacto = v.replace(' ', '')
            if ((len(presentes) >= 2 and presentes & apellidos and not es_nombre_paciente(presentes, paciente))
                    or any(x in compacto for x, a, b in pegados if not es_nombre_paciente((a, b), paciente))):
                encontrados.add(int(m['codigo']))
                break
    return encontrados


def _candidatos(medicos: list[dict], activos: set | None) -> list[str]:
    """Nombres de los médicos con producción reciente (sin enfermería, técnicos, etc.) para orientar a la IA."""
    return sorted({m['nombre'] for m in medicos
                   if m.get('nombre') and (not activos or int(m['codigo']) in activos)
                   and not any(n in h.plano(m.get('especialidad')) for n in h._NO_MEDICOS)})


def _nombres_por_ia(imagenes: list[str], candidatos: list[str] | None = None) -> list[str]:
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    if not api_key:
        raise ValueError('OPENAI_API_KEY no configurada')
    modelo = getattr(settings, 'OPENAI_MODEL', '') or os.environ.get('OPENAI_MODEL', '') or 'gpt-4o-mini'
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    respuesta = OpenAI(api_key=api_key, timeout=TIEMPO_IA, max_retries=1).chat.completions.create(
        model=modelo, temperature=0, max_tokens=300, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": PROMPT_MEDICO + (
            PROMPT_CANDIDATOS.format(nombres='; '.join(candidatos)) if candidatos else '')},
                  {"role": "user", "content": contenido}])
    try:
        nombres = json.loads(respuesta.choices[0].message.content or '{}').get('medicos') or []
    except ValueError:
        nombres = []
    return [str(n).strip() for n in nombres if str(n).strip()]


def indices_firma(total: int, maximo: int = MAX_PAGINAS_IA) -> list[int]:
    """Páginas (base 0) donde buscar quién firma: la primera (encabezado) y las últimas (firma)."""
    if total <= 0:
        return []
    return sorted({0, *range(max(total - (maximo - 1), 0), total)})


def _png(imagen) -> str:
    import base64
    import io
    buffer = io.BytesIO()
    imagen.convert('RGB').save(buffer, format='PNG')
    return base64.b64encode(buffer.getvalue()).decode()


def _abrir_pdf(ruta: str):
    import pypdfium2 as pdfium
    return pdfium.PdfDocument(ruta)


def _texto_paginas(pdf) -> str:
    """
    Texto de las primeras PRIMERAS_PAGINAS y de las 2 últimas (encabezado y firma; polisomnografía firmada en la
    hoja 2; las del medio de un EEG son trazos de varios MB, caso 36673), con pdfium (motor en C). pdfplumber
    analiza cada trazo del PDF: un informe de EEG con los trazos dibujados tardaba 88 s y un núcleo al 100 %
    (caso 36673); pdfium lo hace en una fracción de segundo.
    """
    n = len(pdf)
    textos = []
    for i in sorted(set(range(min(n, PRIMERAS_PAGINAS))) | set(indices_firma(n))):
        pagina = pdf[i]
        try:
            textpage = pagina.get_textpage()
            textos.append((textpage.get_text_range() or '').strip())
            textpage.close()
        finally:
            pagina.close()
    return '\n'.join(t for t in textos if t)


def _imagenes_paginas(pdf, paginas: list[int]) -> list[str]:
    """
    Imagen de esas páginas más la mitad inferior de la última ampliada: la firma y el sello suelen ir pegados como
    imagen (casos 34827, 36673, 34824).
    """
    imagenes = []
    for i in paginas:
        pagina = pdf[i]
        try:
            imagenes.append(_png(pagina.render(scale=200 / 72).to_pil()))
        finally:
            pagina.close()
    if paginas:
        pagina = pdf[paginas[-1]]
        try:
            # crop = lo que se recorta (izquierda, abajo, derecha, arriba): se quita la parte de arriba
            arriba = float(pagina.get_height()) * (1 - FRACCION_FIRMA)
            imagenes.append(_png(pagina.render(scale=300 / 72, crop=(0, 0, 0, arriba)).to_pil()))
        finally:
            pagina.close()
    return imagenes


def _sin_titulo(nombre: str) -> str:
    """'Dr. Roberto Ortega R.M. 0984-99' -> 'Roberto Ortega': el título y el registro impiden asociarlo con Zeus."""
    nombre = re.sub(r'\b(DRA?|DOCTORA?|MD|M\.D|R\.?M|REG(ISTRO)?)\b\.?', ' ', str(nombre or ''), flags=re.IGNORECASE)
    return ' '.join(re.sub(r'[\d.\-]+', ' ', nombre).split())


def _leer_con_ia(imagenes: list[str], medicos: list[dict], activos: set | None,
                 paciente: str = '') -> tuple[list[str], set]:
    nombres = _nombres_por_ia(imagenes, _candidatos(medicos, activos))
    # Si la IA devolvió el nombre del paciente no es el médico
    nombres = [n for n in nombres if not es_nombre_paciente(_palabras(_sin_titulo(n)), paciente)]
    return nombres, {c for c in (h.asociar_medico(_sin_titulo(n), medicos, activos) for n in nombres) if c}


def leer_medico(ruta: str, medicos: list[dict], activos: set | None = None, paciente: str = '') -> dict:
    """{'cod_medicos': {..}, 'nombres': '...', 'modo': 'texto'|'imagen'}. Lanza excepción si no se pudo leer."""
    if not os.path.exists(ruta):
        raise FileNotFoundError(f'No existe el archivo {ruta}')
    if not ruta.lower().endswith('.pdf'):
        from gedocumental.services.ai_revision import _leer_documento
        _, imagenes = _leer_documento(ruta, 'RESULTADO')   # foto o imagen subida
        if not imagenes:
            raise ValueError('La imagen no se pudo leer')
        nombres, cods = _leer_con_ia(imagenes, medicos, activos, paciente)
        return {'cod_medicos': cods, 'nombres': ', '.join(nombres), 'modo': 'imagen'}

    pdf = _abrir_pdf(ruta)
    try:
        texto = _texto_paginas(pdf)
        cods = medicos_en_texto(texto, medicos, paciente) if len(texto.strip()) >= MIN_TEXTO else set()
        if cods:
            nombres = ', '.join(m['nombre'] for m in medicos if int(m['codigo']) in cods)
            return {'cod_medicos': cods, 'nombres': nombres, 'modo': 'texto'}
        # El nombre no está en el texto (escaneado, o firma y sello pegados como imagen): lo lee la IA.
        # Primero SOLO la página 1: en los EEG y estudios con trazos la firma va en la primera y las demás son
        # los trazos del examen, pesados y sin la firma (caso 36673)
        nombres, cods = _leer_con_ia(_imagenes_paginas(pdf, [0]), medicos, activos, paciente)
        # Después: la página 2 (polisomnografía: la firma va en la segunda hoja) y las últimas
        ultimas = sorted({i for i in (1, *indices_firma(len(pdf))) if 0 < i < len(pdf)})
        if not cods and ultimas:
            # Escaneado de varias páginas con la firma al final
            mas, cods = _leer_con_ia(_imagenes_paginas(pdf, ultimas), medicos, activos, paciente)
            nombres += mas
    finally:
        pdf.close()
    return {'cod_medicos': cods, 'nombres': ', '.join(nombres), 'modo': 'imagen'}


def pacientes_por_estudio(estudios) -> dict:
    """{estudio: nombre del paciente} de Zeus."""
    from django.db import connections
    from gedocumental.services.ai_revision import _reparar_texto
    estudios = sorted({int(e) for e in estudios})
    salida = {}
    with connections['zeussalud'].cursor() as cur:
        for i in range(0, len(estudios), 1000):
            lote = estudios[i:i + 1000]
            cur.execute(
                f"""SELECT sm.con_estudio, COALESCE(sp.primer_nom,'') + ' ' + COALESCE(sp.segundo_nom,'') + ' '
                           + COALESCE(sp.primer_ape,'') + ' ' + COALESCE(sp.segundo_ape,'')
                    FROM sis_maes sm JOIN sis_paci sp ON sp.autoid = sm.autoid
                    WHERE sm.con_estudio IN ({','.join(['%s'] * len(lote))})""", lote)
            salida.update({int(e): ' '.join(_reparar_texto(n or '').split()) for e, n in cur.fetchall()})
    return salida


def procesar(estudios, forzar: bool = False, progreso=None, sin_medico: bool = False,
             paciente: bool = False) -> dict:
    """
    Lee el médico de los RESULTADOS de esas admisiones que aún no se han leído (o todos con forzar).
    paciente=True: vuelve a leer los que quedaron con un médico cuyo nombre coincide con el del paciente.
    progreso(hechos, total): se llama después de cada archivo.
    """
    from gedocumental.models import ArchivoFacturacion
    from controlfacturacion.models import MedicoResultado
    from controlfacturacion.views_auditoria import medicos_zeus, _medicos_activos

    estudios = sorted({int(e) for e in estudios})
    archivos = []
    for i in range(0, len(estudios), 1000):
        archivos += list(ArchivoFacturacion.objects.filter(Admision_id__in=estudios[i:i + 1000],
                                                          Tipo__iexact='RESULTADO'))
    leidos = MedicoResultado.objects.filter(archivo_id__in=[a.pk for a in archivos])
    if sin_medico:   # vuelve a leer los que quedaron sin médico identificado (lectura mejorada)
        leidos = leidos.exclude(cod_medicos='')
    medicos, activos = medicos_zeus(), _medicos_activos()
    pacientes = pacientes_por_estudio(estudios)
    if paciente:
        # Leídos con un médico que en realidad es el nombre del paciente: se vuelven a leer
        por_cod = {int(m['codigo']): m['nombre'] for m in medicos}
        adm = {a.pk: a.Admision_id for a in archivos}
        sospechosos = {r.archivo_id for r in leidos if any(
            len(set(_palabras(por_cod.get(int(c), ''))) & set(_palabras(pacientes.get(adm.get(r.archivo_id), '')))) >= 2
            for c in r.cod_medicos.split(',') if c.strip().isdigit())}
        leidos = leidos.exclude(archivo_id__in=sospechosos)
    leidos = set(leidos.values_list('archivo_id', flat=True)) if not forzar else set()
    pendientes = [a for a in archivos if a.pk not in leidos and a.RutaArchivo]
    conteo = {'archivos': len(archivos), 'leidos': 0, 'errores': 0, 'sin_medico': 0}
    for n, a in enumerate(pendientes, 1):
        datos = {'admision_id': a.Admision_id, 'cod_medicos': '', 'nombres': '', 'modo': '', 'error': ''}
        try:
            r = leer_medico(a.RutaArchivo.path, medicos, activos, pacientes.get(a.Admision_id, ''))
            datos.update(cod_medicos=','.join(str(c) for c in sorted(r['cod_medicos'])), nombres=r['nombres'][:500],
                         modo=r['modo'])
            conteo['leidos'] += 1
            conteo['sin_medico'] += not r['cod_medicos']
        except Exception as exc:
            logger.warning('No se pudo leer el médico del resultado %s: %s', a.pk, exc)
            datos['error'] = str(exc)[:300]
            conteo['errores'] += 1
        if not datos['error']:
            # Si falló (IA caída, PDF dañado) no se guarda: se vuelve a intentar en la próxima lectura
            MedicoResultado.objects.update_or_create(archivo_id=a.pk, defaults=datos)
        if progreso:
            progreso(n, len(pendientes))
    return conteo


def medicos_por_estudio(estudios) -> dict:
    """{estudio: {'cods': {..}, 'nombres': [...], 'archivos': n, 'sin_leer': n}} de los RESULTADOS leídos."""
    from gedocumental.models import ArchivoFacturacion
    from controlfacturacion.models import MedicoResultado

    estudios = sorted({int(e) for e in estudios})
    archivos = {}
    for i in range(0, len(estudios), 1000):
        for pk, adm in ArchivoFacturacion.objects.filter(Admision_id__in=estudios[i:i + 1000],
                                                         Tipo__iexact='RESULTADO').values_list('pk', 'Admision_id'):
            archivos[pk] = adm
    leidos = {}
    ids = list(archivos)
    for i in range(0, len(ids), 1000):
        for r in MedicoResultado.objects.filter(archivo_id__in=ids[i:i + 1000]):
            leidos[r.archivo_id] = r
    salida = {}
    for pk, adm in archivos.items():
        x = salida.setdefault(adm, {'cods': set(), 'nombres': [], 'archivos': 0, 'sin_leer': 0})
        x['archivos'] += 1
        r = leidos.get(pk)
        if r is None or r.error:
            x['sin_leer'] += 1
            continue
        x['cods'] |= {int(c) for c in r.cod_medicos.split(',') if c.strip().isdigit()}
        if r.nombres:
            x['nombres'].append(r.nombres)
    return salida
