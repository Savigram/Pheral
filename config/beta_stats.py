from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from pheral.models import PheralTransaction, User


class Command(BaseCommand):
    help = "Beta numbers: users, verified, active and transactions. Run: python manage.py beta_stats"

    def handle(self, *args, **opts):
        now = timezone.now()
        users = User.objects.all()
        self.stdout.write(self.style.SUCCESS("PHERAL BETA NUMBERS"))
        self.stdout.write(f"Total accounts:        {users.count()}")
        self.stdout.write(f"Verified (phone):      {users.filter(is_phone_verified=True).count()}")
        self.stdout.write(f"New in last 24h:       {users.filter(created_at__gte=now - timedelta(days=1), is_phone_verified=True).count()}")
        self.stdout.write(f"Active in last 7 days: {users.filter(last_seen__gte=now - timedelta(days=7)).count()}")
        done = PheralTransaction.objects.filter(status=PheralTransaction.Status.COMPLETED)
        self.stdout.write(f"Completed transactions: {done.count()}")