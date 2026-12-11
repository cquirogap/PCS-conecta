from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('interlocutorc', '0035_historiadetallepedidos')]

    operations = [
        migrations.CreateModel(
            name='IntentoBorradorQA',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False,
                                       verbose_name='ID')),
                ('clave', models.CharField(max_length=64, unique=True)),
                ('usuario_id', models.PositiveIntegerField()),
                ('creado', models.DateTimeField(auto_now_add=True)),
                ('doc_entry', models.PositiveIntegerField(null=True, blank=True)),
            ],
        ),
    ]
