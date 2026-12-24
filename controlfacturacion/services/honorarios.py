"""
Auditoría de honorarios médicos: tarifas, cálculo del honorario por línea de Zeus y cruce con Lumier.

Reglas acordadas (2026-11-18):
  - Se audita mes vencido (en noviembre se audita octubre), por fecha del servicio (sis_deta.fecha_servicio).
  - El médico de cada línea es sis_deta.cod_medico (Medicos.codigo).
  - "% del valor de la factura" = porcentaje del valor facturado a la entidad por esa línea (sis_deta.total).
  - Grupo "Sanitas" = contratos SANITAS EVENTO y SANITAS MRC (no Colsanitas ni Medisanitas).
  - Médicos marcados "(HORA)" en el Excel: el valor ya es por CUPS; el término hora no aplica.
  - No entran: aplicación de medicamentos (992990) ni sedación 998701 / 890226.
  - Cuando el radiólogo de Lumier no coincide con el médico de Zeus se genera un hallazgo que se valida a mano.

Reglas 2026-11-21:
  - Monitorización (la tarifa es por hora), potenciales e infiltraciones se pagan por la cantidad facturada.
  - Ecografía doppler: cantidad 1 = tarifa unilateral (64.437); cantidad 2 o más = tarifa BILATERAL del médico.
  - Médicos "(HORA)" en el Excel (Sofy, Sebastián): las consultas se pagan por las horas de su agenda del mes
    (horas × valor de la consulta del Excel); sus demás CUPS (EEG, monitorización...) se pagan por CUPS.
  - Particular de fisiatría: paquetes de Zeus 000006 / 000005 / 000004 = 1 / 2 / 4 extremidades.

Reglas 2026-11-25:
  - El detalle del médico se agrupa por categoría (RX, tomografía, resonancia, ecografía, doppler, PET-CT,
    consultas, bloqueos, estudios del sueño, procedimientos).
  - Dr. Mario Velasco (cod 22): sus bloqueos del contrato MRC se pagan de una bolsa: valor 1 = $6.789.478 /
    puntos de bloqueo MRC del mes DE TODA LA CLÍNICA (todos los médicos, también Ortega; regla 2026-12-21); honorario del paciente = valor 1 × puntos del paciente × 70 %. Sus bloqueos de
    otros contratos siguen con la tarifa normal. El Dr. Ortega NO tiene bolsa: bloqueos a $40.000 por punto.
  - Dr. Rafael Carrasquilla (cod 2): no se le cuentan los CUPS 890426 ni 890202.
"""

import re
import unicodedata
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from difflib import SequenceMatcher

# 879910 (TAC en reconstrucción tridimensional): complemento que SIESA factura junto a la TAC; la nómina nunca lo paga
# (41 casos en octubre 2026 de Fabio, Silvio y María Ligia; regla 2026-12-11)
CUPS_EXCLUIDOS = ('992990', '998701', '890226', '879910')
# CUPS que no se le cuentan a un médico en particular {Medicos.codigo: CUPS}
EXCLUIDOS_POR_MEDICO = {
    2: ('890426', '890202'),          # Rafael Carrasquilla Cárdenas (regla 2026-11-25)
}
# Bloqueos (CUPS base, sin ceros a la izquierda) y médicos que los cobran de una bolsa mensual:
# valor 1 = valor_mes / puntos de bloqueo del mes; honorario = valor 1 × puntos del paciente × porcentaje
CUPS_BLOQUEO = ('53105', '53106', '53111')
BOLSA_BLOQUEOS = {
    # Mario Andrés Velasco Márquez (corregido 2026-12-11: la bolsa es de él, NO del Dr. Ortega, que cobra todos sus
    # bloqueos a $40.000 por punto): solo sus bloqueos del contrato Sanitas MRC; los de otros contratos con su tarifa
    # max_puntos: la nota técnica MRC cubre máximo 67 puntos al mes; si la clínica hace más, el valor se divide en 67
    # (regla 2026-12-22). Con menos puntos se divide por los puntos hechos.
    22: {'valor_mes': 6789478, 'porcentaje': 70, 'contrato': 'MRC', 'max_puntos': 67},
}
# Categorías del detalle del médico, en el orden en que se muestran
CATEGORIAS = ('CONSULTAS', 'RADIOGRAFÍA (RX)', 'RX COLUMNA TOTAL (x3)', 'TOMOGRAFÍA (TAC)', 'RESONANCIA', 'ECOGRAFÍA', 'DOPPLER',
              'MAMOGRAFÍA', 'PET-CT', 'OTRAS IMÁGENES', 'PROCEDIMIENTOS', 'BLOQUEOS', 'ESTUDIOS DEL SUEÑO')
CUPS_SUENO = ('891703', '891704')
# RX de columna total y dinámica: se pagan x3 (la tarifa ya es 3 × la del RX) y van en su propio grupo
CUPS_RX_X3 = ('871060', '871070')
# CUPS de imágenes (RX 87, TAC 879, ecografía 881, doppler 882, resonancia 883, PET 9214): los que lee el
# radiólogo en Lumier
PREFIJOS_IMAGEN = ('87', '88', '9214')
DIAS_TOLERANCIA_LUMIER = 5
# Se pagan por la cantidad facturada aunque la tarifa no diga "cada" (monitorización = por hora)
POR_CANTIDAD = r'MONITORIZ|POTENCIAL|INFILTRAC'
GRUPOS_SUBENCABEZADO = {
    'PARTICULAR': 'PARTICULAR', 'ENTIDADES': 'ENTIDADES', 'OTRAS ENTIDADES': 'ENTIDADES', 'SANITAS': 'SANITAS',
}
# Especialidades de Zeus que no son médicos que cobran honorarios (no se usan al asociar nombres)
_NO_MEDICOS = ('ENFERMERIA', 'GESTION DE GLOSAS', 'SALUD FAMILIAR')


