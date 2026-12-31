"""A reference is an identifier, never an authorization credential."""

import logging

from django.http import Http404

audit_log = logging.getLogger("apps.security")

SESSION_KEY = 'owned_reservation_ids'
MAX_SESSION_RESERVATIONS = 50


def customer_for(request):
    user = request.user
    return user if user.is_authenticated and user.is_active else None


def reservation_key(reservation):
    return f'{reservation._meta.label_lower}:{reservation.pk}:{reservation.reference_code}'


def remember_guest_reservation(request, reservation):
    """Keep guest access on the server-side session that created the record."""
    if reservation.customer_id is not None:
        return
    keys = request.session.get(SESSION_KEY, [])
    key = reservation_key(reservation)
    request.session[SESSION_KEY] = ([k for k in keys if k != key] + [key])[-MAX_SESSION_RESERVATIONS:]


def owns_reservation(request, reservation):
    user = customer_for(request)
    if reservation.customer_id is not None:
        return user is not None and user.pk == reservation.customer_id
    return reservation_key(reservation) in request.session.get(SESSION_KEY, [])


def staff_permission(request, reservation, action='view'):
    user = customer_for(request)
    opts = reservation._meta
    return bool(user and user.is_staff and user.has_perm(f'{opts.app_label}.{action}_{opts.model_name}'))


def require_reservation_access(request, reservation, *, allow_staff=False):
    if not owns_reservation(request, reservation) and not (
        allow_staff and staff_permission(request, reservation)
    ):
        audit_log.warning('reservation_access_denied model=%s object_id=%s user_id=%s',
                          reservation._meta.label_lower, reservation.pk, getattr(request.user, 'pk', None))
        raise Http404('Reserva não encontrada.')
    return reservation
