import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pheral", "0033_message_edited_at"),
    ]

    operations = [
        migrations.AddField(model_name="conversation", name="is_class", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="conversation", name="school", field=models.CharField(blank=True, default="", max_length=120)),
        migrations.AddField(model_name="conversation", name="department", field=models.CharField(blank=True, default="", max_length=120)),
        migrations.AddField(model_name="conversation", name="level", field=models.CharField(blank=True, default="", max_length=20)),
        migrations.AddField(model_name="conversation", name="class_session", field=models.CharField(blank=True, default="", max_length=20)),
        migrations.AddField(model_name="groupledger", name="approvals_required", field=models.PositiveSmallIntegerField(default=1)),
        migrations.AlterField(
            model_name="message",
            name="message_type",
            field=models.CharField(choices=[("text", "Text"), ("image", "Image"), ("video", "Video"), ("file", "File"), ("voice", "Voice"), ("payment", "Payment"), ("hire", "Hire"), ("system", "System"), ("agent", "Agent"), ("request", "Payment request"), ("collection", "Group collection"), ("poll", "Poll"), ("withdrawal", "Group withdrawal request")], default="text", max_length=20),
        ),
        migrations.CreateModel(
            name="WithdrawalRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=2, max_digits=20)),
                ("note", models.CharField(blank=True, default="", max_length=140)),
                ("required", models.PositiveSmallIntegerField(default=2)),
                ("status", models.CharField(choices=[("pending", "Waiting for approval"), ("paid", "Approved and paid"), ("declined", "Declined"), ("failed", "Could not be paid")], db_index=True, default="pending", max_length=10)),
                ("reference", models.CharField(blank=True, default="", max_length=30)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                ("conversation", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="withdrawal_requests", to="pheral.conversation")),
                ("decided_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("message", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="withdrawal", to="pheral.message")),
                ("requester", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="withdrawal_requests", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="WithdrawalApproval",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("request", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="approvals", to="pheral.withdrawalrequest")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="withdrawal_approvals", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(
            model_name="withdrawalapproval",
            constraint=models.UniqueConstraint(fields=("request", "user"), name="unique_withdrawal_approval"),
        ),
        migrations.CreateModel(
            name="Poll",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("question", models.CharField(max_length=200)),
                ("multiple", models.BooleanField(default=False)),
                ("closes_at", models.DateTimeField(blank=True, null=True)),
                ("is_closed", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("conversation", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="polls", to="pheral.conversation")),
                ("creator", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="polls_created", to=settings.AUTH_USER_MODEL)),
                ("message", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="poll", to="pheral.message")),
            ],
        ),
        migrations.CreateModel(
            name="PollOption",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("text", models.CharField(max_length=100)),
                ("position", models.PositiveSmallIntegerField(default=0)),
                ("poll", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="options", to="pheral.poll")),
            ],
            options={"ordering": ["position", "id"]},
        ),
        migrations.CreateModel(
            name="PollVote",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("option", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="votes", to="pheral.polloption")),
                ("poll", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="votes", to="pheral.poll")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="poll_votes", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(
            model_name="pollvote",
            constraint=models.UniqueConstraint(fields=("option", "user"), name="unique_poll_vote"),
        ),
        migrations.AddIndex(
            model_name="pollvote",
            index=models.Index(fields=["poll", "user"], name="poll_vote_poll_user"),
        ),
    ]
