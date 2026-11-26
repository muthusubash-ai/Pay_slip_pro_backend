from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from attendance.secure_views import (
    collect_and_notify_missed_checkins,
    collect_and_notify_missed_checkouts,
)


class Command(BaseCommand):
    help = 'Send missed punch-in and missed punch-out reminder emails (10 min grace) for all active companies.'

    def handle(self, *args, **options):
        User = get_user_model()
        owners = User.objects.filter(is_active=True).select_related('company')
        checkin_count = 0
        for owner in owners:
            checkin_count += len(collect_and_notify_missed_checkins(owner))
        checkout_count = len(collect_and_notify_missed_checkouts())
        self.stdout.write(
            self.style.SUCCESS(
                f'Checked missed punches: {checkin_count} missed check-in(s), {checkout_count} missed check-out(s) open.'
            )
        )
