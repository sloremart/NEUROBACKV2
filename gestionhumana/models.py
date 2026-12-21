"""
Datos propios de Gestión Humana en GE (base default). Zeus Nómina y los relojes solo se leen.
"""
from django.db import models


class MarcacionReloj(models.Model):
    """Marcación leída de un reloj biométrico ZKTeco (solo lectura del dispositivo).
    id_number = número de usuario en el reloj = Nm_Empleado.CodDispositivoExterno en Zeus Nómina."""
    dispositivo   = models.CharField(max_length=40, db_index=True)       # IMAGENES / TORRE
    id_number     = models.IntegerField(db_index=True)
    iden_contrato = models.IntegerField(null=True, blank=True, db_index=True)
    fecha         = models.DateField(db_index=True)
    fecha_hora    = models.DateTimeField()
    tipo          = models.CharField(max_length=1, blank=True, default='')  # E / S según el reloj
    estado_crudo  = models.CharField(max_length=40, blank=True, default='')
    fuente        = models.CharField(max_length=20, default='ZK_4370')     # ZK_4370 / ARCHIVO
    fecha_sync    = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'gh_marcacion_reloj'
        unique_together = [('dispositivo', 'id_number', 'fecha_hora')]


class SincronizacionReloj(models.Model):
    """Bitácora de cada lectura de un reloj (automática o manual)."""
    dispositivo  = models.CharField(max_length=40)
    fuente       = models.CharField(max_length=20, default='ZK_4370')
    fecha        = models.DateTimeField(auto_now_add=True)
    leidos       = models.IntegerField(default=0)
    nuevos       = models.IntegerField(default=0)
    duplicados   = models.IntegerField(default=0)
    sin_contrato = models.IntegerField(default=0)
    desde        = models.DateField(null=True, blank=True)
    hasta        = models.DateField(null=True, blank=True)
    estado       = models.CharField(max_length=10, default='OK')            # OK / ERROR
    detalle      = models.TextField(blank=True, default='')
    usuario      = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        db_table = 'gh_sincronizacion_reloj'


class NovedadAsistencia(models.Model):
    """Decisión sobre una novedad de asistencia (día sin marcación o con marcación incompleta).
    Las novedades se calculan al vuelo; aquí solo queda la gestión. No genera descuentos."""
    TIPOS = [('SIN_MARCACION', 'Sin marcación'), ('INCOMPLETA', 'Marcación incompleta')]
    DECISIONES = [('JUSTIFICADA', 'Justificada'), ('NO_JUSTIFICADA', 'No justificada')]

    iden_contrato = models.IntegerField(db_index=True)
    fecha         = models.DateField(db_index=True)
    tipo          = models.CharField(max_length=15, choices=TIPOS)
    decision      = models.CharField(max_length=15, choices=DECISIONES)
    motivo        = models.CharField(max_length=40, blank=True, default='')
    observacion   = models.TextField(blank=True, default='')
    usuario       = models.CharField(max_length=150, blank=True, default='')
    fecha_gestion = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'gh_novedad_asistencia'
        unique_together = [('iden_contrato', 'fecha')]
