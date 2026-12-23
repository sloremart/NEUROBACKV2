"""
Une en un solo RESULTADO todas las lecturas de imagen de una admisión (ej. doppler venoso + arterial).

Antes del commit 02bc42b el RESULTADO generado desde SIESA traía solo la lectura del primer procedimiento.
Este comando vuelve a generar el PDF con un informe de SIESA por cada procedimiento con lectura propia y
reemplaza el RESULTADO de la admisión:
  - el generado por el sistema ({estudio}R.pdf) se sobrescribe;
  - si solo hay uno subido por una persona, ese registro pasa a apuntar al PDF unido;
  - si no hay RESULTADO, se crea.
El archivo anterior se conserva en la misma carpeta como {nombre}_antes_{fecha}.pdf.
NO se tocan las admisiones ya radicadas (algún archivo con Radicado=True) ni las que ya tienen el visto bueno de
Cuentas Médicas (RevisionCuentasMedicas=True): ya pasaron la auditoría y no hace falta cambiarles el resultado.

Uso:
  python manage.py unir_resultados_lecturas --desde 2026-11-01              # busca todas (cualquier entidad) con
                                                                            # 2+ lecturas y doppler venoso/arterial
  python manage.py unir_resultados_lecturas --desde 2026-11-01 --aplicar
  python manage.py unir_resultados_lecturas --desde 2026-11-01 --cups todos # cualquier imagen con 2+ lecturas
  python manage.py unir_resultados_lecturas --admision 41682 41705          # solo muestra qué haría
  python manage.py unir_resultados_lecturas --admision 41682 41705 --aplicar
  python manage.py unir_resultados_lecturas --admision 41682 --aplicar --forzar   # aunque ya esté completo
"""
import os
import re
import shutil
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from gedocumental.models import ArchivoFacturacion, AuditoriaCuentasMedicas
from gedocumental.views_siesa import (
    SinLecturaError, _copiar_a_examenes, _fetch_pdf_siesa, _ids_con_lectura,
)


def _informes_en_pdf(ruta) -> int:
    """Cuántos informes de SIESA trae el PDF (cada uno firma con 'ATENDIDO POR'); -1 si no se puede leer."""
    try:
        import pdfplumber
        with pdfplumber.open(ruta) as pdf:
            texto = ' '.join((p.extract_text() or '') for p in pdf.pages)
        return len(re.findall(r'ATENDIDO\s+POR', texto, re.IGNORECASE))
    except Exception:
        return -1


# Doppler de miembros: arteriales 882307/882308, venosos 882309/882316/882317/882318
CUPS_DOPPLER = ('882307', '882308', '882309', '882316', '882317', '882318')


def admisiones_con_varias_lecturas(desde, hasta=None, cups=CUPS_DOPPLER) -> list:
    """
    Admisiones (no anuladas, ingreso entre desde y hasta) con 2 o más procedimientos de imagen con lectura propia
    en SIESA y, si se dan cups, al menos una lectura de esos CUPS. Cualquier entidad.
    """
    filtro_cups, params = '', [desde, hasta or '2999-12-31']
    if cups:
        filtro_cups = f"AND SUM(CASE WHEN sd.cups IN ({', '.join(['%s'] * len(cups))}) THEN 1 ELSE 0 END) > 0"
        params += list(cups)
    with connections['zeussalud'].cursor() as cursor:
        cursor.execute(
            f"""
            SELECT sd.estudio
            FROM sis_deta sd
            JOIN sis_maes sm ON sm.con_estudio = sd.estudio
            WHERE CAST(sm.fecha_ing AS DATE) BETWEEN %s AND %s
              AND ISNULL(sm.estado, '') <> 'N'
              AND LEFT(sd.cups, 2) IN ('87', '88', '92')
              AND ISNULL(sd.ItemRevertido, 0) = 0
              AND EXISTS (SELECT 1 FROM detalleshc dh WHERE dh.idSisDetaTemp = sd.id)
            GROUP BY sd.estudio
            HAVING COUNT(*) > 1 {filtro_cups}
            ORDER BY sd.estudio
            """,
            params,
        )
        return [int(r[0]) for r in cursor.fetchall()]


