from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("pheral", "0027_savedphonecontact")]
    operations = [
        migrations.CreateModel(
            name="StatusLike",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("status", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="likes", to="pheral.status")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="status_likes", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at"]},
        ),
        migrations.AddConstraint(
            model_name="statuslike",
            constraint=models.UniqueConstraint(fields=("status", "user"), name="unique_status_like"),
        ),
        migrations.CreateModel(
            name="StatusReplyLink",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(default="text", max_length=10)),
                ("preview", models.CharField(blank=True, max_length=140)),
                ("thumb", models.CharField(blank=True, max_length=500)),
                ("message", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="status_link", to="pheral.message")),
                ("owner", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("status", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="reply_links", to="pheral.status")),
            ],
        ),
    ]
