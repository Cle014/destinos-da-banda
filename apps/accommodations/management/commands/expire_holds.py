"""Bounded, repeatable hold reconciliation; preview unless --apply is explicit."""
from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accommodations.inventory import lock_products
from apps.accommodations.models import Booking, TripOrder, TripOrderItem
from apps.destinations.models import DestinationVisitBooking
from apps.events.models import EventBooking


class Command(BaseCommand):
    help = 'Preview or expire eligible provisional holds without changing confirmed or protected reservations.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write changes; default is preview.')
        parser.add_argument('--limit', type=int, default=500, help='Limit per reservation type (1-5000).')
        parser.add_argument('--enroll-existing', action='store_true',
                            help='After independent review, give undated eligible holds a new grace period; never auto-enroll legacy journey items.')

    def handle(self, *args, **options):
        limit = options['limit']
        if not 1 <= limit <= 5000:
            raise CommandError('Limit must be 1-5000.')
        now = timezone.now()
        enroll = options['enroll_existing']
        apply = options['apply']
        criteria = {'hold_expires_at__isnull': True} if enroll else {'hold_expires_at__lte': now}
        total = 0
        for model, kind, field in (
            (Booking, 'accommodation', 'accommodation_id'),
            (EventBooking, 'event', 'event_id'),
            (DestinationVisitBooking, 'destination', 'destination_id'),
        ):
            rows = list(model.objects.filter(status='pending', hold_expired_at__isnull=True, **criteria)
                        .order_by('pk').values_list('pk', field)[:limit])
            changed = 0
            for pk, product_id in rows:
                if not apply:
                    changed += 1
                    continue
                with transaction.atomic():
                    lock_products([(kind, product_id)])
                    obj = model.objects.select_for_update().filter(pk=pk, status='pending',
                        hold_expired_at__isnull=True, **{field: product_id}, **criteria).first()
                    if obj is None:
                        continue
                    if enroll:
                        model.objects.filter(pk=pk).update(hold_expires_at=now + timedelta(hours=settings.HOLD_TTL_HOURS))
                    else:
                        obj.status = 'cancelled'
                        obj.save(update_fields=['status'])
                    changed += 1
            total += changed
            self.stdout.write(f'{model._meta.label_lower}: {changed}')
        eligible = TripOrderItem.objects.filter(status='pending', inventory_managed=True,
            hold_expired_at__isnull=True, order__payment_status='awaiting', order__payment_intent__isnull=True, **criteria)
        rows = list(eligible.order_by('order_id', 'pk').values_list('order_id', 'pk')[:limit])
        changed = 0
        for order_id, item_id in rows:
            if not apply:
                changed += 1
                continue
            with transaction.atomic():
                order = TripOrder.objects.select_for_update().filter(pk=order_id).first()
                if order is None or order.payment_status != 'awaiting' or hasattr(order, 'payment_intent'):
                    continue
                item = TripOrderItem.objects.select_for_update().filter(pk=item_id, order=order, status='pending',
                    inventory_managed=True, hold_expired_at__isnull=True, **criteria).first()
                if item is None:
                    continue
                if enroll:
                    TripOrderItem.objects.filter(pk=item_id).update(hold_expires_at=now + timedelta(hours=settings.HOLD_TTL_HOURS))
                else:
                    item.status = 'cancelled'
                    item.save(update_fields=['status'])
                    order.recalculate_state()
                changed += 1
        total += changed
        self.stdout.write(f'accommodations.triporderitem: {changed}')
        self.stdout.write(f'{"APPLIED" if apply else "PREVIEW"}: {total} {"enrolled" if enroll else "expired"}')
