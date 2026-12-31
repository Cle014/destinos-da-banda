"""Shared inventory for direct bookings and P1 journey items.

All cooperating writers lock the same product row before checking capacity.
Production must use PostgreSQL; SQLite does not provide row-level lock semantics.
"""
from datetime import timedelta
from functools import wraps

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from .holds import active_direct, active_items, prepare_hold

ACTIVE = ('pending', 'confirmed', 'completed')
PRODUCTS = {
    'accommodation': ('accommodations', 'Accommodation'),
    'destination': ('destinations', 'Destination'),
    'event': ('events', 'Event'),
    'guide': ('guides', 'GuiaTuristico'),
}


class InventoryError(ValidationError):
    pass


def _model(app, model):
    return apps.get_model(app, model)


def lock_products(keys):
    """Use stable ordering when acquiring multiple locks in one transaction."""
    locked = {}
    for kind, pk in sorted(set(keys)):
        obj = _model(*PRODUCTS[kind]).objects.select_for_update().filter(pk=pk).first()
        if obj is None:
            raise InventoryError('O serviço deixou de estar disponível.')
        locked[kind, pk] = obj
    return locked


def _items(kind, pk, exclude_item=None):
    qs = active_items(_model('accommodations', 'TripOrderItem').objects.filter(
        item_type=kind, item_id=pk,
    ))
    if exclude_item:
        qs = qs.exclude(pk=exclude_item)
    return qs


def _legacy_overlap(kind, pk, start=None, end=None, exclude_item=None):
    qs = _items(kind, pk, exclude_item).filter(inventory_managed=False)
    if start and end:
        qs = qs.filter(order__start_date__lt=end, order__end_date__gt=start)
    return qs.exists()


def available_rooms(acc, start, end, room=None, exclude_booking=None, exclude_item=None):
    if not acc.is_active or acc.is_demo or end <= start:
        return 0
    if (end - start).days > 365 or _legacy_overlap('accommodation', acc.pk, start, end, exclude_item):
        return 0
    if room and (not room.is_active or room.accommodation_id != acc.pk):
        return 0
    if not room and acc.room_types.exists():
        # A property configured with room types MUST allocate a specific type.
        return 0
    total = room.total_units if room else acc.total_units
    bookings = active_direct(acc.bookings.filter(check_in__lt=end, check_out__gt=start))
    if room:
        # Older unallocated bookings conservatively consume capacity of each type.
        bookings = bookings.filter(Q(room_type=room) | Q(room_type__isnull=True))
    if exclude_booking:
        bookings = bookings.exclude(pk=exclude_booking)
    direct = list(bookings.values_list('check_in', 'check_out', 'units_reserved'))
    items = _items('accommodation', acc.pk, exclude_item).filter(
        inventory_managed=True, inventory_start__lt=end, inventory_end__gt=start,
    )
    if room:
        items = items.filter(Q(inventory_room_type=room) | Q(inventory_room_type__isnull=True))
    held = list(items.values_list('inventory_start', 'inventory_end', 'inventory_units'))
    peak = max((sum(units for a, b, units in direct + held if a <= start + timedelta(days=i) < b)
                for i in range((end - start).days)), default=0)
    return max(0, total - peak)


def available_visits(dest, day, exclude_booking=None, exclude_item=None):
    if dest.is_demo or dest.status != 'published' or _legacy_overlap('destination', dest.pk, day, day + timedelta(days=1), exclude_item):
        return 0
    qs = active_direct(dest.visit_bookings.filter(visit_date=day))
    if exclude_booking:
        qs = qs.exclude(pk=exclude_booking)
    direct = qs.aggregate(n=Sum('participants_count'))['n'] or 0
    held = _items('destination', dest.pk, exclude_item).filter(
        inventory_managed=True, inventory_start=day,
    ).aggregate(n=Sum('inventory_units'))['n'] or 0
    return max(0, dest.max_visitors - direct - held)


