from django.db import migrations, models


class Migration(migrations.Migration):
    """Solo crea AuditoriaCita (auditoría diaria de la agenda por médico)."""

    dependencies = [
        ('controlfacturacion', '0005_cantidadresultado'),
    ]

    operations = [
        migrations.CreateModel(
            name='AuditoriaCita',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('cita_id', models.IntegerField(unique=True)),
                ('fecha_cita', models.DateField(db_index=True)),
                ('cod_medico', models.IntegerField(db_index=True)),
                ('medico', models.CharField(blank=True, default='', max_length=150)),
                ('paciente', models.CharField(blank=True, default='', max_length=200)),
                ('documento', models.CharField(blank=True, default='', max_length=30)),
                ('entidad', models.CharField(blank=True, default='', max_length=150)),
                ('servicio', models.CharField(blank=True, default='', max_length=150)),
                ('estado_cita', models.CharField(blank=True, default='', max_length=10)),
                ('seguimiento', models.CharField(choices=[('SIN_AUDITAR', 'Sin auditar'), ('EN_GESTION', 'En gestión'), ('AUDITADA', 'Auditada')], db_index=True, default='SIN_AUDITAR', max_length=12)),
                ('resultado', models.CharField(blank=True, choices=[('', 'Sin resultado'), ('CONFIRMADA', 'Confirmada'), ('REPROGRAMADA', 'Reprogramada'), ('CANCELADA', 'Cancelada'), ('PENDIENTE', 'Pendiente de gestión')], default='', max_length=12)),
                ('motivo', models.CharField(blank=True, default='', max_length=40)),
                ('observacion', models.TextField(blank=True, default='')),
                ('usuario_creo', models.CharField(blank=True, default='', max_length=150)),
                ('usuario', models.CharField(blank=True, default='', max_length=150)),
                ('fecha_creo', models.DateTimeField(auto_now_add=True)),
                ('fecha', models.DateTimeField(auto_now=True)),
            ],
            options={'db_table': 'auditoria_cita'},
        ),
    ]