# ── texto ────────────────────────────────────────────────────────────────────

def plano(texto) -> str:
    t = unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode().upper()
    return ' '.join(t.split())


def tokens(texto) -> list[str]:
    return [t for t in re.split(r'[^A-Z0-9]+', plano(texto)) if len(t) >= 2]


def periodo_anterior(hoy: date | None = None) -> str:
    hoy = hoy or date.today()
    primero = hoy.replace(day=1)
    return (primero - timedelta(days=1)).strftime('%Y-%m')


def rango_periodo(periodo: str) -> tuple[date, date]:
    """'2026-10' -> (2026-10-01, 2026-11-01) [inicio, fin)."""
    anio, mes = (int(x) for x in periodo.split('-'))
    inicio = date(anio, mes, 1)
    fin = date(anio + (mes == 12), mes % 12 + 1, 1)
    return inicio, fin


# ── CUPS ─────────────────────────────────────────────────────────────────────

def norm_cups(cups) -> str:
    """'053105-10' -> '53105-10'; 891402 -> '891402'. Sin ceros a la izquierda en el código base."""
    c = str(cups or '').strip().upper()
    if re.fullmatch(r'\d+\.0', c):
        c = c[:-2]
    base, _, sufijo = c.partition('-')
    base = base.lstrip('0') or '0'
    return f"{base}-{sufijo}" if sufijo else base


def cups_base(cups) -> str:
    return norm_cups(cups).partition('-')[0]


def excluido(cod_servicio) -> bool:
    return cups_base(cod_servicio) in {norm_cups(c) for c in CUPS_EXCLUIDOS}


# Códigos internos de Zeus para RX comparativas y su CUPS en Lumier / en la factura (caso 32088: 1005927-3 en Zeus,
# 873412 en Lumier y en la factura FES26202)
CUPS_INTERNOS_IMAGEN = {
    '1005927-3': '873412',   # RX de cadera comparativa
    '1005927-4': '873422',   # RX de rodillas comparativas posición vertical
    '1005927-2': '873303',   # RX comparativa de pies con apoyo
    '1005927': '873123',     # RX comparativas de extremidades superiores
    '1005927-5': '873443',   # RX comparativas de extremidades inferiores
}


def cups_lumier(cod_servicio) -> str:
    """CUPS base con el que el examen está en Lumier (los códigos internos de Zeus se traducen)."""
    return CUPS_INTERNOS_IMAGEN.get(norm_cups(cod_servicio)) or cups_base(cod_servicio)


def es_imagen(cod_servicio) -> bool:
    return (str(cups_lumier(cod_servicio)).startswith(PREFIJOS_IMAGEN)
            or cups_base(cod_servicio) == '1005927')   # cualquier RX comparativa interna


def es_sueno(cod_servicio) -> bool:
    return cups_base(cod_servicio) in CUPS_SUENO


def excluido_medico(cod_servicio, cod_medico) -> bool:
    """CUPS que no se le cuentan a ese médico (EXCLUIDOS_POR_MEDICO)."""
    return cups_base(cod_servicio) in {norm_cups(c) for c in EXCLUIDOS_POR_MEDICO.get(cod_medico, ())}


# Especialidades que leen imágenes (radiología, imágenes diagnósticas, ecografías de ginecología, PET de medicina
# nuclear). Un examen de imágenes a nombre de otra especialidad (ej. RX a un fisiatra) es un error de la admisión
# en SIESA y no se le cuenta a ese médico (regla 2026-11-30)
ESPECIALIDADES_IMAGEN = r'RADIOLOG|IMAGENES|GINECOLOG|NUCLEAR'
CATEGORIAS_IMAGEN = ('RADIOGRAFÍA (RX)', 'RX COLUMNA TOTAL (x3)', 'TOMOGRAFÍA (TAC)', 'RESONANCIA', 'ECOGRAFÍA', 'DOPPLER', 'MAMOGRAFÍA',
                     'PET-CT', 'OTRAS IMÁGENES')


def imagen_fuera_de_especialidad(cod_servicio, descripcion, especialidad) -> bool:
    """Examen de imágenes registrado a un médico cuya especialidad no lee imágenes (sin especialidad: no se juzga)."""
    esp = plano(especialidad)
    if not esp or re.search(ESPECIALIDADES_IMAGEN, esp):
        return False
    return categoria(cod_servicio, descripcion) in CATEGORIAS_IMAGEN


def sedacion_fuera_de_especialidad(cod_servicio, descripcion, especialidad) -> bool:
    """
    Sedación (998702) registrada a un médico que no es anestesiólogo (ej. al radiólogo de la resonancia): error de la
    admisión en SIESA, no se le cuenta a ese médico (regla 2026-12-01). Sin especialidad: no se juzga.
    """
    esp = plano(especialidad)
    if not esp or 'ANESTESI' in esp:
        return False
    return cups_base(cod_servicio) == '998702' or bool(re.search(r'SEDACION', plano(descripcion)))


