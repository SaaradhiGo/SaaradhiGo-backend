from django.apps import AppConfig


class ApprovalsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'servers.approvals'
    label = 'approvals'

    def ready(self):
        # Executors register themselves by action key when imported. Importing
        # them here, once, is what makes "approve" able to find the code to
        # run; an executor module nobody imports is a request nobody can
        # approve, and that would only be discovered by the checker.
        from . import adjust, executors  # noqa: F401
        from servers.payments import finance_executors  # noqa: F401  (Part B finance actions)
        from servers.driver import toll_claims  # noqa: F401  (step 3: finance.toll_claim)
        from servers.support import sla_change  # noqa: F401  (support.sla_change)
        from servers.pricing import commission_workflow  # noqa: F401  (pricing.change)
        from servers.pricing import zone_workflow  # noqa: F401  (zone.change)
        from servers.notifications import campaign_workflow, template_workflow  # noqa: F401,E501  (module 11)
        from servers.fraud import config as fraud_config  # noqa: F401  (fraud.rule_change)
        from servers.fraud import money as fraud_money  # noqa: F401  (recovery, payout hold)
        from servers.driver import payout_change  # noqa: F401  (driver.payout_details, 25 Nov)
