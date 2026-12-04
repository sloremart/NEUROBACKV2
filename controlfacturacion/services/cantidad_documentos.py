"""
Auditoría de honorarios: la cantidad que se le paga al médico debe estar soportada por la ORDEN y la AUTORIZACION
cargadas en GE (y por el RESULTADO, ver cantidad_resultado.py). Ej.: Zeus factura 891509 x8 y la autorización
da "CANTIDAD 4" → se está cobrando más de lo autorizado.

No se vuelve a llamar a la IA: la revisión IA de GE ya leyó cada orden / autorización al cargarla, la comparó con
Zeus por CUPS (anotación "CANTIDAD N" al pie, horas de monitorización, bilateral, varias autorizaciones en un
PDF...) y guardó el veredicto (RevisionIA.TipoHallazgo) y las cantidades que leyó (RevisionIA.Cantidades, desde
2026-11-13). Aquí se toma la ÚLTIMA revisión de cada archivo vigente:
  - revisión OK, o hallazgo DESCARTADO (la IA leyó mal) ............. la cantidad está soportada
  - hallazgo pendiente de cantidad y el documento trae MENOS ......... EXCEDE (se factura más de lo soportado)
  - otro hallazgo pendiente (paciente no corresponde, vigencia...) ... REVISAR (la cantidad no se pudo confirmar)
Facturar MENOS de lo autorizado / ordenado no es error (regla 2026-11-19, caso 35852).
"""

import re

from controlfacturacion.services import honorarios as h

TIPOS = ('ORDEN', 'AUTORIZACION')
_MOTIVO_CANTIDAD = re.compile(r'CANTIDAD|CANTIDADES|\bHORAS\b', re.IGNORECASE)

ESTADOS = {
    'OK': 'Cantidad soportada',
    'EXCEDE': 'Se factura más de lo soportado',
    'REVISAR': 'Documento con hallazgo: cantidad sin confirmar',
    'SIN_REVISAR': 'Documento sin revisión IA',
    'SIN_DOCUMENTO': 'Documento no cargado',
    'NO_EXIGIDO': 'El contrato no lo exige',
}


def _parsear(texto) -> dict:
    """'883101:1; 891509-1:8' → {'883101': 1, '891509': 8} (el mismo CUPS repetido se suma)."""
    salida = {}
    for cups, n in re.findall(r'(\d{6})(?:-\d{1,2})?\s*[:=]\s*(\d{1,3})(?!\d)', str(texto or '')):
        salida[cups] = salida.get(cups, 0) + int(n)
    return salida


def por_estudio(estudios) -> dict:
    """
    {estudio: {'ORDEN': [doc, ...], 'AUTORIZACION': [...]}} con la última revisión IA de cada archivo vigente:
    doc = {'archivo', 'tipo_hallazgo', 'pendiente', 'resolucion', 'descripcion', 'cantidades': {cups: n}}.
    """
    from gedocumental.models import ArchivoFacturacion, RevisionIA

    estudios = sorted({int(e) for e in estudios if e})
    archivos = []
    for i in range(0, len(estudios), 1000):
        archivos += list(ArchivoFacturacion.objects.filter(Admision_id__in=estudios[i:i + 1000])
                         .values('IdArchivo', 'Admision_id', 'Tipo'))
    archivos = [a for a in archivos if (a['Tipo'] or '').strip().upper() in TIPOS]
    ultima = {}
    ids = [a['IdArchivo'] for a in archivos]
    for i in range(0, len(ids), 1000):
        for r in (RevisionIA.objects.filter(IdArchivo_id__in=ids[i:i + 1000]).order_by('IdRevision')
                  .values('IdArchivo_id', 'TipoHallazgo', 'Resuelta', 'Resolucion', 'Descripcion', 'Cantidades')):
            ultima[r['IdArchivo_id']] = r   # queda la de mayor IdRevision
    salida = {}
    for a in archivos:
        r = ultima.get(a['IdArchivo'])
        doc = {'archivo': a['IdArchivo'], 'revisado': r is not None}
        if r:
            doc.update(tipo_hallazgo=(r['TipoHallazgo'] or '').upper(), pendiente=not r['Resuelta'],
                       resolucion=r['Resolucion'] or '', descripcion=r['Descripcion'] or '',
                       cantidades=_parsear(r['Cantidades']))
        salida.setdefault(a['Admision_id'], {}).setdefault(a['Tipo'].strip().upper(), []).append(doc)
    return salida