# Líneas cuyo médico no firma el RESULTADO de la admisión (la sedación la hace el anestesiólogo y el resultado lo
# firma quien hizo el estudio): no se validan contra el médico del resultado
CUPS_SIN_VALIDAR_RESULTADO = ('998702',)
NO_VALIDA_RESULTADO = r'SEDACION|ANESTESI'


def valida_medico_resultado(cod_servicio, descripcion='', especialidad='') -> bool:
    """
    True si el médico de la línea debe ser el que firma el RESULTADO de la admisión. No aplica a enfermería ni a
    otros profesionales que no son médicos (infusiones 992990 de la jefe de enfermería: ella misma firma), ni a las
    IMÁGENES: el radiólogo que se paga es el que leyó en Lumier (regla 2026-11-23); el informe trae además "Atendido
    por" (quien atendió al paciente, no el radiólogo) y la lectura lo tomaba como médico (caso 37985, 2026-12-02).
    """
    if any(n in plano(especialidad) for n in _NO_MEDICOS):
        return False
    if es_imagen(cod_servicio):
        return False
    if cups_base(cod_servicio) in CUPS_SIN_VALIDAR_RESULTADO:
        return False
    return not re.search(NO_VALIDA_RESULTADO, plano(descripcion))


def es_bloqueo(cod_servicio) -> bool:
    return cups_base(cod_servicio) in CUPS_BLOQUEO


def categoria(cod_servicio, descripcion: str = '') -> str:
    """
    Categoría de la línea para agrupar el detalle del médico (ver CATEGORIAS). Si el CUPS no lo dice (códigos
    internos como 1005927-3 'RADIOGRAFÍA DE CADERA COMPARATIVA'), se decide por la descripción.
    """
    por_cups = _categoria_cups(cod_servicio)
    if por_cups != 'PROCEDIMIENTOS':
        return por_cups
    d = plano(descripcion)
    for patron, cat in ((r'RESONANCIA', 'RESONANCIA'), (r'TOMOGRAF', 'TOMOGRAFÍA (TAC)'), (r'DOPPLER', 'DOPPLER'),
                        (r'ECOGRAF', 'ECOGRAFÍA'), (r'MAMOGRAF', 'MAMOGRAFÍA'), (r'RADIOGRAF', 'RADIOGRAFÍA (RX)'),
                        (r'POLISOMNOGRA', 'ESTUDIOS DEL SUEÑO')):
        if re.search(patron, d):
            return cat
    return 'PROCEDIMIENTOS'


def _categoria_cups(cod_servicio) -> str:
    if str(cod_servicio).upper() == 'AGENDA':
        return 'CONSULTAS'
    b = str(cups_base(cod_servicio))
    if b.startswith(('8902', '8903')):
        return 'CONSULTAS'
    if b in CUPS_BLOQUEO:
        return 'BLOQUEOS'
    if b in CUPS_SUENO:
        return 'ESTUDIOS DEL SUEÑO'
    if b.startswith('9214'):
        return 'PET-CT'
    if b.startswith('883'):
        return 'RESONANCIA'
    if b.startswith('879'):
        return 'TOMOGRAFÍA (TAC)'
    if b.startswith('882'):
        return 'DOPPLER'
    if b.startswith('881'):
        return 'ECOGRAFÍA'
    if b.startswith('8768'):
        return 'MAMOGRAFÍA'
    if b in CUPS_RX_X3:
        return 'RX COLUMNA TOTAL (x3)'
    if b.startswith('87'):
        return 'RADIOGRAFÍA (RX)'
    if b.startswith('88'):
        return 'OTRAS IMÁGENES'
    return 'PROCEDIMIENTOS'


def en_bolsa_bloqueos(cod_medico, cod_servicio, contrato) -> bool:
    """True si la línea es un bloqueo que ese médico cobra de su bolsa (BOLSA_BLOQUEOS, solo su contrato)."""
    bolsa = BOLSA_BLOQUEOS.get(cod_medico)
    return bool(bolsa) and es_bloqueo(cod_servicio) and bolsa.get('contrato', '') in plano(contrato)


def puntos_de_bloqueo(cod_servicio, descripcion, cantidad) -> float:
    """
    Puntos de un bloqueo. Los trae el CUPS (053105-10) o la descripción ("... 10 PUNTOS"); admisiones registran
    a veces cantidad 1 para un bloqueo de 10 puntos (dic 2026), y tomar la cantidad facturada subía el valor de la
    bolsa MRC. Se toma el mayor entre los puntos del CUPS/descripción y la cantidad facturada.
    """
    cantidad = float(cantidad or 1)
    if not es_bloqueo(cod_servicio):
        return cantidad
    m = re.search(r'(\d+)\s*PUNTOS?\b', plano(descripcion)) or re.search(r'-(\d+)$', str(cod_servicio or '').strip())
    return max(cantidad, float(m.group(1))) if m else cantidad


def puntos_bolsa_clinica(lineas) -> dict:
    """
    {cod_medico con bolsa: puntos de bloqueo del mes de TODA la clínica en el contrato de su bolsa}. El valor del
    punto se reparte entre todos los bloqueos MRC del mes, de cualquier médico (regla 2026-12-21).
    """
    puntos = {}
    for cod, bolsa in BOLSA_BLOQUEOS.items():
        contrato = bolsa.get('contrato', '')
        puntos[cod] = sum(puntos_de_bloqueo(l['cod_servicio'], l.get('descripcion', ''), l.get('cantidad')) for l in lineas
                          if es_bloqueo(l['cod_servicio']) and contrato in plano(l.get('contrato', '')))
    return puntos


