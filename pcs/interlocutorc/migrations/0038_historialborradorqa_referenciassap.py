from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('interlocutorc', '0037_historialborradorqa')]

    operations = [
        migrations.AddField(
            model_name='historialborradorqa', name='proveedor_sap',
            field=models.CharField(blank=True, default='', max_length=32),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='historialborradorqa', name='entrada_sap',
            field=models.CharField(blank=True, default='', max_length=64),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='historialborradorqa', name='numero_sap',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]
