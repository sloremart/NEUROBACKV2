"""
Electrodiagnóstico (auditoría de honorarios, mes vencido): se paga por unidad (nervio / extremidad), así que se
valida que el RESULTADO cargado en GE traiga lo facturado en Zeus. Ej.: facturadas 4 neuroconducciones y el informe
solo muestra 3 nervios → error en el resultado (pestaña "Errores en resultados" y alerta en el detalle del médico).

La IA cuenta lo estudiado (texto del PDF si lo tiene; imagen si es escaneado). Lo leído queda en CantidadResultado
(un archivo se lee una sola vez).
"""

import json
import logging
import os

from django.conf import settings

from controlfacturacion.services import honorarios as h

logger = logging.getLogger(__name__)

CUPS_ELECTRO = {
    '891509': ('neuroconduccion_nervios', 'nervios en la neuroconducción'),
    '930860': ('emg_extremidades', 'extremidades con electromiografía'),
    '891515': ('reflejo_h_nervios', 'nervios con reflejo H'),
    '891514': ('onda_f_nervios', 'nervios con onda F'),
}
MIN_TEXTO = 80
MAX_PAGINAS_TEXTO = 12
MAX_PAGINAS_IMAGEN = 4
TIEMPO_IA = 90

PROMPT = (
    "Este documento es el informe de un estudio de electrodiagnóstico (electromiografía y/o neuroconducción). "
    "Cuenta lo que el informe muestra REALMENTE estudiado, en las tablas de resultados y en la descripción "
    "(no lo que se ordenó ni lo que dice el título):\n"
    "- neuroconduccion_nervios: nervios estudiados con neuroconducción. Cada nervio cuenta por separado por lado "
    "(derecho / izquierdo) y por tipo (motor y sensitivo son dos). Ej.: mediano motor derecho, mediano sensitivo "
    "derecho y cubital motor derecho = 3. Aquí NO cuentes la onda F ni el reflejo H.\n"
    "- emg_extremidades: extremidades (brazo derecho, brazo izquierdo, pierna derecha, pierna izquierda) con "
    "músculos explorados con electromiografía de aguja.\n"
    "- reflejo_h_nervios: nervios con reflejo H (cada lado cuenta).\n"
    "- onda_f_nervios: nervios con onda F (cada lado cuenta).\n"
    "Si el informe no trae ese estudio, pon 0. Responde en JSON: "
    '{"neuroconduccion_nervios": n, "emg_extremidades": n, "reflejo_h_nervios": n, "onda_f_nervios": n}'
)


def es_electro(cod_servicio) -> bool:
    return h.cups_base(cod_servicio) in CUPS_ELECTRO


def unidad(cod_servicio) -> str:
    return CUPS_ELECTRO.get(h.cups_base(cod_servicio), ('', 'unidades'))[1]


def de_respuesta(datos: dict) -> dict:
    """Respuesta de la IA → {cups_base: cantidad}."""
    salida = {}
    for cups, (campo, _) in CUPS_ELECTRO.items():
        try:
            salida[cups] = int(float(datos.get(campo) or 0))
        except (TypeError, ValueError):
            continue
    return salida


def a_texto(cantidades: dict) -> str:
    return '; '.join(f"{c}:{n}" for c, n in sorted(cantidades.items()))


def de_texto(texto) -> dict:
    salida = {}
    for parte in str(texto or '').split(';'):
        if ':' in parte:
            c, n = parte.split(':', 1)
            if n.strip().isdigit():
                salida[c.strip()] = int(n.strip())
    return salida


def _documento(ruta: str) -> tuple[str, list[str]]:
    """(texto, imágenes): texto de las páginas del PDF; imágenes solo si no tiene texto (escaneado) o es foto."""
    from controlfacturacion.services import medico_resultado as mres
    if not os.path.exists(ruta):
        raise FileNotFoundError(f'No existe el archivo {ruta}')
    if not ruta.lower().endswith('.pdf'):
        from gedocumental.services.ai_revision import _leer_documento
        return _leer_documento(ruta, 'RESULTADO')
    pdf = mres._abrir_pdf(ruta)
    try:
        textos = []
        for i in range(min(len(pdf), MAX_PAGINAS_TEXTO)):
            pagina = pdf[i]
            try:
                tp = pagina.get_textpage()
                textos.append((tp.get_text_range() or '').strip())
                tp.close()
            finally:
                pagina.close()
        texto = '\n'.join(t for t in textos if t)
        if len(texto.strip()) >= MIN_TEXTO:
            return texto, []
        imagenes = []
        for i in range(min(len(pdf), MAX_PAGINAS_IMAGEN)):
            pagina = pdf[i]
            try:
                imagenes.append(mres._png(pagina.render(scale=200 / 72).to_pil()))
            finally:
                pagina.close()
        return '', imagenes
    finally:
        pdf.close()