def honorario_bolsa_bloqueo(cod_medico, puntos_paciente, puntos_mes) -> tuple[Decimal, str] | None:
    """
    Bloqueo pagado de la bolsa del médico (BOLSA_BLOQUEOS): (honorario, texto de la tarifa), o None si el médico
    no cobra así. valor 1 = valor_mes / puntos del mes; honorario = valor 1 × puntos del paciente × porcentaje.
    """
    bolsa = BOLSA_BLOQUEOS.get(cod_medico)
    if not bolsa or not puntos_mes:
        return None
    divisor = min(float(puntos_mes), bolsa['max_puntos']) if bolsa.get('max_puntos') else float(puntos_mes)
    valor_1 = Decimal(bolsa['valor_mes']) / Decimal(str(divisor))
    honorario = _redondear(valor_1 * Decimal(str(puntos_paciente)) * Decimal(bolsa['porcentaje']) / 100)
    miles = lambda v: f"{int(_redondear(Decimal(v))):,}".replace(',', '.')
    tope = f" (máximo {divisor:g})" if divisor < float(puntos_mes) else ''
    texto = (f"Bolsa {bolsa.get('contrato', '')} ${miles(bolsa['valor_mes'])} / {float(puntos_mes):g} puntos de la clínica en el mes{tope} = ${miles(valor_1)} "
             f"por punto × {bolsa['porcentaje']} %")
    return honorario, texto


# ── contrato → grupo de tarifa ───────────────────────────────────────────────

def grupo_contrato(contrato: str) -> str:
    c = plano(contrato)
    if 'PARTICULAR' in c:
        return 'PARTICULAR'
    if re.search(r'(^|[^A-Z])SANITAS (EVENTO|MRC)', c):
        return 'SANITAS'
    return 'ENTIDADES'


# Orden en que se busca la tarifa según el grupo de la línea (la última opción genera alerta)
_PREFERENCIA = {
    'SANITAS':    ['SANITAS', 'ENTIDADES', 'TODOS'],
    'ENTIDADES':  ['ENTIDADES', 'TODOS'],
    'PARTICULAR': ['PARTICULAR', 'TODOS', 'ENTIDADES'],
}


# ── médicos ──────────────────────────────────────────────────────────────────

def _palabra_igual(a: str, b: str, aproximado: bool = False) -> bool:
    if a == b:
        return True
    return aproximado and len(a) >= 5 and len(b) >= 5 and SequenceMatcher(None, a, b).ratio() >= 0.8


def _contenido(cortos: list[str], largos: list[str], aproximado: bool = False) -> bool:
    disponibles = list(largos)
    for t in cortos:
        igual = next((d for d in disponibles if _palabra_igual(t, d, aproximado)), None)
        if igual is None:
            return False
        disponibles.remove(igual)
    return True


def asociar_medico(nombre: str, medicos: list[dict], activos: set | None = None) -> int | None:
    """
    Código de Zeus del médico a partir de un nombre parcial ('PAOLA', 'JHON EDISON MOSQUERA',
    'NAVARRO GUTIERREZ PAOLA ANDREA'). Todas las palabras del nombre más corto deben estar en el otro.
    Si hay varios candidatos se prefiere el que tiene producción (activos); si sigue empatado, None.
    """
    nombre = re.sub(r'\(.*?\)', ' ', str(nombre or ''))
    buscadas = tokens(nombre)
    if not buscadas:
        return None
    candidatos = []
    # Primero palabras exactas; si nadie coincide, se toleran errores de digitación (EDISON/EDINSON),
    # solo con nombres de dos o más palabras (MAIRA y MARIA se parecen pero son personas distintas)
    for aproximado in (False, True):
        if aproximado and (candidatos or len(buscadas) < 2):
            break
        for m in medicos:
            if any(n in plano(m.get('especialidad')) for n in _NO_MEDICOS):
                continue
            propias = tokens(m.get('nombre'))
            cortos, largos = (buscadas, propias) if len(buscadas) <= len(propias) else (propias, buscadas)
            if cortos and _contenido(cortos, largos, aproximado):
                candidatos.append(int(m['codigo']))
    if len(candidatos) > 1 and activos:
        con_produccion = [c for c in candidatos if c in activos]
        if con_produccion:
            candidatos = con_produccion
    return candidatos[0] if len(candidatos) == 1 else None


# ── importación del Excel de tarifas ─────────────────────────────────────────

def _numero(valor) -> Decimal | None:
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float, Decimal)):
        return Decimal(str(valor))
    t = str(valor).replace('$', '').strip()
    if re.fullmatch(r'\d{1,3}(\.\d{3})+', t):          # 40.000
        return Decimal(t.replace('.', ''))
    if re.fullmatch(r'\d{1,3}(,\d{3})+(\.\d+)?', t):   # 40,000
        return Decimal(t.replace(',', ''))
    if re.fullmatch(r'\d+(\.\d+)?', t):
        return Decimal(t)
    return None