class Command(BaseCommand):
    help = 'Une en un solo RESULTADO todas las lecturas de imagen de la admisión (doppler venoso + arterial).'

    def add_arguments(self, parser):
        parser.add_argument('--admision', type=int, nargs='+', help='Admisiones puntuales.')
        parser.add_argument('--desde', help='Busca las admisiones desde esta fecha de ingreso (YYYY-MM-DD).')
        parser.add_argument('--hasta', help='Hasta esta fecha de ingreso (por defecto, hoy).')
        parser.add_argument('--cups', nargs='+', default=list(CUPS_DOPPLER),
                            help="CUPS que debe tener la admisión (por defecto doppler venoso/arterial); 'todos' = cualquier imagen.")
        parser.add_argument('--aplicar', action='store_true', help='Sin esto solo muestra qué haría.')
        parser.add_argument('--forzar', action='store_true', help='Regenera aunque el PDF ya traiga todas las lecturas.')

    def handle(self, *args, **opts):
        admisiones = list(opts['admision'] or [])
        if opts['desde']:
            cups = None if [c.lower() for c in opts['cups']] == ['todos'] else opts['cups']
            encontradas = admisiones_con_varias_lecturas(opts['desde'], opts['hasta'], cups)
            self.stdout.write(f"Admisiones con 2+ lecturas desde {opts['desde']}: {len(encontradas)}")
            self.stdout.flush()
            admisiones += encontradas
        if not admisiones:
            raise CommandError('Indique --admision o --desde.')
        conteo = {}
        for adm in dict.fromkeys(admisiones):
            estado = self._procesar(adm, opts['aplicar'], opts['forzar'])
            conteo[estado] = conteo.get(estado, 0) + 1
            self.stdout.flush()   # con docker exec -i la salida se ve admisión por admisión
        prefijo = '' if opts['aplicar'] else '[SIMULACION, use --aplicar] '
        self.stdout.write(self.style.SUCCESS(f"{prefijo}Resumen: {conteo}"))

    def _procesar(self, adm, aplicar, forzar) -> str:
        ids = _ids_con_lectura(adm)
        if len(ids) < 2:
            self.stdout.write(f"{adm}: {len(ids)} lectura(s) en SIESA, nada que unir")
            return 'una lectura'

        if ArchivoFacturacion.objects.filter(Admision_id=adm, Radicado=True).exists():
            self.stdout.write(f"{adm}: ya radicada, no se cambia")
            return 'radicada'
        if AuditoriaCuentasMedicas.objects.filter(AdmisionId=adm, RevisionCuentasMedicas=True).exists():
            self.stdout.write(f"{adm}: ya tiene visto bueno de Cuentas Medicas, no se cambia")
            return 'con visto bueno'

        resultados = list(ArchivoFacturacion.objects.filter(Admision_id=adm, Tipo='RESULTADO').order_by('IdArchivo'))
        sistema = [a for a in resultados if a.NombreArchivo == f"{adm}R.pdf"]
        destino = (sistema or resultados or [None])[0]

        if destino is not None and not forzar:
            actuales = _informes_en_pdf(destino.RutaArchivo.path) if destino.RutaArchivo else -1
            if actuales >= len(ids):
                self.stdout.write(f"{adm}: ya trae las {len(ids)} lecturas ({destino.NombreArchivo})")
                return 'ya completo'

        accion = ('crear RESULTADO' if destino is None else
                  f"reemplazar {destino.NombreArchivo} ({'sistema' if destino in sistema else f'usuario {destino.Usuario_id}'})")
        if not aplicar:
            self.stdout.write(f"{adm}: {len(ids)} lecturas -> {accion}")
            return 'por unir'

        try:
            pdf = _fetch_pdf_siesa(adm, ids[0])
        except SinLecturaError:
            self.stdout.write(self.style.WARNING(f"{adm}: alguna lectura aún no está dictada en SIESA; no se cambió"))
            return 'falta lectura'
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"{adm}: error al generar desde SIESA - {e}"))
            return 'error'

        nombre = f"{adm}R.pdf"
        relativa = os.path.join('gdocumental', 'archivosFacturacion', str(adm), nombre)
        absoluta = os.path.join(settings.MEDIA_ROOT, relativa)
        os.makedirs(os.path.dirname(absoluta), exist_ok=True)

        # Respaldo del archivo anterior (el del registro y, si es otro, el {adm}R.pdf que se va a sobrescribir)
        sello = datetime.now().strftime('%Y%m%d%H%M%S')
        anteriores = {absoluta}
        if destino is not None and destino.RutaArchivo:
            anteriores.add(destino.RutaArchivo.path)
        for ruta in anteriores:
            if os.path.exists(ruta):
                base, ext = os.path.splitext(ruta)
                shutil.copy2(ruta, f"{base}_antes_{sello}{ext or '.pdf'}")

        with open(absoluta, 'wb') as f:
            f.write(pdf)

        if destino is None:
            ArchivoFacturacion.objects.create(
                Admision_id=adm, NumeroAdmision=adm, Tipo='RESULTADO', NombreArchivo=nombre, RutaArchivo=relativa,
                FechaCreacionAntares=datetime.now(), RevisionPrimera=False, RevisionSegunda=False,
                RevisionTercera=False, Radicado=False,
            )
        else:
            destino.NombreArchivo = nombre
            destino.RutaArchivo = relativa
            destino.FechaCreacionAntares = datetime.now()
            destino.save(update_fields=['NombreArchivo', 'RutaArchivo', 'FechaCreacionAntares'])

        try:
            _copiar_a_examenes(absoluta, nombre)
        except Exception as e:
            self.stdout.write(self.style.WARNING(f"{adm}: unido, pero no se copió al portal de resultados - {e}"))

        self.stdout.write(self.style.SUCCESS(f"{adm}: unido ({len(ids)} lecturas) -> {accion}"))
        return 'unido'
