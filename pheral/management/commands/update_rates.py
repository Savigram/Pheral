"""Pull live exchange rates now (same job the app runs on its own every hour).

    python manage.py update_rates
"""
from django.core.management.base import BaseCommand, CommandError

from pheral import views as core
from pheral.models import ExchangeRate


class Command(BaseCommand):
    help = "Fetch live NGN exchange rates and store them."

    def handle(self, *args, **opts):
        try:
            saved = core.update_rates()
        except Exception as exc:
            raise CommandError(f"Could not fetch rates: {exc}")
        self.stdout.write(f"Saved {saved} rate(s).")
        for r in ExchangeRate.objects.select_related("source_currency", "target_currency").order_by("target_currency__code"):
            self.stdout.write(f"  {r}  (updated {r.updated_at:%Y-%m-%d %H:%M})")