def interpretar_valor(valor) -> dict | None:
    """Celda de tarifa -> {'tipo', 'valor', 'porcentaje', 'max_puntos'} o None si está vacía/no se entiende."""
    if valor is None or str(valor).strip() in ('', '-'):
        return None
    n = _numero(valor)
    if n is not None:
        return {'tipo': 'FIJO', 'valor': n} if n > 0 else None
    t = plano(valor)
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*%', t)
    if m:
        return {'tipo': 'PORCENTAJE', 'porcentaje': Decimal(m.group(1).replace(',', '.'))}
    if 'PUNTO' in t:
        maximo = re.search(r'MAX\.?\s*(\d+)\s*PUNTO', t)
        resto = t[maximo.end():] if maximo else t
        cifra = re.search(r'\d{1,3}(?:[.,]\d{3})+|\d{4,}', resto)
        if cifra:
            return {'tipo': 'POR_PUNTO', 'valor': _numero(cifra.group(0)),
                    'max_puntos': int(maximo.group(1)) if maximo else None}
    return None


def _por_unidad(descripcion: str, tipo: str) -> bool:
    """La cantidad de la línea multiplica el valor: cada nervio, cada extremidad, por punto."""
    return tipo == 'POR_PUNTO' or bool(re.search(r'\bCADA\b|POR NERVIO|POR PUNTO|X PUNTO', plano(descripcion)))


def leer_excel_tarifas(archivo, medicos: list[dict], activos: set | None = None) -> tuple[list[dict], list[str]]:
    """
    Lee 'Cups Neuro - Honorarios médicos.xlsx'. Devuelve (tarifas, avisos).
    Hoja: fila 1 = CUPS | COD SOAT | DESCRIPCION | médico... ; fila 2 opcional con Particular / Entidades /
    Otras entidades / Sanitas (el médico ocupa dos columnas). Filas "N PROCEDIMIENTO(S)" sin CUPS = escalas.
    """
    import openpyxl
    wb = openpyxl.load_workbook(archivo, data_only=True)
    tarifas, avisos = [], []
    asociados: dict[str, int | None] = {}

    for ws in wb.worksheets:
        filas = [list(r) for r in ws.iter_rows(values_only=True)]
        if not filas:
            continue
        encabezado = filas[0]
        sub = filas[1] if len(filas) > 1 else []
        hay_sub = bool(sub) and not sub[0] and any(plano(c) in GRUPOS_SUBENCABEZADO for c in sub if c)
        # Columnas de médicos: desde la 4ª (después de CUPS, COD SOAT, DESCRIPCION)
        columnas, actual = [], None
        for i in range(3, len(encabezado)):
            nombre = encabezado[i]
            if nombre and str(nombre).strip():
                actual = str(nombre).strip()
            elif not hay_sub:
                actual = None
            grupo = GRUPOS_SUBENCABEZADO.get(plano(sub[i]) if hay_sub and i < len(sub) and sub[i] else '', 'TODOS')
            if actual and plano(actual) != 'PARTICULAR':
                columnas.append((i, actual, grupo))
        inicio = 2 if hay_sub else 1
        ultima_por_columna: dict[int, dict] = {}
        for fila in filas[inicio:]:
            cups, descripcion = fila[0] if fila else None, (fila[2] if len(fila) > 2 else None)
            escala = re.match(r'^\s*(\d+)\s+PROCEDIMIENTO', plano(descripcion)) if not cups else None
            if escala:
                for i, _, _ in columnas:
                    n = _numero(fila[i]) if i < len(fila) else None
                    previa = ultima_por_columna.get(i)
                    if n and previa is not None:
                        previa.setdefault('_escalas', {})[int(escala.group(1))] = n
                continue
            if cups is None or not str(cups).strip():
                continue
            for i, nombre, grupo in columnas:
                celda = fila[i] if i < len(fila) else None
                base = {
                    'area': ws.title.strip(), 'encabezado': nombre, 'cups': norm_cups(cups),
                    'descripcion': str(descripcion or '').strip()[:255], 'grupo': grupo,
                    'texto_original': str(celda if celda is not None else '')[:120],
                    'solo_contrato': 'IPS CONSULTORIO' if 'IPS CONSULTORIO' in plano(nombre) else '',
                }
                interpretado = interpretar_valor(celda)
                if interpretado is None:
                    if celda is not None and str(celda).strip() not in ('', '-'):
                        avisos.append(f"{ws.title} · {nombre} · CUPS {cups}: no se entiende el valor '{celda}'")
                    # Puede ser la fila base de un escalonado (anestesia): las escalas vienen debajo
                    ultima_por_columna[i] = dict(base, tipo='ESCALONADO')
                    continue
                t = dict(base, **interpretado)
                t['por_unidad'] = _por_unidad(t['descripcion'], t['tipo'])
                tarifas.append(t)
                ultima_por_columna[i] = t
        # Escalonados: filas base sin valor que recibieron escalas
        for t in ultima_por_columna.values():
            if t.get('_escalas') and t['tipo'] == 'ESCALONADO' and t not in tarifas:
                tarifas.append(t)

    for t in tarifas:
        t.setdefault('por_unidad', False)
        escalas = t.pop('_escalas', None)
        if escalas:
            t['tipo'] = 'ESCALONADO'
            t['escalas'] = ','.join(str(int(escalas[k])) for k in sorted(escalas))
        nombre = t['encabezado']
        if nombre not in asociados:
            asociados[nombre] = asociar_medico(nombre, medicos, activos)
            if asociados[nombre] is None:
                avisos.append(f"Médico '{nombre}' ({t['area']}): no se pudo asociar con Zeus; asígnelo en Tarifas")
        t['cod_medico'] = asociados[nombre]
        t['medico'] = next((' '.join(str(m['nombre']).split()) for m in medicos
                            if t['cod_medico'] is not None and int(m['codigo']) == t['cod_medico']), nombre)
    # Duplicados (mismo médico, CUPS y grupo con valores distintos): se avisan para revisarlos
    vistos = {}
    for t in tarifas:
        clave = (t['encabezado'], t['cups'], t['grupo'])
        if clave in vistos and vistos[clave] != t.get('valor'):
            avisos.append(f"{t['area']} · {t['encabezado']} · CUPS {t['cups']}: aparece dos veces "
                          f"({vistos[clave]} y {t.get('valor')})")
        vistos.setdefault(clave, t.get('valor'))
    return tarifas, avisos