def leer(ruta: str) -> dict:
    """Nervios / extremidades que trae el resultado: {cups_base: n}. Lanza excepción si no se pudo leer."""
    from openai import OpenAI
    api_key = getattr(settings, 'OPENAI_API_KEY', '') or os.environ.get('OPENAI_API_KEY', '')
    if not api_key:
        raise ValueError('OPENAI_API_KEY no configurada')
    modelo = getattr(settings, 'OPENAI_MODEL', '') or os.environ.get('OPENAI_MODEL', '') or 'gpt-4o-mini'
    texto, imagenes = _documento(ruta)
    if texto:
        contenido = [{"type": "text", "text": "Texto del informe:\n" + texto[:20000]}]
    elif imagenes:
        contenido = [{"type": "text", "text": "Informe escaneado: ver imágenes adjuntas."}]
        contenido += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}", "detail": "high"}}
                      for img in imagenes]
    else:
        raise ValueError('El documento no tiene texto ni imágenes legibles')
    respuesta = OpenAI(api_key=api_key, timeout=TIEMPO_IA, max_retries=1).chat.completions.create(
        model=modelo, temperature=0, max_tokens=200, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": PROMPT}, {"role": "user", "content": contenido}])
    try:
        datos = json.loads(respuesta.choices[0].message.content or '{}')
    except ValueError:
        datos = {}
    return de_respuesta(datos)


def estudios_electro(estudios) -> set:
    """Admisiones (de las dadas) que facturan electrodiagnóstico en SIESA (sin cargos revertidos)."""
    from django.db import connections
    ids = sorted({int(e) for e in estudios if e})
    salida = set()
    with connections['zeussalud'].cursor() as cur:
        for i in range(0, len(ids), 1000):
            cur.execute(
                f"""SELECT DISTINCT estudio FROM sis_deta
                    WHERE estudio IN ({', '.join(str(x) for x in ids[i:i + 1000])})
                      AND ISNULL(ItemRevertido, 0) = 0
                      AND LEFT(LTRIM(cod_servicio), 6) IN ({', '.join(f"'{c}'" for c in CUPS_ELECTRO)})""")
            salida |= {int(r[0]) for r in cur.fetchall()}
    return salida


def procesar(estudios, forzar: bool = False, progreso=None) -> dict:
    """Lee las cantidades de los RESULTADOS de esas admisiones (las de electrodiagnóstico) que faltan."""
    from gedocumental.models import ArchivoFacturacion
    from controlfacturacion.models import CantidadResultado

    estudios = sorted({int(e) for e in estudios})
    archivos = []
    for i in range(0, len(estudios), 1000):
        archivos += list(ArchivoFacturacion.objects.filter(Admision_id__in=estudios[i:i + 1000],
                                                          Tipo__iexact='RESULTADO'))
    leidos = set() if forzar else set(CantidadResultado.objects.filter(
        archivo_id__in=[a.pk for a in archivos]).values_list('archivo_id', flat=True))
    pendientes = [a for a in archivos if a.pk not in leidos and a.RutaArchivo]
    conteo = {'archivos': len(archivos), 'leidos': 0, 'errores': 0}
    for n, a in enumerate(pendientes, 1):
        try:
            cantidades = leer(a.RutaArchivo.path)
            CantidadResultado.objects.update_or_create(
                archivo_id=a.pk, defaults={'admision_id': a.Admision_id, 'cantidades': a_texto(cantidades)})
            conteo['leidos'] += 1
        except Exception as exc:
            # No se guarda: se vuelve a intentar en la próxima lectura
            logger.warning('No se pudo leer la cantidad del resultado %s: %s', a.pk, exc)
            conteo['errores'] += 1
        if progreso:
            progreso(n, len(pendientes))
    return conteo


def por_estudio(estudios) -> dict:
    """{estudio: {cups_base: n}}; varios archivos de resultado: vale el que más trae de cada estudio."""
    from gedocumental.models import ArchivoFacturacion
    from controlfacturacion.models import CantidadResultado

    estudios = sorted({int(e) for e in estudios})
    vigentes = set()
    for i in range(0, len(estudios), 1000):
        vigentes |= set(ArchivoFacturacion.objects.filter(Admision_id__in=estudios[i:i + 1000],
                                                          Tipo__iexact='RESULTADO').values_list('pk', flat=True))
    salida = {}
    ids = sorted(vigentes)
    for i in range(0, len(ids), 1000):
        for r in CantidadResultado.objects.filter(archivo_id__in=ids[i:i + 1000]):
            x = salida.setdefault(r.admision_id, {})
            for c, n in de_texto(r.cantidades).items():
                x[c] = max(n, x.get(c, 0))
    return salida


def faltante(cod_servicio, cantidad, cantidades_resultado: dict | None) -> int | None:
    """Cantidad que trae el resultado si es MENOR que la facturada (error); None si está bien o no se ha leído."""
    if not cantidades_resultado or not es_electro(cod_servicio):
        return None
    n = cantidades_resultado.get(h.cups_base(cod_servicio))
    if n is None:
        return None
    return n if n < int(cantidad or 1) else None
