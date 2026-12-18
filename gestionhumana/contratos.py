"""
Contratos laborales y vencimientos desde Nomina_Neuro (Zeus Nómina). Solo lectura.

Reglas (tomadas del proyecto de TH y validadas en la base el 2026-12-16):
- Contrato activo: Inactivo = 0 y IndRetirado = 0.
- Solo vencen los tipos con Nm_TiposContrato.IndVencimiento = 1 ("Definido"). Los indefinidos
  también pueden tener FechaVencimiento grabada, por eso no se mira la fecha sin ese filtro.
- Nm_ContratoProrroga está vacía: cuando el contrato se renueva nadie actualiza la fecha en Zeus.
  Si la fecha ya pasó pero el contrato recibió nómina después (Nm_PagosNomina), el contrato
  siguió y se aplica la prórroga automática del término fijo (art. 46 CST): se renueva por el
  mismo término; si es menor a un año, tras tres prórrogas iguales se renueva por un año.
  Se muestra el vencimiento proyectado y se marca "prórroga sin registrar en Zeus".
- Fecha ya pasada y sin nómina posterior = vencido.
- Inicio y vencimiento el mismo día = fecha mal grabada en Zeus (no se puede proyectar).
- No se expone el salario.
- La base está en compatibilidad SQL 2008: nada de TRY_CAST, STRING_AGG, IIF, CONCAT.
"""
from datetime import date, datetime, timedelta

from django.db import connections
from rest_framework.response import Response
from rest_framework.views import APIView

from gestionhumana.permisos import EsGestionHumana

CRITICO = 'critico'          # vence en 0..30 días
PROXIMO = 'proximo'          # vence en 31..ventana días
VENCIDO = 'vencido'          # fecha ya pasó y sigue activo
VIGENTE = 'vigente'
INDEFINIDO = 'indefinido'
SIN_FECHA = 'sin_fecha'
REVISAR_FECHA = 'revisar_fecha'  # inicio y vencimiento iguales: dato mal grabado en Zeus

SQL_CONTRATOS = """
SELECT
    c.IDEN,
    LTRIM(RTRIM(ISNULL(c.Codigo, ''))),
    ISNULL(LTRIM(RTRIM(e.Identificacion)), ''),
    ISNULL(NULLIF(LTRIM(RTRIM(e.Nombres)), ''),
           LTRIM(RTRIM(ISNULL(e.Nombre1, '') + ' ' + ISNULL(e.Nombre2, '') + ' '
                       + ISNULL(e.Apellido1, '') + ' ' + ISNULL(e.Apellido2, '')))),
    ISNULL(LTRIM(RTRIM(e.Email)), ''),
    ISNULL(tc.Nombre, ''),
    ISNULL(tc.IndVencimiento, 0),
    ISNULL(cg.Nombre, 'Sin cargo'),
    ISNULL(ct.Nombre, 'Sin centro'),
    ISNULL(jf.Nombre, ''),
    c.FechaInicio,
    c.FechaVencimiento,
    (SELECT MAX(p.FechaPago)
       FROM dbo.Nm_PagosNominaContratos pc
       JOIN dbo.Nm_PagosNomina p ON p.IDEN = pc.IDEN_Pago
      WHERE pc.IDEN_Contrato = c.IDEN)
FROM dbo.Nm_Contrato c
LEFT JOIN dbo.Nm_Empleado e        ON e.IDEN = c.IDEN_Empleado
LEFT JOIN dbo.Nm_TiposContrato tc  ON tc.IDEN = c.TipoContrato
LEFT JOIN dbo.Nm_Cargo cg          ON cg.IDEN = c.IDEN_Cargo
LEFT JOIN dbo.Nm_CentroTrabajo ct  ON ct.IDEN = c.IDEN_CentroTrabajo
LEFT JOIN dbo.Rj_Jefe jf           ON jf.Iden = c.Iden_Jefe
WHERE c.Inactivo = 0 AND ISNULL(c.IndRetirado, 0) = 0
"""


def _fecha(v):
    if v is None:
        return None
    return v.date() if isinstance(v, datetime) else v


