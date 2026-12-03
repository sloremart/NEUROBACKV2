"""
Estado de cartera (cuenta 1302) desde Contabilidad_Neuro.FACTURAS_BU.

Reglas (validadas al peso contra el boceto del 2026-12-03):
- Período contable = ANOMESFAC (YYYYMM, char con espacio al final → RTRIM).
- Cartera = SUM(SACTFAC) de CODICTA 1302% con SACTFAC > 0.
- Glosas  = SUM(SACTFAC) de CODICTA 1303% (subsanables) y 1304% (en conciliación).
  No tienen edad propia: se restan del total de cada entidad.
- Días vencidos = fecha de corte − VENCFAC ('YYYY/MM/DD').
  pv = por vencer (≤ 0 días); 0-30 en pantalla = pv + 1-30.
"""
from datetime import date, datetime

from django.db import connections
from rest_framework.response import Response
from rest_framework.views import APIView

ASEG = 'Aseguradoras / SOAT'
EPS = 'EPS / Reg. especiales'
IPS = 'IPS / Otros'
PREP = 'Medicina prepagada'

# Nombre corto y tipo de cada entidad (no existe en la base: lo definió el boceto).
ENTIDADES = {
    '800251440': ('EPS SANITAS', EPS),
    '830053105': ('FIDUPREVISORA (Fideicomisos)', EPS),
    '900298372': ('CAPITAL SALUD EPS-S', EPS),
    '800130907': ('SALUD TOTAL EPS', EPS),
    '900407224': ('REGIONAL ASEG. SALUD No.7 POLICIA', EPS),
    '901543211': ('CAJACOPI EPS', EPS),
    '901541154': ('DISPENSARIO MEDICO ORIENTE DMORI', EPS),
    '860066942': ('COMPENSAR EPS', EPS),
    '837000084': ('MALLAMAS EPS-I', EPS),
    '860078828': ('COLSANITAS MEDICINA PREPAGADA', PREP),
    '800153424': ('MEDISANITAS PREPAGADA', PREP),
    '800106339': ('COLMEDICA PREPAGADA', PREP),
    '860002503': ('SEGUROS BOLIVAR', ASEG),
    '860002180': ('SEGUROS COMERCIALES BOLIVAR', ASEG),
    '860002400': ('LA PREVISORA SEGUROS', ASEG),
    '860002184': ('AXA COLPATRIA SEGUROS', ASEG),
    '860037013': ('COMPAÑIA MUNDIAL DE SEGUROS', ASEG),
    '860524654': ('ASEGURADORA SOLIDARIA', ASEG),
    '860009578': ('SEGUROS DEL ESTADO', ASEG),
    '890903407': ('SEGUROS GENERALES SURAMERICANA', ASEG),
    '890903790': ('SEGUROS DE VIDA SURAMERICANA', ASEG),
    '860011153': ('POSITIVA SEGUROS', ASEG),
    '900364721': ('ONCOLIFE IPS SAS', IPS),
    '830511298': ('MULTISALUD SAS', IPS),
    '900470909': ('NUEVA CLINICA EL BARZAL', IPS),
    '900992393': ('IPS SOLIMED JD', IPS),
    '900716467': ('CLINICA DE MEDICINA VITAL', IPS),
    '900838988': ('AIR LIQUIDE COLOMBIA', IPS),
    '900454855': ('IPS CONSULTORIO MEDICO SALUD OCUP.', IPS),
    '900491982': ('EQUIPO INTERDISC. MEJ. CALIDAD', IPS),
    '901324466': ('UNIDAD AMBULATORIA ALTA COMPLEJIDAD', IPS),
    '892000401': ('INVERSIONES CLINICA DEL META', IPS),
    '900213617': ('CORPORACION CLINICA PRIMAVERA', IPS),
}


def _tipo_por_nombre(nombre):
    n = (nombre or '').upper()
    if 'PREPAGADA' in n:
        return PREP
    if 'SEGURO' in n or 'ASEGURADORA' in n or 'SOAT' in n:
        return ASEG
    if 'EPS' in n or 'FIDUPREVISORA' in n or 'FIDEICOMISO' in n:
        return EPS
    return IPS


def _entidad(nit, razon_social):
    if nit in ENTIDADES:
        return ENTIDADES[nit]
    nombre = (razon_social or '').strip() or nit
    return nombre, _tipo_por_nombre(nombre)


def _dias(vencfac, corte):
    """Días vencidos a la fecha de corte; VENCFAC viene como texto 'YYYY/MM/DD'."""
    try:
        return (corte - datetime.strptime((vencfac or '').strip(), '%Y/%m/%d').date()).days
    except ValueError:
        return 0


def _rango(dias):
    if dias <= 0:
        return 'pv'
    if dias <= 30:
        return 'd1_30'
    if dias <= 60:
        return 'd31_60'
    if dias <= 90:
        return 'd61_90'
    if dias <= 180:
        return 'd91_180'
    if dias <= 360:
        return 'd181_360'
    return 'd360'