# ── cálculo del honorario ────────────────────────────────────────────────────

def _redondear(v: Decimal) -> Decimal:
    return v.quantize(Decimal('1'), rounding=ROUND_HALF_UP)


def es_bilateral(t) -> bool:
    return 'BILATERAL' in plano(getattr(t, 'descripcion', ''))


def es_doppler(t) -> bool:
    return 'DOPPLER' in plano(getattr(t, 'descripcion', ''))


# Imágenes que se pagan por la cantidad facturada: RX y TAC (87...), ecografía (881...) y resonancia (883...); el doppler no (la cantidad
# elige uni/bilateral). PET sigue por estudio
PREFIJOS_IMAGEN_POR_CANTIDAD = ('87', '881', '883')


def es_imagen_por_cantidad(t, descripcion: str = '') -> bool:
    # RX de columna total/dinámica (871060/871070): la tarifa ya es ×3 y SIESA las admisiona con cantidad 3 (las
    # proyecciones): se paga una vez la tarifa (caso estudio 40609, 2026-12-24)
    if es_doppler(t) or cups_lumier(getattr(t, 'cups', '') or '') in CUPS_RX_X3:
        return False
    return cups_lumier(getattr(t, 'cups', '') or '').startswith(PREFIJOS_IMAGEN_POR_CANTIDAD) or 'ECOGRAF' in plano(
        f"{descripcion} {getattr(t, 'descripcion', '')}")


def es_tarifa_hora(t) -> bool:
    """Tarifa de un médico pagado por horas de agenda (encabezado 'SOFY (HORA)' en el Excel)."""
    return '(HORA)' in plano(getattr(t, 'encabezado', ''))


def elegir_tarifa(tarifas_medico: list, cod_servicio: str, contrato: str,
                  cantidad=1) -> tuple[object | None, list[str]]:
    """Tarifa aplicable a la línea entre las del médico. Devuelve (tarifa, alertas)."""
    alertas = []
    exacto, base = norm_cups(cod_servicio), cups_base(cod_servicio)
    candidatas = [t for t in tarifas_medico if norm_cups(t.cups) == exacto]
    if not candidatas:
        candidatas = [t for t in tarifas_medico if norm_cups(t.cups) == base]
    if not candidatas:
        # Tarifa con sufijo y línea sin él (891402-1 en el Excel, 891402 en Zeus)
        candidatas = [t for t in tarifas_medico if cups_base(t.cups) == base]
    if not candidatas:
        return None, ['Sin tarifa para este CUPS']
    if any(es_doppler(t) for t in candidatas):
        # Doppler: cantidad 1 = unilateral, 2 o más = bilateral (el Excel trae las dos filas por CUPS, o solo una:
        # entonces se toma la del mismo tipo de otro doppler del médico)
        bilateral = float(cantidad or 1) >= 2
        propias = [t for t in candidatas if es_bilateral(t) == bilateral]
        if not propias:
            # Otro doppler de miembros (8823xx) del mismo tipo: todos valen igual (64.437 / bilateral)
            propias = [t for t in tarifas_medico if es_doppler(t) and es_bilateral(t) == bilateral
                       and cups_base(t.cups)[:4] == base[:4] and 'MIEMBRO' in plano(t.descripcion)]
        if propias:
            candidatas = propias
    contrato_plano = plano(contrato)
    permitidas = [t for t in candidatas if not t.solo_contrato or plano(t.solo_contrato) in contrato_plano]
    if not permitidas:
        return None, [f"Tarifa solo para {candidatas[0].solo_contrato}"]
    grupo = grupo_contrato(contrato)
    orden = _PREFERENCIA[grupo]
    for posicion, g in enumerate(orden):
        del_grupo = [t for t in permitidas if t.grupo == g]
        if del_grupo:
            if grupo == 'PARTICULAR' and g == 'ENTIDADES':
                alertas.append('Sin tarifa particular: se usó la de entidades')
            valores = {(t.tipo, t.valor, t.porcentaje) for t in del_grupo}
            if len(valores) > 1:
                alertas.append('Tarifa duplicada con valores distintos: ' + ' / '.join(
                    str(int(t.valor)) if t.valor is not None else f"{t.porcentaje}%" for t in del_grupo))
            return del_grupo[0], alertas
    return None, [f"Sin tarifa para el grupo {grupo.lower()}"]


# Neuroconducción (891509) que se paga POR EXTREMIDAD y no por nervio: SIESA factura los nervios (4 por extremidad:
# 891509-8 x8 = 2 extremidades) y el médico cobra una neuroconducción por extremidad, como la EMG. Dr. Willington
# Chona (cod 19), confirmado por el usuario 2026-12-07 (sus facturas FE114/FE115 de octubre: 380 EMG y 380 VCN).
NEURO_POR_EXTREMIDAD = {19}
NERVIOS_POR_EXTREMIDAD = 4


