"""
Admisiones que por directriz se cargan SIN orden, autorización ni comprobante: dejan de aparecer en "Documentos
faltantes" y no quedan como documentos incompletos en Cuentas Médicas ni en Gestión de facturación. El RESULTADO
se sigue exigiendo. Tampoco se exige el número de autorización en SIESA: el hallazgo abierto "No cuenta con número
de autorización en SIESA" se cierra como DESCARTADO (caso 41619).

  python manage.py exonerar_documentos --admision 33782 33785 --usuario lmartinez --nota "Directriz FOMAG"
  python manage.py exonerar_documentos --listar
  python manage.py exonerar_documentos --quitar 33782
"""
from django.core.management.base import BaseCommand, CommandError

from gedocumental.models import AdmisionSinDocumentos


class Command(BaseCommand):
    help = "Marca admisiones que por directriz no llevan orden, autorización ni comprobante"

    def add_arguments(self, parser):
        parser.add_argument('--admision', nargs='+', type=int, default=[])
        parser.add_argument('--usuario', default='')
        parser.add_argument('--nota', default='')
        parser.add_argument('--quitar', nargs='+', type=int, default=[])
        parser.add_argument('--listar', action='store_true')

    def handle(self, *args, **o):
        if o['listar']:
            for x in AdmisionSinDocumentos.objects.order_by('AdmisionId'):
                self.stdout.write(f"{x.AdmisionId}  {x.Fecha:%Y-%m-%d %H:%M}  {x.Usuario}  {x.Nota}")
            return
        if o['quitar']:
            n, _ = AdmisionSinDocumentos.objects.filter(AdmisionId__in=o['quitar']).delete()
            self.stdout.write(f"Exoneraciones quitadas: {n}")
            return
        if not o['admision']:
            raise CommandError("Indique --admision, --quitar o --listar")
        if not o['nota']:
            raise CommandError("Indique --nota con la directriz (queda como soporte)")
        from datetime import datetime
        from gedocumental.models import RevisionIA
        from gedocumental.services.validacion_paciente import SIN_AUTORIZACION
        for adm in o['admision']:
            _, creada = AdmisionSinDocumentos.objects.update_or_create(
                AdmisionId=adm, defaults={'Usuario': o['usuario'], 'Nota': o['nota']})
            self.stdout.write(f"  {adm} {'exonerada' if creada else 'actualizada'}")
        cerrados = RevisionIA.objects.filter(
            AdmisionId__in=o['admision'], Resuelta=False, Descripcion__startswith=SIN_AUTORIZACION).update(
            Resuelta=True, Resolucion='DESCARTADO', FechaResolucion=datetime.now(),
            NotaResolucion=f"Admisión exonerada por directriz: no requiere autorización ({o['nota']}).")
        self.stdout.write(f"Hallazgos de número de autorización cerrados: {cerrados}")
