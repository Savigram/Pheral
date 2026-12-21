from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pheral", "0025_seed_networks")]
    operations = [
        migrations.AddField(
            model_name="conversationparticipant",
            name="last_delivered_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
