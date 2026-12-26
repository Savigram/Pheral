from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pheral", "0032_user_report")]
    operations = [
        migrations.AddField(
            model_name="message",
            name="edited_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
