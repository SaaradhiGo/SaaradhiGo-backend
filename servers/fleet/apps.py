from django.apps import AppConfig


class FleetConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'servers.fleet'
    label = 'fleet'

    def ready(self):
        # Executors register by action key when imported (see approvals.registry).
        from . import workflows  # noqa: F401  (market.fleet_toggle, fleet.cash_shortfall)
