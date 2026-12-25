import cloudinary.models
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("pheral", "0028_status_likes_replies")]
    operations = [
        migrations.CreateModel(
            name="Ad",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("business_name", models.CharField(max_length=80)),
                ("text", models.CharField(max_length=300)),
                ("media", cloudinary.models.CloudinaryField(blank=True, max_length=255, null=True, verbose_name="image")),
                ("cta_kind", models.CharField(choices=[("none", "No button"), ("whatsapp", "Chat on WhatsApp"), ("call", "Call"), ("link", "Open link")], default="none", max_length=10)),
                ("cta_value", models.CharField(blank=True, max_length=300)),
                ("status", models.CharField(choices=[("review", "In review"), ("approved", "Approved, waiting for payment"), ("live", "Live"), ("finished", "Finished"), ("rejected", "Rejected")], db_index=True, default="review", max_length=10)),
                ("reject_reason", models.CharField(blank=True, max_length=200)),
                ("plan_views", models.PositiveIntegerField()),
                ("amount", models.DecimalField(decimal_places=2, max_digits=12)),
                ("views_served", models.PositiveIntegerField(default=0)),
                ("clicks", models.PositiveIntegerField(default=0)),
                ("tx_ref", models.CharField(blank=True, db_index=True, max_length=40)),
                ("flw_tx_id", models.CharField(blank=True, max_length=40, null=True, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("approved_at", models.DateTimeField(blank=True, null=True)),
                ("paid_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="ads", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at"]},
        ),
    ]
