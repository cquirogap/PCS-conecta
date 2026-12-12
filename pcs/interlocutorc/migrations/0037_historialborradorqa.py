from django.db import migrations, models


def copiar_intentos(apps, schema_editor):
    anterior = apps.get_model('interlocutorc', 'IntentoBorradorQA')
    historial = apps.get_model('interlocutorc', 'HistorialBorradorQA')
    db = schema_editor.connection.alias
    for intento in anterior.objects.using(db).all().iterator():
        registro = historial.objects.using(db).create(
            usuario_id=intento.usuario_id, doc_entry=intento.doc_entry,
            estado='Borrador creado' if intento.doc_entry else 'Sin detalle previo')
        historial.objects.using(db).filter(pk=registro.pk).update(creado=intento.creado)


class Migration(migrations.Migration):
    dependencies = [('interlocutorc', '0036_intentoborradorqa')]

    operations = [
        migrations.CreateModel(
            name='HistorialBorradorQA',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False,
                                       verbose_name='ID')),
                ('usuario_id', models.PositiveIntegerField(db_index=True)),
                ('creado', models.DateTimeField(auto_now_add=True)),
                ('referencia', models.CharField(blank=True, max_length=100)),
                ('tipo', models.CharField(blank=True, max_length=20)),
                ('estado', models.CharField(default='En proceso', max_length=24)),
                ('doc_entry', models.PositiveIntegerField(blank=True, null=True)),
                ('error_http', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('error_codigo', models.CharField(blank=True, max_length=40)),
                ('detalle', models.TextField(blank=True)),
            ],
        ),
        migrations.RunPython(copiar_intentos, migrations.RunPython.noop),
    ]