def cantidad_a_pagar(cod_medico, cod_servicio, cantidad, descripcion: str = '') -> float:
    """Cantidad sobre la que se paga el honorario (la de SIESA, salvo neuroconducción por extremidad y puntos de bloqueo)."""
    import math
    cantidad = float(cantidad or 1)
    if es_bloqueo(cod_servicio):
        return puntos_de_bloqueo(cod_servicio, descripcion, cantidad)
    if cups_base(cod_servicio) == '891509' and cod_medico in NEURO_POR_EXTREMIDAD:
        return float(max(1, math.ceil(cantidad / NERVIOS_POR_EXTREMIDAD)))
    return cantidad


def paga_por_cantidad(tarifa, descripcion: str = '') -> bool:
    """
    True si el honorario de la línea depende de la cantidad (como en calcular_honorario): por punto, por unidad,
    monitorización / potenciales / infiltraciones (no particular) y doppler (la cantidad elige uni/bilateral).
    """
    if tarifa.tipo in ('PORCENTAJE', 'ESCALONADO'):
        return False
    if tarifa.tipo == 'POR_PUNTO' or tarifa.por_unidad or es_doppler(tarifa) or es_imagen_por_cantidad(tarifa, descripcion):
        return True
    texto = plano(f"{descripcion} {getattr(tarifa, 'descripcion', '')}")
    return bool(re.search(POR_CANTIDAD, texto)) and getattr(tarifa, 'grupo', '') != 'PARTICULAR'


def calcular_honorario(tarifa, cantidad, valor_facturado, procedimientos_admision: int = 1,
                       descripcion: str = '') -> tuple[Decimal, list[str]]:
    """Honorario de una línea con su tarifa. Devuelve (valor, alertas)."""
    alertas = []
    cantidad = Decimal(str(cantidad or 1))
    if tarifa.tipo == 'PORCENTAJE':
        total = Decimal(str(valor_facturado or 0))
        if total <= 0:
            alertas.append('Línea sin valor facturado: el porcentaje da 0')
        return _redondear(total * Decimal(str(tarifa.porcentaje)) / 100), alertas
    if tarifa.tipo == 'ESCALONADO':
        escalas = [Decimal(x) for x in (tarifa.escalas or '').split(',') if x.strip()]
        if not escalas:
            return Decimal(0), ['Tarifa escalonada sin valores']
        n = min(max(procedimientos_admision, 1), len(escalas))
        alertas.append(f"{procedimientos_admision} procedimiento(s) en la admisión")
        return escalas[n - 1], alertas
    valor = Decimal(str(tarifa.valor or 0))
    if tarifa.tipo == 'POR_PUNTO':
        puntos = cantidad
        if tarifa.max_puntos and puntos > tarifa.max_puntos:
            alertas.append(f"{int(puntos)} puntos: se pagan máximo {tarifa.max_puntos}")
            puntos = Decimal(tarifa.max_puntos)
        return _redondear(valor * puntos), alertas
    if tarifa.por_unidad:
        return _redondear(valor * cantidad), alertas
    texto = plano(f"{descripcion} {getattr(tarifa, 'descripcion', '')}")
    # Monitorización (por hora), potenciales e infiltraciones: por cantidad. En particular la tarifa es por estudio.
    if re.search(POR_CANTIDAD, texto) and getattr(tarifa, 'grupo', '') != 'PARTICULAR':
        return _redondear(valor * cantidad), alertas
    if es_doppler(tarifa):
        return _redondear(valor), alertas   # la cantidad ya eligió la tarifa unilateral o bilateral
    if es_imagen_por_cantidad(tarifa, descripcion):
        return _redondear(valor * cantidad), alertas
    if cups_lumier(getattr(tarifa, 'cups', '') or '') in CUPS_RX_X3 and cantidad <= 3:
        return _redondear(valor), alertas   # las 3 proyecciones ya están en la tarifa
    if cantidad > 1:
        alertas.append(f"Cantidad {int(cantidad)}: la tarifa es por estudio, verificar")
    return _redondear(valor), alertas


# ── Lumier ───────────────────────────────────────────────────────────────────

