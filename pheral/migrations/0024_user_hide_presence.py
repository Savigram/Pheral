from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('pheral', '0023_conversation_disappear_seconds_message_expires_at_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='hide_presence',
            field=models.BooleanField(default=False),
        ),
    ]
