"""Run the scheduled US payout re-check now (round 21). Prints one count line, nothing else."""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Re-check recent US payouts with Stripe (the daily task, run now).'

    def handle(self, *args, **options):
        from servers.payments.tasks import recheck_us_payouts

        result = recheck_us_payouts()
        parts = ' '.join(f'{k}={v}' for k, v in sorted(result.items()))
        self.stdout.write(f'us_payout_recheck: {parts}')