def available_event(event, exclude_booking=None, exclude_item=None):
    if event.is_demo or event.status == 'finished' or _legacy_overlap('event', event.pk, exclude_item=exclude_item):
        return 0
    qs = active_direct(event.tour_bookings.all())
    if exclude_booking:
        qs = qs.exclude(pk=exclude_booking)
    direct = qs.aggregate(n=Sum('participants_count'))['n'] or 0
    held = _items('event', event.pk, exclude_item).filter(
        inventory_managed=True,
    ).aggregate(n=Sum('inventory_units'))['n'] or 0
    # Unknown/zero capacity is not an unlimited quota.
    return max(0, event.max_participants - direct - held)


def event_date_valid(event, day):
    return event.start_date <= day <= (event.end_date or event.start_date)


def direct_reservation(kind, parent_field):
    """Apply to model saves, including dashboard/admin saves, not raw fixture loading.

    Bulk writes bypass Django models and are intentionally outside this API.
    """
    def decorate(save):
        @wraps(save)
        def wrapped(obj, *args, **kwargs):
            with transaction.atomic():
                pk = getattr(obj, parent_field + '_id')
                keys = [(kind, pk)]
                if obj.pk:
                    old_pk = type(obj).objects.filter(pk=obj.pk).values_list(parent_field + '_id', flat=True).first()
                    if old_pk and old_pk != pk:
                        keys.append((kind, old_pk))
                parent = lock_products(keys)[kind, pk]
                old = type(obj).objects.select_for_update().filter(pk=obj.pk).first() if obj.pk else None
                if old and getattr(old, parent_field + '_id') not in {k[1] for k in keys}:
                    raise InventoryError('O recurso foi alterado simultaneamente; tente novamente.')
                prepare_hold(obj, old, kwargs)
                if obj.status in ACTIVE:
                    if kind == 'accommodation':
                        room = None
                        if obj.room_type_id:
                            room = parent.room_types.select_for_update().filter(pk=obj.room_type_id, is_active=True).first()
                            if room is None:
                                raise InventoryError('Tipologia de quarto inválida.')
                        capacity = room.capacity_guests if room else parent.max_guests
                        if (not obj.check_in or not obj.check_out or not 1 <= obj.units_reserved <= 10
                                or not 1 <= obj.guests_count <= capacity * obj.units_reserved
                                or obj.units_reserved > available_rooms(parent, obj.check_in, obj.check_out,
                                                                         room, exclude_booking=obj.pk)):
                            raise InventoryError('Alojamento sem disponibilidade para estas datas, tipologia ou capacidade.')
                        # The locked row is authoritative for pricing.
                        obj.accommodation = parent
                        obj.room_type = room
                    elif kind == 'destination':
                        if not obj.visit_date or not 1 <= obj.participants_count <= available_visits(parent, obj.visit_date, obj.pk):
                            raise InventoryError('O destino não tem vagas suficientes para esta data.')
                        obj.destination = parent
                    elif kind == 'event':
                        obj.selected_date = obj.selected_date or parent.start_date
                        if not event_date_valid(parent, obj.selected_date) or not 1 <= obj.participants_count <= available_event(parent, obj.pk):
                            raise InventoryError('Evento sem vagas ou data fora da programação.')
                        obj.event = parent
                return save(obj, *args, **kwargs)
        return wrapped
    return decorate