def leer_lumier(archivo) -> list[dict]:
    """
    Informe de Lumier (.xlsx). Viene en una sola columna con los campos separados por '|'
    (o en columnas normales). Devuelve filas con fecha, documento, paciente, cups, examen, cantidad,
    contrato, estado, profesional, profesional_doc, id_cita.
    """
    import openpyxl
    wb = openpyxl.load_workbook(archivo, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    encabezado, salida = None, []
    for fila in ws.iter_rows(values_only=True):
        celdas = [c for c in fila]
        no_vacias = [c for c in celdas if c not in (None, '')]
        if not no_vacias:
            continue
        if len(no_vacias) == 1 and '|' in str(no_vacias[0]):
            valores = [v.strip() for v in str(no_vacias[0]).split('|')]
        else:
            valores = ['' if c is None else c for c in celdas]
        if encabezado is None:
            encabezado = [plano(v) for v in valores]
            continue
        d = dict(zip(encabezado, valores))
        fecha = d.get('FECHA CITA')
        if isinstance(fecha, datetime):
            fecha = fecha.date()
        elif fecha:
            try:
                fecha = datetime.strptime(str(fecha)[:10], '%Y-%m-%d').date()
            except ValueError:
                fecha = None
        if not fecha or not d.get('CODIGO EXAMEN'):
            continue
        profesional = str(d.get('PROFESIONAL') or '').strip()
        doc_prof, _, nombre_prof = profesional.partition(' - ')
        if not nombre_prof:
            doc_prof, nombre_prof = '', profesional
        try:
            cantidad = int(float(d.get('# ESTUDIOS') or 1))
        except ValueError:
            cantidad = 1
        salida.append({
            'fecha': fecha,
            'documento': re.sub(r'\D', '', str(d.get('ID PACIENTE') or '')),
            'paciente': ' '.join(str(d.get('PACIENTE') or '').split())[:200],
            'cups': norm_cups(d.get('CODIGO EXAMEN')),
            'examen': str(d.get('EXAMEN') or '')[:255],
            'cantidad': cantidad,
            'contrato': str(d.get('CONTRATO') or '')[:255],
            'estado': str(d.get('ESTADO ESTUDIO') or '')[:60],
            'profesional': ' '.join(nombre_prof.split())[:200],
            'profesional_doc': re.sub(r'\D', '', doc_prof)[:30],
            'id_cita': str(d.get('ID CITA EXAMEN') or '')[:40],
        })
    return salida


def cruzar_lumier(lineas_imagen: list[dict], estudios: list) -> tuple[dict, dict, list]:
    """
    Empareja líneas de imágenes de Zeus con estudios de Lumier por documento del paciente + CUPS base + fecha
    (±DIAS_TOLERANCIA_LUMIER). Una línea con cantidad N puede corresponder a N filas de Lumier.
    Segunda pasada: mismo paciente y fecha pero otro CUPS (posible error de CUPS en uno de los dos sistemas).
    Devuelve ({sis_deta_id: [estudios]}, {sis_deta_id: [estudios con otro CUPS]}, estudios_sin_pareja).
    """
    def cerca(e, linea):
        return linea['fecha'] and abs((e.fecha - linea['fecha']).days) <= DIAS_TOLERANCIA_LUMIER

    por_clave: dict[tuple, list] = {}
    for e in estudios:
        por_clave.setdefault((e.documento, cups_base(e.cups)), []).append(e)
    usados, pareja = set(), {}
    ordenadas = sorted(lineas_imagen, key=lambda l: l['fecha'] or date.min)
    for linea in ordenadas:
        opciones = sorted((e for e in por_clave.get((linea['documento'], cups_lumier(linea['cod_servicio'])), [])
                           if e.pk not in usados and cerca(e, linea)),
                          key=lambda e: abs((e.fecha - linea['fecha']).days))
        cupo = max(int(linea.get('cantidad') or 1), 1)
        elegidos = opciones[:cupo]
        if elegidos:
            usados.update(e.pk for e in elegidos)
            pareja[linea['sis_deta_id']] = elegidos

    por_documento: dict[str, list] = {}
    for e in estudios:
        if e.pk not in usados:
            por_documento.setdefault(e.documento, []).append(e)
    otro_cups = {}
    for linea in ordenadas:
        if linea['sis_deta_id'] in pareja:
            continue
        opciones = [e for e in por_documento.get(linea['documento'], [])
                    if e.pk not in usados and cerca(e, linea)]
        if opciones:
            elegido = min(opciones, key=lambda e: abs((e.fecha - linea['fecha']).days))
            usados.add(elegido.pk)
            otro_cups[linea['sis_deta_id']] = [elegido]
    sin_pareja = [e for e in estudios if e.pk not in usados]
    return pareja, otro_cups, sin_pareja


# ── agenda (médicos pagados por hora) ────────────────────────────────────────

def horas_agenda(bloques: list[dict]) -> list[dict]:
    """
    Bloques de agenda de Zeus [{'dia', 'inicio' ('07:30'), 'fin' (hora del último cupo), 'intervalo' (min),
    'cupos'}] → días [{'dia', 'horas', 'bloques': [{'inicio', 'fin', 'horas'}]}]. Las horas de un bloque son
    cupos × intervalo (de 07:30 a 12:00 con cupos de 30 min = 10 cupos = 5 h, hasta las 12:30).
    """
    dias: dict = {}
    for b in sorted(bloques, key=lambda x: (x['dia'], x['inicio'])):
        horas = Decimal(int(b['cupos']) * int(b['intervalo'] or 0)) / 60
        h_fin, m_fin = (int(x) for x in b['fin'].split(':'))
        total_min = h_fin * 60 + m_fin + int(b['intervalo'] or 0)
        fin = f"{total_min // 60:02d}:{total_min % 60:02d}"
        d = dias.setdefault(b['dia'], {'dia': b['dia'], 'horas': Decimal(0), 'bloques': []})
        d['horas'] += horas
        d['bloques'].append({'inicio': b['inicio'], 'fin': fin, 'horas': horas})
    return [dias[k] for k in sorted(dias)]


def id_agenda(dia: date, cod_medico: int) -> int:
    """Identificador (negativo, para no chocar con sis_deta.id) de la línea de agenda de un médico en un día."""
    return -((dia - date(2020, 1, 1)).days * 10000 + int(cod_medico))


def honorario_final(calculado, estado: str, valor_ajustado=None, valor_glosa=None) -> Decimal:
    """
    Lo que se paga de la línea: el calculado (o el ajustado); con GLOSA se descuenta el valor glosado, y si la
    glosa no dice valor se glosa todo.
    """
    base = Decimal(str(valor_ajustado)) if valor_ajustado is not None else Decimal(str(calculado or 0))
    if estado != 'GLOSA':
        return base
    if valor_glosa is None:
        return Decimal(0)
    return max(base - Decimal(str(valor_glosa)), Decimal(0))
