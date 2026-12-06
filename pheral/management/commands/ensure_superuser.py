import os
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Create or repair a superuser from env vars."

    def handle(self, *args, **options):
        User = get_user_model()
        field_names = {f.name for f in User._meta.get_fields()}

        username = os.environ.get("DJANGO_SUPERUSER_USERNAME", "")
        phone = os.environ.get("DJANGO_SUPERUSER_PHONE", "")
        email = os.environ.get("DJANGO_SUPERUSER_EMAIL", "")
        password = os.environ.get("DJANGO_SUPERUSER_PASSWORD")

        if not password or not (phone or username):
            self.stdout.write("Superuser env vars not set; skipping.")
            return

        user = None
        if phone and "phone_number" in field_names:
            user = User.objects.filter(phone_number=phone).first()
        if user is None and username and "username" in field_names:
            user = User.objects.filter(username=username).first()
        if user is None and "phone_number" in field_names:
            # Repair the earlier superuser that was saved with a blank phone
            user = User.objects.filter(phone_number="", is_superuser=True).first()

        created = user is None
        if created:
            user = User()

        if "username" in field_names and username:
            user.username = username
        if "phone_number" in field_names and phone:
            user.phone_number = phone
        if "email" in field_names and email:
            user.email = email

        user.is_staff = True
        user.is_superuser = True
        if "is_active" in field_names:
            user.is_active = True
        user.set_password(password)
        user.save()

        self.stdout.write(self.style.SUCCESS(
            f"Superuser {'created' if created else 'updated'}."
        ))