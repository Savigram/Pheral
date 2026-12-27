import cloudinary.models
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("pheral", "0033_message_edited_at")]
    operations = [
        migrations.CreateModel(
            name="BusinessProfile",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=80)),
                ("category", models.CharField(db_index=True, default="other", max_length=20)),
                ("description", models.CharField(blank=True, max_length=500)),
                ("address", models.CharField(blank=True, max_length=160)),
                ("phone", models.CharField(blank=True, max_length=20)),
                ("hours", models.CharField(blank=True, max_length=120)),
                ("logo", cloudinary.models.CloudinaryField(blank=True, max_length=255, null=True, verbose_name="image")),
                ("is_verified", models.BooleanField(default=False)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("owner", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="business", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-is_verified", "-created_at"]},
        ),
        migrations.CreateModel(
            name="BusinessItem",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=80)),
                ("description", models.CharField(blank=True, max_length=400)),
                ("price", models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True)),
                ("currency_code", models.CharField(default="NGN", max_length=3)),
                ("photo", cloudinary.models.CloudinaryField(blank=True, max_length=255, null=True, verbose_name="image")),
                ("is_available", models.BooleanField(default=True)),
                ("position", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="items", to="pheral.businessprofile")),
            ],
            options={"ordering": ["position", "-created_at"]},
        ),
    ]
