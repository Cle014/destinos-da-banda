"""Conservative catalog guards; do not silently invalidate existing allocations."""
from functools import wraps
from django.apps import apps
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from .holds import active_direct, active_items
from .inventory import InventoryError, lock_products, PRODUCTS


def future_holds(kind, pk):
    today = timezone.localdate()
    items = active_items(apps.get_model('accommodations', 'TripOrderItem').objects.filter(
        item_type=kind, item_id=pk))
    items = items.filter(Q(inventory_managed=True, inventory_end__gt=today) |
                         Q(inventory_managed=False, order__end_date__gt=today))
    if items.exists():
        return True
    mapping = {
        'accommodation': ('accommodations', 'Booking', 'accommodation_id', Q(check_out__gt=today)),
        'event': ('events', 'EventBooking', 'event_id', Q(selected_date__gte=today) | Q(selected_date__isnull=True)),
        'destination': ('destinations', 'DestinationVisitBooking', 'destination_id', Q(visit_date__gte=today)),
    }
    if kind not in mapping:
        return False
    app, model, field, dates = mapping[kind]
    return active_direct(apps.get_model(app, model).objects.filter(dates, **{field: pk})).exists()


def guard_catalog(kind):
    """Reject capacity reductions and schedule/location changes while future holds exist.

    Increasing capacity, updating prices, and pausing new sales remain allowed.
    Operators must explicitly reconcile existing holds before destructive changes.
    """
    reductions = {'accommodation': ('total_units', 'max_guests'), 'destination': ('max_visitors',),
                  'event': ('max_participants',), 'guide': ()}
    def decorate(save):
        @wraps(save)
        def guarded(obj, *args, **kwargs):
            if not obj.pk:
                return save(obj, *args, **kwargs)
            with transaction.atomic():
                old = lock_products([(kind, obj.pk)])[kind, obj.pk]
                fields = kwargs.get('update_fields')
                def changed(name):
                    return (fields is None or name in fields) and getattr(obj, name) != getattr(old, name)
                smaller = any(changed(name) and getattr(obj, name) < getattr(old, name) for name in reductions[kind])
                place = 'provincia' if kind == 'guide' else 'province'
                reschedule = kind == 'event' and any(changed(f) for f in ('start_date', 'end_date'))
                if (smaller or changed(place) or reschedule) and future_holds(kind, obj.pk):
                    raise InventoryError('Existem reservas futuras: reconcilie-as antes de reduzir a capacidade ou alterar datas/província.')
                return save(obj, *args, **kwargs)
        return guarded
    return decorate


def guard_room_type(save):
    @wraps(save)
    def guarded(obj, *args, **kwargs):
        with transaction.atomic():
            old_parent = type(obj).objects.filter(pk=obj.pk).values_list('accommodation_id', flat=True).first() if obj.pk else None
            keys = [('accommodation', obj.accommodation_id)]
            if old_parent:
                keys.append(('accommodation', old_parent))
            lock_products(keys)
            old = type(obj).objects.select_for_update().filter(pk=obj.pk).first() if obj.pk else None
            if old and old.accommodation_id not in {pk for _, pk in keys}:
                raise InventoryError('Tipologia alterada simultaneamente; tente novamente.')
            if old:
                if old.accommodation_id != obj.accommodation_id:
                    # Historical reservations must not move with a room type.
                    if old.bookings.exists() or old.journey_items.exists():
                        raise InventoryError('Tipologia com histórico não pode ser transferida.')
                    if future_holds('accommodation', obj.accommodation_id):
                        raise InventoryError('Reconcilie as reservas do alojamento de destino.')
                if (obj.total_units < old.total_units or obj.capacity_guests < old.capacity_guests) and future_holds('accommodation', old.accommodation_id):
                    raise InventoryError('Reconcilie as reservas futuras antes de reduzir a tipologia.')
            elif not type(obj).objects.filter(accommodation_id=obj.accommodation_id).exists() and future_holds('accommodation', obj.accommodation_id):
                raise InventoryError('A primeira tipologia requer reconciliação das reservas existentes.')
            return save(obj, *args, **kwargs)
    return guarded


def protect_journey_history(sender, instance, **kwargs):
    """Guard generic journey references even on QuerySet and cascaded deletes."""
    kind = next((kind for kind, (app, model) in PRODUCTS.items()
                 if sender._meta.label_lower == f'{app}.{model.lower()}'), None)
    if kind is None:
        return
    # pre_delete is emitted inside Django's deletion transaction.
    lock_products([(kind, instance.pk)])
    history = apps.get_model('accommodations', 'TripOrderItem').objects.filter(item_type=kind, item_id=instance.pk)
    if history.exists():
        raise ProtectedError('Serviço com histórico de jornadas; desactive em vez de eliminar.', list(history[:10]))


def connect_catalog_signals():
    from django.db.models.signals import pre_delete
    for kind, (app, model) in PRODUCTS.items():
        pre_delete.connect(protect_journey_history, sender=apps.get_model(app, model),
                           dispatch_uid=f'catalog-history-{kind}')