def contratos_activos():
    """Lista de contratos activos de nómina (sin clasificar)."""
    with connections['nomina'].cursor() as cur:
        cur.execute(SQL_CONTRATOS)
        filas = cur.fetchall()
    out = []
    for (iden, codigo, doc, nombre, email, tipo, ind_venc, cargo, centro, jefe, f_ini, f_venc, ult_pago) in filas:
        out.append({
            'iden_contrato': int(iden),
            'codigo': codigo,
            'documento': doc,
            'nombre': ' '.join((nombre or '').split()),
            'email': email,
            'tipo_contrato': tipo,
            'aplica_vencimiento': bool(ind_venc),
            'cargo': cargo,
            'centro_trabajo': centro,
            'jefe': jefe,
            'fecha_inicio': _fecha(f_ini),
            'fecha_vencimiento': _fecha(f_venc),
            'ultimo_pago_nomina': _fecha(ult_pago),
        })
    return out


def _sumar_anios(d, n):
    try:
        return d.replace(year=d.year + n)
    except ValueError:  # 29 de febrero
        return d.replace(year=d.year + n, day=28)


def proyectar_prorroga(f_ini, f_venc, corte):
    """Vencimiento tras las prórrogas automáticas necesarias para llegar a la fecha de corte.
    Devuelve (fecha_proyectada, numero_de_prorrogas)."""
    dur = (f_venc - f_ini).days + 1
    anios = round(dur / 365.25) if dur >= 360 else 0
    fin, n = f_venc, 0
    while fin < corte:
        if anios:
            fin = _sumar_anios(fin, anios)
        elif n < 3:
            fin = fin + timedelta(days=dur)
        else:
            fin = _sumar_anios(fin, 1)
        n += 1
    return fin, n


def clasificar(contrato, corte, ventana):
    """Completa estado, dias_restantes y los datos de prórroga automática del contrato."""
    contrato['prorroga_auto'] = False
    contrato['prorrogas'] = 0
    contrato['fecha_vencimiento_zeus'] = contrato['fecha_vencimiento']
    if not contrato['aplica_vencimiento']:
        return INDEFINIDO, None
    fv, fi = contrato['fecha_vencimiento'], contrato['fecha_inicio']
    if fv is None:
        return SIN_FECHA, None
    if fi is not None and fv <= fi:
        return REVISAR_FECHA, None
    if fv < corte:
        pago = contrato.get('ultimo_pago_nomina')
        if fi is None or pago is None or pago <= fv:
            return VENCIDO, (fv - corte).days
        fv, contrato['prorrogas'] = proyectar_prorroga(fi, fv, corte)
        contrato['prorroga_auto'] = True
        contrato['fecha_vencimiento'] = fv
    dias = (fv - corte).days
    if dias <= 30:
        return CRITICO, dias
    if dias <= ventana:
        return PROXIMO, dias
    return VIGENTE, dias


ORDEN = {CRITICO: 0, PROXIMO: 1, VENCIDO: 2, REVISAR_FECHA: 3, SIN_FECHA: 4, VIGENTE: 5, INDEFINIDO: 6}


class ContratosLaboralesView(APIView):
    """GET /api/v2/gestion-humana/contratos/?corte=YYYY-MM-DD&ventana=60"""
    permission_classes = [EsGestionHumana]

    def get(self, request):
        try:
            corte_str = request.GET.get('corte')
            corte = datetime.strptime(corte_str, '%Y-%m-%d').date() if corte_str else date.today()
            ventana = max(31, min(int(request.GET.get('ventana', 60)), 365))
        except ValueError:
            return Response({'error': 'Parámetros inválidos (corte=YYYY-MM-DD, ventana=días).'}, status=400)

        contratos = contratos_activos()
        for c in contratos:
            c['estado'], c['dias_restantes'] = clasificar(c, corte, ventana)
        contratos.sort(key=lambda c: (ORDEN[c['estado']],
                                      c['dias_restantes'] if c['dias_restantes'] is not None else 0,
                                      c['nombre']))
        for c in contratos:
            for k in ('fecha_inicio', 'fecha_vencimiento', 'fecha_vencimiento_zeus', 'ultimo_pago_nomina'):
                c[k] = c[k].isoformat() if c[k] else None

        resumen = {k: 0 for k in ORDEN}
        for c in contratos:
            resumen[c['estado']] += 1
        resumen['activos'] = len(contratos)
        resumen['termino_fijo'] = sum(1 for c in contratos if c['aplica_vencimiento'])
        resumen['proximos'] = resumen[CRITICO] + resumen[PROXIMO]
        resumen['prorroga_auto'] = sum(1 for c in contratos if c['prorroga_auto'])
        resumen['por_regularizar'] = resumen['prorroga_auto'] + resumen[VENCIDO] + resumen[REVISAR_FECHA]

        return Response({
            'corte': corte.isoformat(),
            'ventana': ventana,
            'resumen': resumen,
            'contratos': contratos,
        })