class EstadoCarteraView(APIView):
    """GET /api/v2/dashboard/estado-cartera/?corte=YYYY-MM-DD (por defecto hoy)."""

    def get(self, request):
        corte_str = request.GET.get('corte')
        try:
            corte = datetime.strptime(corte_str, '%Y-%m-%d').date() if corte_str else date.today()
        except ValueError:
            return Response({'error': 'Formato de fecha inválido. Use YYYY-MM-DD.'}, status=400)
        periodo = corte.strftime('%Y%m')
        periodo_ini = f'{corte.year}01'

        with connections['contabilidad'].cursor() as cur:
            # ANOMESFAC es la primera columna de la PK: MAX sin funciones lo resuelve con el índice
            cur.execute("SELECT MAX(ANOMESFAC) FROM FACTURAS_BU")
            ultimo_periodo = (cur.fetchone()[0] or '').strip()

            # Facturas del período (≈25 mil filas). Filtros sargables: ANOMESFAC es char con espacio
            # al final (SQL Server ignora espacios finales al comparar) y CODICTA empieza por la cuenta.
            # La edad se calcula en Python: con DATEDIFF/CONVERT en SQL el plan tardaba más de 60 s.
            cur.execute("""
                SELECT RTRIM(IDCLIPRV), LEFT(CODICTA, 4), VENCFAC, SACTFAC
                FROM FACTURAS_BU
                WHERE ANOMESFAC = %s
                  AND (CODICTA LIKE '1302%%' OR CODICTA LIKE '1303%%' OR CODICTA LIKE '1304%%')
            """, [periodo])
            facturas = cur.fetchall()

            cur.execute("""
                SELECT RTRIM(ANOMESFAC), RTRIM(IDCLIPRV),
                       SUM(CASE WHEN CODICTA LIKE '1302%%' AND SACTFAC > 0 THEN SACTFAC ELSE 0 END),
                       SUM(CASE WHEN CODICTA LIKE '1303%%' OR CODICTA LIKE '1304%%' THEN SACTFAC ELSE 0 END)
                FROM FACTURAS_BU
                WHERE ANOMESFAC BETWEEN %s AND %s
                  AND (CODICTA LIKE '1302%%' OR CODICTA LIKE '1303%%' OR CODICTA LIKE '1304%%')
                GROUP BY RTRIM(ANOMESFAC), RTRIM(IDCLIPRV)
            """, [periodo_ini, periodo])
            filas_tend = cur.fetchall()

            nits = sorted({f[0] for f in facturas} | {t[1] for t in filas_tend})
            razones = {}
            if nits:
                cur.execute(
                    f"SELECT RTRIM(IDCLIENTE), RAZONCIAL FROM CLIENTES WHERE IDCLIENTE IN ({','.join(['%s'] * len(nits))})",
                    nits,
                )
                razones = {r[0]: r[1] for r in cur.fetchall()}

        acum = {}
        for nit, cuenta, vencfac, saldo in facturas:
            saldo = float(saldo or 0)
            a = acum.setdefault(nit, dict.fromkeys(
                ('pv', 'd1_30', 'd31_60', 'd61_90', 'd91_180', 'd181_360', 'd360', 'glosas'), 0.0))
            if cuenta in ('1303', '1304'):
                a['glosas'] += saldo
                continue
            if saldo <= 0:
                continue
            a[_rango(_dias(vencfac, corte))] += saldo

        entidades = []
        for nit, a in acum.items():
            cartera = sum(v for k, v in a.items() if k != 'glosas')
            if not cartera and not a['glosas']:
                continue
            nombre, tipo = _entidad(nit, razones.get(nit))
            entidades.append({
                'nit': nit, 'entidad': nombre, 'tipo': tipo,
                **a, 'd0_30': a['pv'] + a['d1_30'],
                'cartera': cartera, 'mayor90': a['d91_180'] + a['d181_360'] + a['d360'],
            })
        entidades.sort(key=lambda r: -r['cartera'])

        tendencia = []
        for per, nit, cartera, glosas in filas_tend:
            cartera, glosas = float(cartera or 0), float(glosas or 0)
            if not cartera and not glosas:
                continue
            nombre, tipo = _entidad(nit, razones.get(nit))
            tendencia.append({
                'mes': f'{per[:4]}-{per[4:6]}', 'nit': nit, 'entidad': nombre, 'tipo': tipo,
                'cartera': cartera, 'glosas': glosas,
            })

        return Response({
            'corte': corte.isoformat(),
            'periodo': periodo,
            'ultimo_periodo': ultimo_periodo,
            'sin_datos': not entidades,
            'entidades': entidades,
            'tendencia': tendencia,
        })
