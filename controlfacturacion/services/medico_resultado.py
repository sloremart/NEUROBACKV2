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
    r'INTERCONSULTA|DIRIGID|SE REMITE|REMITE A|CONTROL CON|VALORACION POR|CITA CON', re.IGNORECASE)
MIN_TEXTO = 80          # menos caracteres = PDF escaneado (se lee la imagen)
MAX_PAGINAS_IA = 3      # primera y últimas páginas (encabezado y firma)

PROMPT_MEDICO = (
    "Este documento es el resultado, informe o historia clínica de un servicio de salud. Escribe el nombre completo "
    "del médico o profesional que REALIZÓ el estudio o la consulta y firma el documento (normalmente al final, "
    "junto a la firma, el registro médico o la especialidad; o en \"Médico\", \"Profesional\", \"Atendido por\", "
    "\"Realizado por\", \"Médico informante\"). NO escribas el médico que remite o solicita, el médico tratante "
    "que ordenó el estudio, la persona que imprime o transcribe, ni el paciente. Si firman varios profesionales "
    "del mismo estudio, escríbelos todos. Si no aparece ninguno, deja la lista vacía. Responde en JSON: "
    '{"medicos": ["<nombre tal como está escrito>", ...]}'
)


def _palabras(nombre) -> list[str]:
    return [t for t in h.tokens(nombre) if len(t) >= 3 and t not in ('DEL', 'LAS', 'LOS')]


def medicos_en_texto(texto: str, medicos: list[dict]) -> set[int]:
    """
    Códigos de Zeus de los médicos cuyo nombre aparece en el texto: al menos dos palabras del nombre en el mismo
    renglón (o en el renglón siguiente), y una de ellas un apellido (las dos últimas palabras del nombre en Zeus).
    No cuentan los renglones del médico que remite, de quien imprime, etc.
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
        for v in ventanas:
            presentes = {p for p in palabras if f' {p} ' in v}
            if len(presentes) >= 2 and presentes & apellidos:
                encontrados.add(int(m['codigo']))
                break
    return encontrados


def _nombres_por_ia(imagenes: list[str]) -> list[str]:
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    if not api_key:
        raise ValueError('OPENAI_API_KEY no configurada')
    modelo = getattr(settings, 'OPENAI_MODEL', '') or os.environ.get('OPENAI_MODEL', '') or 'gpt-4o-mini'
    contenido = [{"type": "text", "text": "Documento escaneado: ver imágenes adjuntas."}]
    contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                  for img in imagenes]
    respuesta = OpenAI(api_key=api_key).chat.completions.create(
        model=modelo, temperature=0, max_tokens=300, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": PROMPT_MEDICO}, {"role": "user", "content": contenido}])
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


def _paginas_firma(ruta: str) -> tuple[str, list[str]]:
    """
    (texto, imágenes) de la primera y las últimas páginas del PDF. La lectura general de RESULTADO solo da las
    primeras páginas (2 imágenes, hasta la página 6) y la firma suele ir en la última.
    """
    import base64
    import io
    import pdfplumber
    from gedocumental.services.ai_revision import MIN_CARACTERES_TEXTO
    textos, imagenes = [], []
    try:
        with pdfplumber.open(ruta) as pdf:
            for i in indices_firma(len(pdf.pages)):
                pagina = pdf.pages[i]
                texto = (pagina.extract_text() or '').strip()
                if len(texto) >= MIN_CARACTERES_TEXTO:
                    textos.append(texto)
                else:
                    buffer = io.BytesIO()
                    pagina.to_image(resolution=200).original.convert('RGB').save(buffer, format='PNG')
                    imagenes.append(base64.b64encode(buffer.getvalue()).decode())
    except Exception as exc:
        logger.warning('No se pudieron leer las páginas de firma de %s: %s', ruta, exc)
    return '\n'.join(textos), imagenes


def leer_medico(ruta: str, medicos: list[dict], activos: set | None = None) -> dict:
    """{'cod_medicos': {..}, 'nombres': '...', 'modo': 'texto'|'imagen'}. Lanza excepción si no se pudo leer."""
    from gedocumental.services.ai_revision import _leer_documento
    if not os.path.exists(ruta):
        raise FileNotFoundError(f'No existe el archivo {ruta}')
    texto, imagenes = _leer_documento(ruta, 'RESULTADO')
    if ruta.lower().endswith('.pdf'):
        texto_firma, imagenes_firma = _paginas_firma(ruta)
        texto = '\n'.join(t for t in (texto, texto_firma) if t)
        if imagenes_firma:
            imagenes = imagenes_firma
    if len((texto or '').strip()) >= MIN_TEXTO:
        cods = medicos_en_texto(texto, medicos)
        if cods:
            nombres = ', '.join(m['nombre'] for m in medicos if int(m['codigo']) in cods)
            return {'cod_medicos': cods, 'nombres': nombres, 'modo': 'texto'}
        if not imagenes:
            return {'cod_medicos': set(), 'nombres': '', 'modo': 'texto'}
    if not imagenes:
        raise ValueError('El documento no tiene texto ni imágenes legibles')
    if len(imagenes) > MAX_PAGINAS_IA:
        imagenes = [imagenes[0]] + imagenes[-(MAX_PAGINAS_IA - 1):]
    nombres = _nombres_por_ia(imagenes)
    cods = {c for c in (h.asociar_medico(n, medicos, activos) for n in nombres) if c}
    return {'cod_medicos': cods, 'nombres': ', '.join(nombres), 'modo': 'imagen'}


def procesar(estudios, forzar: bool = False, progreso=None) -> dict:
    """
    Lee el médico de los RESULTADOS de esas admisiones que aún no se han leído (o todos con forzar).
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
    leidos = set(MedicoResultado.objects.filter(archivo_id__in=[a.pk for a in archivos])
                 .values_list('archivo_id', flat=True)) if not forzar else set()
    pendientes = [a for a in archivos if a.pk not in leidos and a.RutaArchivo]
    medicos, activos = medicos_zeus(), _medicos_activos()
    conteo = {'archivos': len(archivos), 'leidos': 0, 'errores': 0, 'sin_medico': 0}
    for n, a in enumerate(pendientes, 1):
        datos = {'admision_id': a.Admision_id, 'cod_medicos': '', 'nombres': '', 'modo': '', 'error': ''}
        try:
            r = leer_medico(a.RutaArchivo.path, medicos, activos)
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
