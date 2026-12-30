from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pheral", "0034_class_groups"),
    ]

    operations = [
        migrations.AddField(model_name="conversation", name="ai_enabled", field=models.BooleanField(default=False)),
    ]
