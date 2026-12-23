"""
Une en un solo RESULTADO todas las lecturas de imagen de una admisión (ej. doppler venoso + arterial).

Antes del commit 02bc42b el RESULTADO generado desde SIESA traía solo la lectura del primer procedimiento.
Este comando vuelve a generar el PDF con un informe de SIESA por cada procedimiento con lectura propia y
reemplaza el RESULTADO de la admisión:
  - el generado por el sistema ({estudio}R.pdf) se sobrescribe;
  - si solo hay uno subido por una persona, ese registro pasa a apuntar al PDF unido;
  - si no hay RESULTADO, se crea.
El archivo anterior se conserva en la misma carpeta como {nombre}_antes_{fecha}.pdf. No toca aprobaciones de
Cuentas Médicas ni el estado de radicado.

Uso:
  python manage.py unir_resultados_lecturas --admision 41682 41705          # solo muestra qué haría
  python manage.py unir_resultados_lecturas --admision 41682 41705 --aplicar
  python manage.py unir_resultados_lecturas --admision 41682 --aplicar --forzar   # aunque ya esté completo
"""
import os
import re
import shutil
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand

from gedocumental.models import ArchivoFacturacion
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


class Command(BaseCommand):
    help = 'Une en un solo RESULTADO todas las lecturas de imagen de la admisión (doppler venoso + arterial).'

    def add_arguments(self, parser):
        parser.add_argument('--admision', type=int, nargs='+', required=True)
        parser.add_argument('--aplicar', action='store_true', help='Sin esto solo muestra qué haría.')
        parser.add_argument('--forzar', action='store_true', help='Regenera aunque el PDF ya traiga todas las lecturas.')

    def handle(self, *args, **opts):
        conteo = {}
        for adm in dict.fromkeys(opts['admision']):
            estado = self._procesar(adm, opts['aplicar'], opts['forzar'])
            conteo[estado] = conteo.get(estado, 0) + 1
        prefijo = '' if opts['aplicar'] else '[SIMULACIÓN, use --aplicar] '
        self.stdout.write(self.style.SUCCESS(f"{prefijo}Resumen: {conteo}"))

    def _procesar(self, adm, aplicar, forzar) -> str:
        ids = _ids_con_lectura(adm)
        if len(ids) < 2:
            self.stdout.write(f"{adm}: {len(ids)} lectura(s) en SIESA, nada que unir")
            return 'una lectura'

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
