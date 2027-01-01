import redis
import logging
from django.conf import settings
from servers.driver.utils import update_driver_location
from servers.driver.models import Driver
from servers.ride.utils import get_trip_details
logger = logging.getLogger(__name__)

# Initialize Redis client with connection pool and error handling
try:
    redis_client = redis.Redis.from_url(
        settings.REDIS_URL + '/2',
        decode_responses=True,
        socket_connect_timeout=5,
        socket_keepalive=True,
        socket_keepalive_options={} if hasattr(redis, 'SOCKET_KEEPALIVE_OPTIONS') else None
    )
    # Test the connection
    redis_client.ping()
    logger.info("Geo connection established successfully")
except (redis.ConnectionError, redis.TimeoutError, Exception) as e:
    logger.error(f"Failed to connect to Redis: {str(e)}")
    redis_client = None

# Legacy single-key geo index. Kept only so a rolling deploy can still
# evict members written by the previous build; nothing writes to it now.
GEO_KEY = 'drivers:geo'

# One sorted set per vehicle type: drivers:geo:sedan, drivers:geo:bike, ...
# Filtering by vehicle type has to happen at the Redis query layer. The old
# code did GEOSEARCH ... COUNT 50 against a single global key and then
# filtered in Python, so a sedan request in a bike-dense area matched zero
# drivers even with sedans a few hundred metres away.
GEO_KEY_PREFIX = 'drivers:geo:'

# Heartbeat key per driver. The geo entry is only authoritative while the
# heartbeat is alive; a driver whose process died without a clean
# disconnect used to stay in the index forever ("ghost drivers").
HEARTBEAT_PREFIX = 'driver:heartbeat:'
HEARTBEAT_TTL_SECONDS = 45

# Cached vehicle type per driver, so the location hot path never touches
# Postgres. At the design target of 1k pings/sec the old
# `Driver.objects.get(...)` per ping was 1k QPS for a value that changes
# once a month.
VEHICLE_TYPE_PREFIX = 'driver:vehicle_type:'
VEHICLE_TYPE_TTL_SECONDS = 3600

# Drivers who were offered a given trip, so losers can be told to dismiss
# the request card the moment somebody accepts.
OFFERED_PREFIX = 'trip:offered:'
OFFERED_TTL_SECONDS = 900

ACTIVE_TRIP_PREFIX = 'driver:active_trip:'
RIDE_CACHE_PREFIX = 'ride:'
RIDE_CACHE_TTL_SECONDS = 86400  # 24 hours safety net for orphaned trips


def geo_key_for(vehicle_type):
    """Redis key holding the geo index for one vehicle type."""
    return f'{GEO_KEY_PREFIX}{str(vehicle_type or "unknown").strip().lower()}'


def get_driver_vehicle_type(driver_id, refresh=False):
    """Vehicle type for a driver, cached in Redis.

    Falls back to a single DB read on a cache miss and re-caches the
    result. Returns None if the driver has no active vehicle.
    """
    key = f'{VEHICLE_TYPE_PREFIX}{driver_id}'
    if redis_client is not None and not refresh:
        try:
            cached = redis_client.get(key)
            if cached:
                return None if cached == '-' else cached
        except Exception as exc:  # noqa: BLE001
            logger.debug('vehicle-type cache read failed: %s', exc)

    vehicle_type = None
    try:
        vehicle = (
            Driver.objects.select_related(
                'active_vehicle__vehicle_type_id'
            ).only('id', 'active_vehicle').get(id=driver_id).active_vehicle
        )
        if vehicle and vehicle.vehicle_type_id:
            vehicle_type = str(vehicle.vehicle_type_id.type).strip().lower()
    except Driver.DoesNotExist:
        vehicle_type = None
    except Exception as exc:  # noqa: BLE001
        logger.warning('vehicle-type lookup failed for driver %s: %s', driver_id, exc)
        return None

    if redis_client is not None:
        try:
            if vehicle_type:
                redis_client.setex(key, VEHICLE_TYPE_TTL_SECONDS, vehicle_type)
        except Exception as exc:  # noqa: BLE001
            logger.debug('vehicle-type cache write failed: %s', exc)
    return vehicle_type


def invalidate_driver_vehicle_type(driver_id):
    """Call when a driver's active vehicle changes."""
    if redis_client is None:
        return False
    try:
        redis_client.delete(f'{VEHICLE_TYPE_PREFIX}{driver_id}')
        return True
    except Exception:  # noqa: BLE001
        return False


def add_offered_drivers(trip_id, driver_ids):
    """Record which drivers were offered a trip (for `trip_taken` fanout)."""
    if redis_client is None or not driver_ids:
        return False
    try:
        key = f'{OFFERED_PREFIX}{trip_id}'
        redis_client.sadd(key, *[str(d) for d in driver_ids])
        redis_client.expire(key, OFFERED_TTL_SECONDS)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning('add_offered_drivers failed for trip %s: %s', trip_id, exc)
        return False


def _generation_offers_key(trip_id, epoch):
    return f'{OFFERED_PREFIX}{trip_id}:gen:{epoch}'