def _estado_documento(doc: dict, cups: str, cantidad: int) -> dict:
    """Estado de UNA orden / autorización para la línea (cups base, cantidad facturada)."""
    if not doc['revisado']:
        return {'estado': 'SIN_REVISAR'}
    leida = doc['cantidades'].get(cups)
    if doc['tipo_hallazgo'] == 'OK' or doc['resolucion'] == 'DESCARTADO':
        # La revisión validó la cantidad contra Zeus (la anotación "CANTIDAD N" prevalece sobre la tabla aunque
        # en Cantidades haya quedado el 1 de la tabla): se muestra la leída solo si cubre lo facturado
        return {'estado': 'OK', 'cantidad': leida if leida is not None and leida >= cantidad else None}
    if doc['resolucion'] == 'ACEPTADO':
        return {'estado': 'OK', 'cantidad': leida, 'nota': 'Hallazgo aceptado manualmente en GE'}
    motivo = doc['descripcion']
    if re.search(r'NO CORRESPONDE', motivo.upper()):
        # Documento de otro paciente (error de cargue): la cantidad no se puede validar con él
        return {'estado': 'REVISAR', 'cantidad': leida, 'nota': motivo}
    # La misma IA dice que el documento trae la anotación con lo facturado ("se indica CANTIDAD #8", caso 37874)
    anotadas = {int(x) for x in re.findall(r'CANTIDAD\s*(?:#|N[O°º]\.?)?\s*(\d{1,3})\b', motivo.upper())}
    if cantidad in anotadas or any(x >= cantidad > 1 for x in anotadas):
        return {'estado': 'OK', 'cantidad': max(anotadas)}
    habla_de_otro = (set(re.findall(r'\b(\d{6})\b', motivo)) - {cups}) and cups not in motivo
    if _MOTIVO_CANTIDAD.search(motivo) and not habla_de_otro:
        if leida is not None and leida >= cantidad:
            return {'estado': 'OK', 'cantidad': leida}   # la orden pide más: no es error
        if leida is not None:
            return {'estado': 'EXCEDE', 'cantidad': leida, 'nota': motivo}
        return {'estado': 'REVISAR', 'nota': motivo}
    if leida is not None and leida >= cantidad:
        return {'estado': 'OK', 'cantidad': leida}
    return {'estado': 'REVISAR', 'cantidad': leida, 'nota': motivo}


_PRIORIDAD = ('OK', 'EXCEDE', 'REVISAR', 'SIN_REVISAR')


def estado_linea(tipo: str, docs: list | None, cod_servicio, cantidad, exigido: bool) -> dict:
    """
    Estado de la cantidad de la línea frente a la ORDEN o la AUTORIZACION (tipo). Con varios archivos del mismo
    tipo basta con que uno la soporte.
    """
    cups, n = h.cups_base(cod_servicio), int(cantidad or 1)
    if not docs:
        return {'estado': 'SIN_DOCUMENTO' if exigido else 'NO_EXIGIDO'}
    estados = [_estado_documento(d, cups, n) for d in docs]
    mejor = min(estados, key=lambda e: _PRIORIDAD.index(e['estado']))
    if mejor['estado'] == 'OK' and mejor.get('cantidad') is None:
        mejor = dict(mejor, cantidad=max((e.get('cantidad') or 0 for e in estados), default=0) or None)
    return mejor


def alerta(tipo: str, estado: dict, cantidad) -> str | None:
    """Texto de la alerta de la línea, o None si la cantidad está soportada."""
    nombre = 'la orden' if tipo == 'ORDEN' else 'la autorización'
    n = int(cantidad or 1)
    if estado['estado'] == 'EXCEDE':
        return f"Se factura {n} y {nombre} soporta {estado['cantidad']}"
    if estado['estado'] == 'SIN_DOCUMENTO':
        return f"Sin {'orden' if tipo == 'ORDEN' else 'autorización'} cargada en GE"
    if estado['estado'] == 'REVISAR' and n > 1:
        return f"Cantidad {n} sin confirmar en {nombre}: {estado.get('nota', '')[:160]}"
    return None
