from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('interlocutorc', '0038_historialborradorqa_referenciassap')]

    operations = [
        migrations.AddField(
            model_name='historialborradorqa',
            name='comparacion_impuestos',
            field=models.TextField(blank=True, default=''),
            preserve_default=False,
        ),
    ]