def add_generation_offers(trip_id, epoch, driver_ids):
    """Record who one dispatch generation has already been offered to.

    Distinct from `add_offered_drivers`, which keeps the union across the
    whole trip and drives the `trip_taken` fanout. This set is scoped to a
    single search generation so a rider-triggered retry re-reaches drivers
    who ignored the first search — matching the previous behaviour, where
    each dispatch call started with an empty in-process `offered` set.

    Best-effort by design: losing this set can only cause a duplicate
    notification, never a duplicate assignment.
    """
    if redis_client is None or not driver_ids:
        return False
    try:
        key = _generation_offers_key(trip_id, epoch)
        redis_client.sadd(key, *[str(d) for d in driver_ids])
        redis_client.expire(key, OFFERED_TTL_SECONDS)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            'add_generation_offers failed for trip %s epoch %s: %s', trip_id, epoch, exc,
        )
        return False


def get_generation_offers(trip_id, epoch):
    """Driver ids already offered within this generation, as a set of str.

    Returns an empty set when Redis is unavailable, so a wave degrades to
    "might re-offer" rather than failing.
    """
    if redis_client is None:
        return set()
    try:
        members = redis_client.smembers(_generation_offers_key(trip_id, epoch)) or set()
        return {str(m) for m in members}
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            'get_generation_offers failed for trip %s epoch %s: %s', trip_id, epoch, exc,
        )
        return set()


def clear_generation_offers(trip_id, epoch):
    if redis_client is None:
        return False
    try:
        redis_client.delete(_generation_offers_key(trip_id, epoch))
        return True
    except Exception:  # noqa: BLE001
        return False


def pop_offered_drivers(trip_id):
    """Read and delete the offer set. Returns a list of driver id strings."""
    if redis_client is None:
        return []
    try:
        key = f'{OFFERED_PREFIX}{trip_id}'
        members = redis_client.smembers(key) or set()
        redis_client.delete(key)
        return list(members)
    except Exception as exc:  # noqa: BLE001
        logger.warning('pop_offered_drivers failed for trip %s: %s', trip_id, exc)
        return []


def peek_offered_drivers(trip_id):
    """Who has been offered this trip, without deleting the set.

    Returns a list of driver id strings, or None when Redis cannot answer —
    so a caller can tell "nobody was offered" from "we do not know".
    """
    if redis_client is None:
        return None
    try:
        return [str(m) for m in (redis_client.smembers(f'{OFFERED_PREFIX}{trip_id}') or set())]
    except Exception as exc:  # noqa: BLE001
        logger.warning('peek_offered_drivers failed for trip %s: %s', trip_id, exc)
        return None


def clear_offered_drivers(trip_id):
    if redis_client is None:
        return False
    try:
        redis_client.delete(f'{OFFERED_PREFIX}{trip_id}')
        return True
    except Exception:  # noqa: BLE001
        return False


LOCATION_STREAM = 'driver_location_stream'

# Redis database map for this project, because it is not obvious and getting it
# wrong is silent:
#
#   db 0  Celery broker
#   db 1  Django cache (django_redis)
#   db 2  THIS module: geo index, offers, heartbeat, active-trip, trip cache
#   db 3  driver_location_stream, written by servers.driver.utils
#   db 4  Channels layer
#
# The location stream lives in db 3 because servers/driver/utils.py builds its
# own client against `REDIS_URL + '/3'`. This module's client is db 2. Reading
# the stream through the db-2 client therefore finds NOTHING -- an empty
# result, no error -- which would make the durable trail writer silently
# persist zero rows in production.
#
# So the stream helpers deliberately borrow the exact client that writes the
# stream rather than defining a second one. A duplicated connection string
# could drift; a shared object cannot.


def _stream_client():
    """The client that owns driver_location_stream (db 3).

    Imported lazily and by module attribute, not `from ... import redis_client`,
    so a reconnect or a test patch on driver.utils is observed here too.
    """
    from servers.driver import utils as driver_utils
    return getattr(driver_utils, 'redis_client', None)
# A consumer group, not a bare XREAD: it tracks what has been acknowledged, so
# a restarted worker resumes where it left off instead of re-reading the stream
# or skipping it, and an entry whose processing died is redelivered rather than
# lost. That is at-least-once, which is exactly what the durable writer's
# idempotency key is designed for.
LOCATION_STREAM_GROUP = 'trip_trail_writer'


