"""Reservation lifetime semantics shared by direct bookings and journey holds."""
from datetime import timedelta
from django.conf import settings
from django.utils import timezone

ACTIVE = ('pending', 'confirmed', 'completed')


def active_direct(qs, now=None):
    now = now or timezone.now()
    return qs.filter(status__in=ACTIVE).exclude(
        status='pending', hold_expires_at__lte=now,
    )


def active_items(qs, now=None):
    now = now or timezone.now()
    # Financially protected and legacy holds are never silently released.
    return qs.filter(status__in=ACTIVE).exclude(
        status='pending', inventory_managed=True, hold_expires_at__lte=now,
        order__payment_status='awaiting', order__payment_intent__isnull=True,
    )


def hold_elapsed(obj, now=None):
    return bool(obj.hold_expired_at or (
        obj.status == 'pending' and obj.hold_expires_at and obj.hold_expires_at <= (now or timezone.now())
    ))


def prepare_hold(obj, old, kwargs, *, managed=True, protected=False):
    """Call with the same resource lock as inventory validation.

    Existing, undated rows are deliberately not enrolled by a schema migration.
    Expired holds cannot be reactivated from a stale request.
    """
    from .inventory import InventoryError
    now = timezone.now()
    # Values on a stale instance are not authoritative.
    if old:
        if kwargs.get('update_fields') is not None and 'status' not in kwargs['update_fields']:
            obj.status = old.status
        obj.hold_expires_at = old.hold_expires_at
        obj.hold_expired_at = old.hold_expired_at
        if obj.status in ACTIVE and (
            old.hold_expired_at or (managed and not protected and hold_elapsed(old, now))
        ):
            raise InventoryError('O prazo deste pedido expirou. Crie um novo pedido.')
    if managed and obj.status == 'pending' and (old is None or old.status != 'pending'):
        obj.hold_expires_at = now + timedelta(hours=settings.HOLD_TTL_HOURS)
        obj.hold_expired_at = None
    elif obj.status == 'cancelled' and old and managed and not protected and hold_elapsed(old, now):
        obj.hold_expired_at = now
    if kwargs.get('update_fields') is not None:
        kwargs['update_fields'] = set(kwargs['update_fields']) | {'hold_expires_at', 'hold_expired_at'}
