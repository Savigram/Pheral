"""Deletes messages whose disappearing-message timer has run out. Safe to run any time (e.g. every few minutes)."""
from django.core.management.base import BaseCommand

from pheral.star_core import purge_expired_messages


class Command(BaseCommand):
    help = "Delete expired disappearing messages."

    def handle(self, *args, **opts):
        self.stdout.write(f"Deleted {purge_expired_messages(force=True)} expired message(s).")