def ensure_location_stream_group():
    """Create the consumer group if it does not exist. Idempotent.

    `mkstream=True` so the group can be created before the stream has ever
    received an entry -- otherwise the first drain on a quiet environment would
    fail instead of returning nothing.
    """
    client = _stream_client()
    if client is None:
        return False
    try:
        client.xgroup_create(
            LOCATION_STREAM, LOCATION_STREAM_GROUP, id='0', mkstream=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        # BUSYGROUP simply means it already exists, which is the normal path.
        if 'BUSYGROUP' in str(exc):
            return True
        logger.warning('ensure_location_stream_group failed: %s', exc)
        return False


def read_location_events(count, consumer='worker-1', block_ms=None):
    """Claim up to `count` unacknowledged location events for this consumer.

    Returns a list of (entry_id, {field: value}) with str keys and values.
    Returns [] when Redis is unavailable, so a drain degrades to doing nothing
    rather than raising into the caller.
    """
    client = _stream_client()
    if client is None:
        return []
    try:
        resp = client.xreadgroup(
            LOCATION_STREAM_GROUP, consumer,
            {LOCATION_STREAM: '>'}, count=count, block=block_ms,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning('read_location_events failed: %s', exc)
        return []

    events = []
    for _stream, entries in resp or []:
        for entry_id, fields in entries:
            eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            clean = {}
            for k, v in (fields or {}).items():
                k = k.decode() if isinstance(k, bytes) else str(k)
                v = v.decode() if isinstance(v, bytes) else v
                clean[k] = v
            events.append((eid, clean))
    return events


def ack_location_events(entry_ids):
    """Acknowledge processed entries so they are not redelivered.

    Called only after the durable rows are committed. If this fails the entries
    stay pending and are re-processed later, which the writer's unique
    constraint makes harmless.
    """
    client = _stream_client()
    if client is None or not entry_ids:
        return 0
    try:
        return client.xack(LOCATION_STREAM, LOCATION_STREAM_GROUP, *entry_ids)
    except Exception as exc:  # noqa: BLE001
        logger.warning('ack_location_events failed: %s', exc)
        return 0


def location_stream_pending():
    """How many claimed-but-unacknowledged entries exist. Observability only."""
    client = _stream_client()
    if client is None:
        return 0
    try:
        info = client.xpending(LOCATION_STREAM, LOCATION_STREAM_GROUP)
        if isinstance(info, dict):
            return int(info.get('pending') or 0)
        return int(info[0]) if info else 0
    except Exception:  # noqa: BLE001
        return 0


def sweep_stale_drivers():
    """Remove geo entries whose heartbeat has expired.

    Runs on Celery beat. Without it, a driver whose app was killed (or
    whose Daphne worker crashed) stays in the geo index and keeps getting
    matched — riders wait out the full accept timeout for a driver who is
    not there.

    Returns the number of members evicted.
    """
    if redis_client is None:
        return 0
    evicted = 0
    try:
        for key in redis_client.scan_iter(match=f'{GEO_KEY_PREFIX}*', count=100):
            members = redis_client.zrange(key, 0, -1) or []
            stale = []
            for member in members:
                driver_id = member.split(':')[1] if ':' in member else member
                if not redis_client.exists(f'{HEARTBEAT_PREFIX}{driver_id}'):
                    stale.append(member)
            if stale:
                redis_client.zrem(key, *stale)
                evicted += len(stale)
                logger.info('Swept %s stale driver(s) from %s', len(stale), key)
    except Exception as exc:  # noqa: BLE001
        logger.error('sweep_stale_drivers failed: %s', exc)
    return evicted


class DriverTripStateUnavailable(RuntimeError):
    """Redis could not answer whether a driver is on a trip.

    Distinct from "the driver is free", which is what the old code returned for
    both cases. Callers must choose a conservative default rather than inherit a
    silent one -- see the three call sites in this module.
    """


def set_driver_active_trip(driver_id, trip_id):
    """
    Set the active trip for a driver to mark them as busy.

    Returns True only if Redis confirmed the write. It used to return True
    unconditionally after calling `set()`, without looking at the result, so a
    caller could not tell a stored key from a lost one.
    """
    if redis_client is None:
        return False
    try:
        key = f"{ACTIVE_TRIP_PREFIX}{driver_id}"
        return bool(redis_client.set(key, str(trip_id)))
    except Exception as e:
        logger.error(f"Failed to set active trip for driver {driver_id}: {str(e)}")
        return False


def get_driver_active_trip(driver_id):
    """
    Get the active trip for a driver. Returns trip_id if busy, None if available.

    Raises DriverTripStateUnavailable if Redis could not answer.

    This used to catch every exception and return None, which every caller reads
    as "this driver is free". The consequences were all silent:

      * add_driver_location() skips the `zrem` that takes a busy driver out of
        the geo index, so a driver already on a trip stays discoverable as
        nearby and available.
      * find_nearby_drivers() reports status 'online' instead of 'busy'.
      * the admin driver listing shows a driver on a trip as online.

    So a Redis blip quietly degraded driver exclusivity and showed operators the
    wrong state, with nothing in the logs above DEBUG to say so. The row lock in
    the trip-accept path is what actually prevents a double assignment from
    committing, but a driver being offered rides it cannot take, and a console
    that disagrees with reality, are both real failures.
    """
    if redis_client is None:
        return None
    key = f"{ACTIVE_TRIP_PREFIX}{driver_id}"
    try:
        trip_id = redis_client.get(key)
    except Exception as e:
        logger.error(
            "Redis could not report active trip for driver %s: %s", driver_id, e,
        )
        raise DriverTripStateUnavailable(str(e)) from e
    if not trip_id:
        return None
    try:
        return int(trip_id)
    except (TypeError, ValueError) as e:
        # A non-numeric value here means something else wrote this key. Treating
        # it as "free" would be the same mistake in a different disguise.
        logger.error(
            "Active-trip key for driver %s holds a non-numeric value %r",
            driver_id, trip_id,
        )
        raise DriverTripStateUnavailable(f'corrupt active-trip value: {trip_id!r}') from e


def clear_driver_active_trip(driver_id):
    """
    Clear the active trip for a driver, marking them as available.
    """
    if redis_client is None:
        return False
    try:
        key = f"{ACTIVE_TRIP_PREFIX}{driver_id}"
        redis_client.delete(key)
        return True
    except Exception as e:
        logger.error(f"Failed to clear active trip for driver {driver_id}: {str(e)}")
        return False


def cache_trip(trip_id, **fields):
    """
    Cache active trip state as a Redis Hash.

    Args:
        trip_id: The trip's database ID
        **fields: Key-value pairs to store. Common fields:
            status (str): Trip status (e.g., 'requested', 'accepted', 'in_progress')
            rider_id (str): Rider's user ID
            driver (dict): Driver's profile (optional until accepted)
            pickup_lat (str): Pickup latitude
            pickup_lng (str): Pickup longitude
            destination_lat (str): Destination latitude
            destination_lng (str): Destination longitude
            estimated_fare (str): String-serialized Decimal fare
            payment_method (str): Payment method (cash/online)
        The pickup OTP is never cached: it is dropped if passed. The start-trip
        check reads Trip.otp from the database, so a plaintext copy here would
        only widen who can read it (anyone with Redis access).
    Returns:
        bool: True on success, False on failure
    """
    if redis_client is None:
        logger.error("Redis client not available for cache_trip")
        return False
    if fields.pop('otp', None) is not None:
        logger.warning(f"cache_trip({trip_id}) was passed an otp; it was not cached")
    try:
        key = f"{RIDE_CACHE_PREFIX}{trip_id}"
        # Convert all values to strings for Redis compatibility
        string_fields = {k: str(v) for k, v in fields.items() if v is not None}
        if not string_fields:
            return False
        redis_client.hset(key, mapping=string_fields)
        redis_client.expire(key, RIDE_CACHE_TTL_SECONDS)
        logger.info(f"Trip {trip_id} cached with fields: {list(string_fields.keys())}")
        return True
    except redis.RedisError as e:
        logger.error(f"Redis error caching trip {trip_id}: {str(e)}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error caching trip {trip_id}: {str(e)}")
        return False


def get_cached_trip(trip_id):
    """
    Retrieve cached trip state from Redis.

    Args:
        trip_id: The trip's database ID

    Returns:
        dict: All cached fields as strings, or None if not found or on error
    """
    if redis_client is None:
        logger.error("Redis client not available for get_cached_trip")
        return None
    try:
        key = f"{RIDE_CACHE_PREFIX}{trip_id}"
        data = redis_client.hgetall(key)
        if not data:
            logger.debug(f"Trip {trip_id} not found in cache")
            data = get_trip_details(trip_id)
            if data:
                cache_trip(trip_id, **data)
            else:
                logger.error(f"Trip {trip_id} not found in database")
                return {}
        return data
    except redis.RedisError as e:
        logger.error(f"Redis error fetching cached trip {trip_id}: {str(e)}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error fetching cached trip {trip_id}: {str(e)}")
        return None


def invalidate_trip(trip_id):
    """
    Remove a trip from the cache. Call this when a trip is completed or cancelled.

    Args:
        trip_id: The trip's database ID

    Returns:
        bool: True if key existed and was deleted, False otherwise
    """
    if redis_client is None:
        logger.error("Redis client not available for invalidate_trip")
        return False
    try:
        key = f"{RIDE_CACHE_PREFIX}{trip_id}"
        deleted = redis_client.delete(key)
        if deleted:
            logger.info(f"Trip {trip_id} invalidated from cache")
            return True
        else:
            logger.debug(f"Trip {trip_id} was not in cache (already expired or never cached)")
            return False
    except redis.RedisError as e:
        logger.error(f"Redis error invalidating trip {trip_id}: {str(e)}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error invalidating trip {trip_id}: {str(e)}")
        return False

def _validate_coordinates(lng, lat):
    """
    Validate geographic coordinates.
    
    Args:
        lng: Longitude value (-180 to 180)
        lat: Latitude value (-90 to 90)
    
    Returns:
        tuple: (is_valid, error_message)
    """
    try:
        lng = float(lng)
        lat = float(lat)
    except (TypeError, ValueError):
        return False, "Longitude and latitude must be valid numbers"
    
    if not (-180 <= lng <= 180):
        return False, "Longitude must be between -180 and 180"
    if not (-90 <= lat <= 90):
        return False, "Latitude must be between -90 and 90"
    
    return True, None


def _record_live_position(driver_id, lat, lng, heading):
    """Last known position of every live driver, on a trip or not (Live Ops map).

    The geo index drops a driver who is on a trip, so it cannot answer "where is
    everybody". One short-lived key per driver can. Best effort: the map losing
    a dot must never cost a driver a location ping.
    """
    try:
        import json
        import time

        from servers.live_ops.config import LIVEPOS_PREFIX, LIVEPOS_TTL_SECONDS

        try:
            heading = round(float(heading), 1) if heading is not None else None
        except (TypeError, ValueError):
            heading = None
        redis_client.setex(
            f'{LIVEPOS_PREFIX}{driver_id}', LIVEPOS_TTL_SECONDS,
            json.dumps([lat, lng, heading, round(time.time(), 1)], separators=(',', ':')),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug('live position not recorded for driver %s: %s', driver_id, exc)


def add_driver_location(driver_id, lng, lat, heading=None):
    """
    Add or update driver location in Redis geospatial index.
    
    Args:
        driver_id: Unique driver identifier
        lng: Longitude coordinate
        lat: Latitude coordinate
        heading: Optional compass bearing, only for the Live Ops map

    Returns:
        dict: Status and message
    
    Raises:
        ValueError: If coordinates are invalid
        redis.RedisError: If Redis operation fails
    """
    if redis_client is None:
        logger.error("Redis client not available")
        return {"success": False, "error": "Redis connection unavailable"}
    
    try:
        # Validate inputs
        if not driver_id:
            raise ValueError("driver_id cannot be empty")
        
        is_valid, error_msg = _validate_coordinates(lng, lat)
        if not is_valid:
            raise ValueError(error_msg)
        
        lng = float(lng)
        lat = float(lat)

        # Vehicle type comes from the Redis cache, not a per-ping DB read.
        vehicle_type = get_driver_vehicle_type(driver_id)
        if not vehicle_type:
            return {"success": False, "error": "Driver has no active vehicle"}

        member = f'driver:{driver_id}:{vehicle_type}'
        geo_key = geo_key_for(vehicle_type)

        # Refresh the presence heartbeat on every ping. The geo entry is
        # only trusted while this key is alive (see sweep_stale_drivers).
        redis_client.setex(f'{HEARTBEAT_PREFIX}{driver_id}', HEARTBEAT_TTL_SECONDS, '1')
        _record_live_position(driver_id, lat, lng, heading)

        update_driver_location(driver_id=driver_id, lat=lat, lng=lng)

        # Check if driver is on an active trip.
        #
        # If Redis cannot say, treat the driver as busy. That keeps them out of
        # the geo index for this tick, so dispatch does not offer a ride to a
        # driver who may already be on one; the next successful tick puts them
        # back. The opposite default -- assuming free -- is what the swallowed
        # exception used to do, and it is the one that breaks exclusivity.
        try:
            active_trip_id = get_driver_active_trip(driver_id)
        except DriverTripStateUnavailable:
            logger.warning(
                "Treating driver %s as busy: active-trip state unavailable.",
                driver_id,
            )
            active_trip_id = 'unknown'
        if active_trip_id:
            # Driver is busy, remove from geo index but return trip_id for streaming
            redis_client.zrem(geo_key, member)
            logger.debug(
                "Driver %s is on trip %s; streaming location but omitted from nearby.",
                driver_id, active_trip_id,
            )
            return {
                "success": True,
                "message": "Location updated for active trip",
                "active_trip_id": active_trip_id,
                "lng": lng,
                "lat": lat
            }

        # Driver is available, add to the per-vehicle-type geo index
        result = redis_client.geoadd(geo_key, [lng, lat, member])
        if result is not None:
            logger.debug(
                "Driver %s location updated in %s: lng=%s lat=%s",
                driver_id, geo_key, lng, lat,
            )
            return {"success": True, "message": "Location added successfully"}
        else:
            logger.warning(f"Failed to add driver {driver_id} location to geo index")
            return {"success": False, "error": "Failed to add location"}

    except ValueError as e:
        logger.warning(f"Validation error for driver {driver_id}: {str(e)}")
        return {"success": False, "error": str(e)}
    except redis.RedisError as e:
        logger.error(f"Redis error while adding driver {driver_id} location: {str(e)}")
        return {"success": False, "error": "Database operation failed"}
    except Exception as e:
        logger.error(f"Unexpected error adding driver {driver_id} location: {str(e)}")
        return {"success": False, "error": "An unexpected error occurred"}


def nearby_drivers(lng, lat, radius=5000, count=50, vehicle_type=None):
    """
    Search for nearby drivers within a specified radius.
    
    Args:
        lng: Longitude coordinate
        lat: Latitude coordinate
        radius: Search radius in meters (default: 1000)
        count: Maximum number of results (default: 10)
    
    Returns:
        list: List of nearby drivers with distance and coordinates
        None: If operation fails
    """
    if redis_client is None:
        logger.error("Redis client not available for nearby_drivers query")
        return None
    
    try:
        # Validate inputs
        is_valid, error_msg = _validate_coordinates(lng, lat)
        if not is_valid:
            raise ValueError(error_msg)
        # redis-py rejects Decimal outright, and model coordinate fields are
        # Decimal. The validator already proved these are numbers, so coerce here
        # rather than trusting every caller to remember.
        lng, lat = float(lng), float(lat)

        if radius <= 0:
            raise ValueError("Radius must be greater than 0")
        
        if count <= 0:
            raise ValueError("Count must be greater than 0")

        # Query only the requested vehicle type's index. When no type is
        # given (ops/live-map style queries) we union across all of them.
        if vehicle_type:
            keys = [geo_key_for(vehicle_type)]
        else:
            keys = list(redis_client.scan_iter(match=f'{GEO_KEY_PREFIX}*', count=100))

        # Ask the index for more than `count`: entries whose heartbeat lapsed are dropped below,
        # and with count=1 a single stale entry at the front hid every live driver behind it
        # ("No drivers nearby" with a driver online next to the rider, round 16).
        fetch = max(count * 4, 40)
        drivers = []
        for key in keys:
            found = redis_client.geosearch(
                key,
                longitude=lng,
                latitude=lat,
                radius=radius,
                count=fetch,
                unit='m',
                sort='ASC',
                withdist=True,
                withcoord=True,
            ) or []
            drivers.extend(found)

        # Drop anything whose heartbeat has lapsed but that the sweeper has
        # not evicted yet — never hand a dispatcher a ghost.
        live = []
        for entry in drivers:
            member = entry[0] if isinstance(entry, (list, tuple)) else entry
            parts = member.split(':')
            driver_id = parts[1] if len(parts) > 1 else member
            if not redis_client.exists(f'{HEARTBEAT_PREFIX}{driver_id}'):
                continue
            # A driver who switched vehicles keeps a heartbeat, so the old class's entry looked
            # live until a sweep: an Auto rider saw a driver now on a Bike (round 16). Skip it and
            # drop it; the driver's next ping indexes them under the class they drive now.
            # The cache only, never the database: a miss here was a query per driver per wave.
            # Every ping re-fills the cache and a vehicle switch clears it, so a miss is rare
            # and keeps the entry.
            if vehicle_type and len(parts) > 2:
                current = redis_client.get(f'{VEHICLE_TYPE_PREFIX}{driver_id}')
                if current and current != '-' and current != parts[2]:
                    redis_client.zrem(geo_key_for(parts[2]), member)
                    continue
            live.append(entry)

        if len(keys) > 1:
            # Multi-key union is not distance-sorted; restore ASC by distance.
            live.sort(key=lambda e: float(e[1]) if isinstance(e, (list, tuple)) else 0.0)

        # Counts and vehicle type only. The query point is a rider's pickup
        # location; logging it puts a precise position for a named trip into
        # whatever ships the logs, and the counts are the whole diagnostic value.
        # This line is DEBUG, so it is silent at the production default of
        # WARNING -- but an engineer debugging dispatch sets LOG_LEVEL=DEBUG, and
        # that is exactly when every pickup point would start being emitted.
        logger.debug(
            'nearby_drivers: %s live of %s indexed (types=%s)',
            len(live), len(drivers), vehicle_type or 'all',
        )
        return live[:count]

    except ValueError as e:
        logger.warning(f"Validation error in nearby_drivers: {str(e)}")
        return None
    except redis.RedisError as e:
        logger.error(f"Redis error during nearby drivers search: {str(e)}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error during nearby drivers search: {str(e)}")
        return None


def remove_driver(driver_id):
    """
    Remove driver from geospatial index.
    
    Args:
        driver_id: Unique driver identifier
    
    Returns:
        dict: Status and message
    """
    if redis_client is None:
        logger.error("Redis client not available")
        return {"success": False, "error": "Redis connection unavailable"}
    
    try:
        if not driver_id:
            raise ValueError("driver_id cannot be empty")

        # Sweep every vehicle-type index, not just the driver's current one.
        # Keying the removal off the *current* active vehicle orphaned the
        # old member forever whenever a driver switched vehicles.
        removed = 0
        for key in redis_client.scan_iter(match=f'{GEO_KEY_PREFIX}*', count=100):
            for member in (redis_client.zrange(key, 0, -1) or []):
                if member.startswith(f'driver:{driver_id}:'):
                    removed += redis_client.zrem(key, member)
        # Legacy single-key index, for members written by an older build.
        for member in (redis_client.zrange(GEO_KEY, 0, -1) or []):
            if member.startswith(f'driver:{driver_id}:'):
                removed += redis_client.zrem(GEO_KEY, member)

        redis_client.delete(f'{HEARTBEAT_PREFIX}{driver_id}')
        try:
            from servers.live_ops.config import LIVEPOS_PREFIX

            redis_client.delete(f'{LIVEPOS_PREFIX}{driver_id}')
        except Exception:  # noqa: BLE001 - the map's key is best effort
            pass

        if removed > 0:
            logger.info(f"Driver {driver_id} removed from geo index")
            return {"success": True, "message": "Driver removed successfully"}
        else:
            logger.debug(f"Driver {driver_id} not present in geo index")
            return {"success": False, "error": "Driver not found"}

    except ValueError as e:
        logger.warning(f"Validation error for driver {driver_id}: {str(e)}")
        return {"success": False, "error": str(e)}
    except redis.RedisError as e:
        logger.error(f"Redis error while removing driver {driver_id}: {str(e)}")
        return {"success": False, "error": "Database operation failed"}
    except Exception as e:
        logger.error(f"Unexpected error removing driver {driver_id}: {str(e)}")
        return {"success": False, "error": "An unexpected error occurred"}


def get_all_online_drivers():
    """
    Retrieve current coordinates and status for all active/online drivers.

    Returns:
        list: List of dicts with driver_id, lat, lng, status, vehicle_type
    """
    if redis_client is None:
        return []
    drivers = []
    seen_driver_ids = set()
    try:
        for key in redis_client.scan_iter(match=f'{GEO_KEY_PREFIX}*', count=100):
            members = redis_client.zrange(key, 0, -1) or []
            for member in members:
                # member format: driver:<driver_id>:<vehicle_type>
                parts = member.split(':')
                if len(parts) >= 2:
                    driver_id_str = parts[1]
                    try:
                        driver_id = int(driver_id_str)
                    except ValueError:
                        continue
                    if driver_id in seen_driver_ids:
                        continue
                    if not redis_client.exists(f'{HEARTBEAT_PREFIX}{driver_id}'):
                        continue
                    pos = redis_client.geopos(key, member)
                    if pos and pos[0]:
                        lng, lat = pos[0]
                        # Unknown state means skip, not offer. An unavailable
                        # answer used to read as 'online'.
                        try:
                            active_trip_id = get_driver_active_trip(driver_id)
                        except DriverTripStateUnavailable:
                            logger.warning(
                                "Skipping driver %s in nearby search: "
                                "active-trip state unavailable.", driver_id,
                            )
                            continue
                        vehicle_type = parts[2] if len(parts) >= 3 else get_driver_vehicle_type(driver_id)
                        seen_driver_ids.add(driver_id)
                        drivers.append({
                            'driver_id': driver_id,
                            'lat': lat,
                            'lng': lng,
                            'status': 'busy' if active_trip_id else 'online',
                            'active_trip_id': active_trip_id,
                            'vehicle_type': vehicle_type,
                        })
    except Exception as exc:
        logger.error(f"Error fetching online drivers from Redis: {exc}")
    return drivers


def publish_ride_request(ride_id, rider_id, pickup_lng, pickup_lat, destination_lng, destination_lat):
    """
    Publish a ride request to Redis Stream for future analytics.
    
    NOTE: This stream is NOT used for driver notification — drivers are
    notified in real-time via WebSockets (channel_layer.group_send).
    This serves as a write-only log for future use cases such as:
      - Ride request history & audit trail
      - Demand heatmaps & surge pricing analytics
      - Request pattern analysis
    
    Args:
        ride_id: Trip/ride ID
        rider_id: Rider's user ID
        pickup_lng: Pickup longitude
        pickup_lat: Pickup latitude
        destination_lng: Destination longitude
        destination_lat: Destination latitude
    
    Returns:
        dict: Status and message
    """
    if redis_client is None:
        logger.error("Redis client not available for publishing ride request")
        return {"success": False, "error": "Redis connection unavailable"}

    try:
        message_id = redis_client.xadd('ride_requests', {
            'ride_id': str(ride_id),
            'rider_id': str(rider_id),
            'pickup_lng': str(pickup_lng),
            'pickup_lat': str(pickup_lat),
            'destination_lng': str(destination_lng),
            'destination_lat': str(destination_lat),
            'status': 'pending',
        }, maxlen=50000)

        logger.info(f"Ride request {ride_id} published to stream: {message_id}")
        return {"success": True, "message_id": message_id}

    except redis.RedisError as e:
        logger.error(f"Redis error publishing ride request {ride_id}: {str(e)}")
        return {"success": False, "error": "Failed to publish ride request"}
    except Exception as e:
        logger.error(f"Unexpected error publishing ride request {ride_id}: {str(e)}")
        return {"success": False, "error": "An unexpected error occurred"}


def add_rider_ping(rider_id, lng, lat):
    """
    Log a rider's presence to measure demand for dynamic pricing.
    """
    if redis_client is None:
        return False
    try:
        is_valid, _ = _validate_coordinates(lng, lat)
        if not is_valid: return False
        
        member = f'rider:{rider_id}'
        # Add to geo index for spacial querying
        redis_client.geoadd('riders:geo', [lng, lat, member])
        # Set a short TTL (3 minutes) to track freshness
        redis_client.setex(f'active_rider:{rider_id}', 180, '1')
        return True
    except Exception as e:
        logger.error(f"Failed to add rider ping for {rider_id}: {e}")
        return False


def count_nearby_active_riders(lng, lat, radius=3000):
    """
    Count how many unique riders exist within the radius who have 
    pinged the system in the last 3 minutes.
    """
    if redis_client is None:
        return 0
    try:
        is_valid, _ = _validate_coordinates(lng, lat)
        if not is_valid: return 0
        # See nearby_drivers: Decimal coordinates reach here from the pricing
        # path, which reads them off a Trip row.
        lng, lat = float(lng), float(lat)

        riders = redis_client.geosearch(
            'riders:geo',
            longitude=lng,
            latitude=lat,
            radius=radius,
            unit='m'
        )
        if not riders:
            return 0
            
        pipeline = redis_client.pipeline()
        for rider in riders:
            # rider is formatted as "rider:<rider_id>"
            rider_id = rider.split(':')[1]
            pipeline.exists(f'active_rider:{rider_id}')
        
        results = pipeline.execute()
        return sum(results)
    except Exception as e:
        logger.error(f"Failed to count nearby riders: {e}")
        return 0

def get_all_active_drivers():
    """
    Retrieve all driver locations from the geospatial index.
    Returns:
        list of dicts: [{'driver_id': '1', 'vehicle_type': 'car', 'lat': 17.3, 'lng': 78.4}, ...]
    """
    if redis_client is None:
        return []
    try:
        # Walk every per-vehicle-type index. This used to read the single
        # legacy `drivers:geo` key, which nothing writes to any more — the
        # ops live map would have shown an empty city.
        result = []
        seen_driver_ids = set()
        for key in redis_client.scan_iter(match=f'{GEO_KEY_PREFIX}*', count=100):
            members = redis_client.zrange(key, 0, -1)
            if not members:
                continue

            positions = redis_client.geopos(key, *members)

            for member, pos in zip(members, positions, strict=False):
                if pos:
                    # member format: driver:{driver_id}:{vehicle_type}
                    parts = member.split(':')
                    if len(parts) >= 3:
                        driver_id = parts[1]
                        if driver_id in seen_driver_ids:
                            continue
                        if not redis_client.exists(f'{HEARTBEAT_PREFIX}{driver_id}'):
                            continue
                        seen_driver_ids.add(driver_id)
                        result.append({
                            'driver_id': driver_id,
                            'vehicle_type': parts[2],
                            'lng': pos[0],
                            'lat': pos[1],
                        })
        if not result:
            return []

        # Batch-enrich active drivers with DB/vehicle details for ops dashboard
        try:
            from servers.driver.models import Driver
            numeric_ids = [int(item['driver_id']) for item in result if str(item['driver_id']).isdigit()]
            if numeric_ids:
                drivers_qs = Driver.objects.filter(id__in=numeric_ids).select_related(
                    'user_id', 'active_vehicle'
                )
                driver_map = {d.id: d for d in drivers_qs}
                for item in result:
                    did = int(item['driver_id']) if str(item['driver_id']).isdigit() else None
                    driver = driver_map.get(did)
                    if driver:
                        u = driver.user_id
                        v = driver.active_vehicle
                        # An operator is better served by "unknown" than by a
                        # confident "online" that is really a Redis failure.
                        trip_state_known = True
                        try:
                            active_trip_id = get_driver_active_trip(did) if did else None
                        except DriverTripStateUnavailable:
                            active_trip_id = None
                            trip_state_known = False
                        item.update({
                            'driver_name': str(u.full_name or u.phone_number or f'Driver {driver.id}') if u else f'Driver {driver.id}',
                            'phone_number': str(u.phone_number or '') if u else '',
                            'ratings': str(driver.ratings or '0.00'),
                            'vehicle_model': str(v.model if v else ''),
                            'vehicle_number': str(v.vehicle_number if v else ''),
                            'status': (
                                'busy' if active_trip_id
                                else ('online' if trip_state_known else 'unknown')
                            ),
                            'active_trip_id': active_trip_id,
                        })
                    else:
                        item.setdefault('driver_name', f"Driver {item['driver_id']}")
                        item.setdefault('phone_number', '')
                        item.setdefault('ratings', '0.00')
                        item.setdefault('vehicle_model', '')
                        item.setdefault('vehicle_number', '')
                        item.setdefault('status', 'online')
            else:
                for item in result:
                    item.setdefault('driver_name', f"Driver {item['driver_id']}")
                    item.setdefault('phone_number', '')
                    item.setdefault('ratings', '0.00')
                    item.setdefault('vehicle_model', '')
                    item.setdefault('vehicle_number', '')
                    item.setdefault('status', 'online')
        except Exception as enrich_err:
            logger.warning(f"Failed to enrich active drivers with DB details: {enrich_err}")
            for item in result:
                item.setdefault('driver_name', f"Driver {item['driver_id']}")
                item.setdefault('phone_number', '')
                item.setdefault('ratings', '0.00')
                item.setdefault('vehicle_model', '')
                item.setdefault('vehicle_number', '')
                item.setdefault('status', 'online')

        return result
    except Exception as e:
        logger.error(f"Failed to get active drivers: {e}")
        return []

def get_all_active_riders():
    """
    Retrieve all active rider locations.
    """
    if redis_client is None:
        return []
    try:
        members = redis_client.zrange('riders:geo', 0, -1)
        if not members:
            return []
            
        positions = redis_client.geopos('riders:geo', *members)
        
        # Check active status
        pipeline = redis_client.pipeline()
        for member in members:
            # member format: rider:{rider_id}
            parts = member.split(':')
            if len(parts) >= 2:
                rider_id = parts[1]
                pipeline.exists(f'active_rider:{rider_id}')
            else:
                pipeline.exists('invalid_key')
                
        active_statuses = pipeline.execute()
        
        result = []
        for member, pos, is_active in zip(members, positions, active_statuses, strict=False):
            if pos and is_active:
                parts = member.split(':')
                if len(parts) >= 2:
                    result.append({
                        'rider_id': parts[1],
                        'lng': pos[0],
                        'lat': pos[1]
                    })
        return result
    except Exception as e:
        logger.error(f"Failed to get active riders: {e}")
        return []

# --- Maps Proxy Caching & Rate Limiting ---

def check_maps_rate_limit(user_id, limit=100, period=3600, kind='maps'):
    """
    Check if a user has exceeded their Maps API proxy rate limit.
    Uses a simple fixed-window counter, one per kind of call (round 21: a single counter for every
    maps call let search typing use up the hour and then block the fare estimate, so booking stopped).
    """
    if redis_client is None:
        return True  # Fail open if Redis is down
    try:
        key = f"maps_rate_limit:{kind}:{user_id}"
        count = redis_client.incr(key)
        if count == 1:
            redis_client.expire(key, period)
        if count > limit:
            logger.warning(f"User {user_id} exceeded maps rate limit")
            return False
        return True
    except Exception as e:
        logger.error(f"Failed to check maps rate limit for {user_id}: {e}")
        return True

import json

def get_cached_map_data(key):
    """
    Retrieve cached map data from Redis.
    """
    if redis_client is None:
        return None
    try:
        data = redis_client.get(key)
        if data:
            return json.loads(data)
        return None
    except Exception as e:
        logger.error(f"Failed to get cached map data for {key}: {e}")
        return None

def cache_map_data(key, data, ttl_seconds):
    """
    Cache map data in Redis.
    """
    if redis_client is None:
        return False
    try:
        redis_client.setex(key, ttl_seconds, json.dumps(data))
        return True
    except Exception as e:
        logger.error(f"Failed to cache map data for {key}: {e}")
        return False
