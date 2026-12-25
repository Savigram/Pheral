from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("pheral", "0029_ads")]
    operations = [
        migrations.AddField(model_name="ad", name="refunded_at", field=models.DateTimeField(blank=True, null=True)),
        migrations.AddField(model_name="ad", name="refund_note", field=models.CharField(blank=True, max_length=200)),
        migrations.AlterField(
            model_name="ad", name="status",
            field=models.CharField(
                choices=[("unpaid", "Waiting for payment"), ("review", "Paid, in review"), ("live", "Live"), ("finished", "Finished"), ("rejected", "Rejected")],
                db_index=True, default="unpaid", max_length=10),
        ),
    ]
