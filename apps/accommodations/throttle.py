"""Bound attempts to reserve inventory through public endpoints."""
from django.conf import settings
from django.core.cache import cache


def reservation_rate_limited(request, channel):
    key = f"reserve:{channel}:{request.META.get('REMOTE_ADDR', 'unknown')}"
    timeout = settings.BOOKING_RATE_LIMIT_SECONDS
    if cache.add(key, 1, timeout):
        return False
    try:
        return cache.incr(key) > settings.BOOKING_MAX_PER_IP
    except ValueError:
        # Races at expiration must not become unlimited requests.
        return not cache.add(key, 1, timeout)
