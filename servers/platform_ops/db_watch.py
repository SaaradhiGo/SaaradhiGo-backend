"""Postgres connections against the server's cap (2 Dec review).

On 1 Dec QA ran out at 50: the ASGI backend kept a connection per request thread for
DB_CONN_MAX_AGE seconds. The minute batch counts them; at 80% of `max_connections` Engineering gets
a platform alert (critical at 95%), naming who holds them; it clears itself once the count falls.
"""

from django.db import connection

from servers.command_centre.models import CRITICAL, DB_CONNECTIONS_HIGH, WARNING, OperatorAlert
from servers.command_centre.services import acknowledge, raise_alert

WARN_AT = 0.80
CRITICAL_AT = 0.95
SOURCE_TYPE, SOURCE_ID = 'database', 'connections'


def usage():
    """(used, cap, {holder: count}); a holder is the client's application_name, or 'other'."""
    with connection.cursor() as c:
        c.execute('show max_connections')
        cap = int(c.fetchone()[0])
        c.execute("select coalesce(nullif(application_name, ''), 'other'), count(*) from pg_stat_activity "
                  "where backend_type = 'client backend' group by 1 order by 2 desc")
        holders = {name: n for name, n in c.fetchall()}
    return sum(holders.values()), cap, holders


def check(read=usage):
    used, cap, holders = read()
    share = used / cap if cap else 0
    if share >= WARN_AT:
        top = ', '.join(f'{k} {v}' for k, v in list(holders.items())[:3])
        raise_alert(DB_CONNECTIONS_HIGH, severity=CRITICAL if share >= CRITICAL_AT else WARNING,
                    title=f'Database connections at {used} of {cap} ({share:.0%}): {top}',
                    payload={'used': used, 'max': cap, 'holders': holders},
                    source_type=SOURCE_TYPE, source_id=SOURCE_ID)
        return {'used': used, 'max': cap, 'alert': True}
    for alert in OperatorAlert.objects.filter(kind=DB_CONNECTIONS_HIGH, acknowledged_at__isnull=True):
        acknowledge(alert, by=None, note=f'cleared: {used} of {cap} connections in use')
    return {'used': used, 'max': cap, 'alert': False}
