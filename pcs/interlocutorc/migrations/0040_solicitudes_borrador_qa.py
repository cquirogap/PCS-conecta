from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [('interlocutorc', '0039_historialborradorqa_comparacion_impuestos')]
    operations = [
        migrations.CreateModel(
            name='SolicitudBorradorQA',
            fields=[
                ('id', models.AutoField(primary_key=True, serialize=False, auto_created=True, verbose_name='ID')),
                ('clave', models.CharField(max_length=64, unique=True)),
                ('usuario_id', models.PositiveIntegerField(db_index=True)),
                ('origen', models.CharField(max_length=8, db_index=True)),
                ('lote', models.CharField(max_length=32, blank=True, db_index=True)),
                ('referencia', models.CharField(max_length=100, db_index=True)),
                ('proveedor', models.CharField(max_length=32, db_index=True)),
                ('tipo', models.CharField(max_length=12)),
                ('estado', models.CharField(max_length=24, default='pendiente', db_index=True)),
                ('creado', models.DateTimeField(auto_now_add=True)),
                ('proximo', models.DateTimeField(default=timezone.now, db_index=True)),
                ('ejecutado', models.DateTimeField(null=True)),
                ('solicitud', models.TextField()),
                ('enviado', models.TextField(blank=True)),
                ('resultado', models.TextField(blank=True)),
                ('intentos', models.TextField(default='[]')),
                ('errores_lectura', models.PositiveSmallIntegerField(default=0)),
                ('verificaciones', models.PositiveSmallIntegerField(default=0)),
                ('doc_num', models.PositiveIntegerField(null=True, db_index=True)),
            ],
        ),
        migrations.CreateModel(
            name='ConexionBorradorQA',
            fields=[
                ('id', models.AutoField(primary_key=True, serialize=False, auto_created=True, verbose_name='ID')),
                ('sociedad', models.CharField(max_length=32, unique=True)),
                ('fallos', models.PositiveSmallIntegerField(default=0)),
                ('proximo', models.DateTimeField(null=True)),
                ('historial', models.TextField(default='[]')),
            ],
        ),
    ]