def allocate_item(item, product):
    """Allocate a concrete inventory hold and exact database price, never a browser quote."""
    from decimal import Decimal
    order = item.order
    start = order.start_date
    end = order.end_date
    days = (end - start).days
    if not 1 <= days <= 14 or not 1 <= order.travelers_count <= 20:
        raise InventoryError('Período ou número de viajantes inválido.')
    if getattr(product, 'is_demo', False) or getattr(product, 'province', getattr(product, 'provincia', None)) != order.province:
        raise InventoryError('Serviço não disponível para esta província.')
    item.item_slug = product.slug
    if item.day_number < 1 or item.day_number > days:
        raise InventoryError('Dia do itinerário inválido.')
    day = start + timedelta(days=item.day_number - 1)
    item.inventory_start = day
    item.inventory_end = day + timedelta(days=1)
    item.inventory_room_type = None
    item.inventory_units = order.travelers_count
    if item.item_type == 'accommodation':
        item.inventory_start, item.inventory_end = start, end
        # Preserve the property model; room assignments are explicit and priced by room.
        candidates = list(product.room_types.select_for_update().filter(is_active=True).order_by('price_per_night_aoa', 'pk'))
        if not candidates and product.room_types.exists():
            raise InventoryError('Não há tipologias activas neste alojamento.')
        chosen = None
        for room in candidates or [None]:
            capacity = room.capacity_guests if room else product.max_guests
            if capacity <= 0:
                continue
            units = (order.travelers_count + capacity - 1) // capacity
            if available_rooms(product, start, end, room, exclude_item=item.pk) >= units:
                chosen = (room, units)
                break
        if chosen is None:
            raise InventoryError('Alojamento sem unidades suficientes para toda a jornada.')
        room, units = chosen
        item.inventory_room_type = room
        item.inventory_units = units
        item.quantity = days
        item.unit_price_aoa = (room.price_per_night_aoa if room else product.price_per_night_aoa) * units
        item.title = (f'{product.name} — {room.name if room else "unidade"} × {units}')[:200]
    elif item.item_type == 'event':
        if not event_date_valid(product, day) or available_event(product, exclude_item=item.pk) < order.travelers_count:
            raise InventoryError('Evento sem capacidade para o dia previsto.')
        item.quantity = order.travelers_count
        item.unit_price_aoa = Decimal(0) if product.is_free else product.price_aoa
    elif item.item_type == 'destination':
        if available_visits(product, day, exclude_item=item.pk) < order.travelers_count:
            raise InventoryError('Destino sem capacidade para o dia previsto.')
        item.quantity = order.travelers_count
        item.unit_price_aoa = product.entry_fee_min_aoa or Decimal(0)
    elif item.item_type == 'guide':
        item.inventory_start, item.inventory_end = start, end
        item.inventory_units = 1
        if (not product.activo or _legacy_overlap('guide', product.pk, start, end, item.pk)
                or _items('guide', product.pk, item.pk).filter(inventory_managed=True, inventory_start__lt=end, inventory_end__gt=start).exists()):
            raise InventoryError('Guia indisponível para o período completo.')
        item.quantity = days
        item.unit_price_aoa = product.preco_dia_aoa or Decimal(0)
    if not item.unit_price_aoa.is_finite() or item.unit_price_aoa < 0 or item.unit_price_aoa * item.quantity > Decimal('9999999999.99'):
        raise InventoryError('Valor de serviço fora dos limites.')
    item.inventory_managed = True


def validate_item_hold(item, product):
    """Confirm that an existing allocation still fits without re-pricing it."""
    if not item.inventory_managed or not item.inventory_start or not item.inventory_end:
        raise InventoryError('Reserva histórica: reconcilie a alocação antes de confirmar.')
    start, end = item.inventory_start, item.inventory_end
    if item.item_type == 'accommodation':
        room = product.room_types.filter(pk=item.inventory_room_type_id).first() if item.inventory_room_type_id else None
        cap = room.capacity_guests if room else product.max_guests
        if (item.inventory_room_type_id and not room or item.inventory_units * cap < item.order.travelers_count
                or available_rooms(product, start, end, room, exclude_item=item.pk) < item.inventory_units):
            raise InventoryError('Alojamento não consegue confirmar a alocação.')
    elif item.item_type == 'destination':
        if available_visits(product, start, exclude_item=item.pk) < item.inventory_units:
            raise InventoryError('Destino não consegue confirmar a alocação.')
    elif item.item_type == 'event':
        if not event_date_valid(product, start) or available_event(product, exclude_item=item.pk) < item.inventory_units:
            raise InventoryError('Evento não consegue confirmar a alocação.')
    elif item.item_type == 'guide':
        if (not product.activo or product.is_demo
                or _legacy_overlap('guide', product.pk, start, end, item.pk)
                or _items('guide', product.pk, item.pk).filter(inventory_managed=True, inventory_start__lt=end, inventory_end__gt=start).exists()):
            raise InventoryError('Guia não consegue confirmar a alocação.')
