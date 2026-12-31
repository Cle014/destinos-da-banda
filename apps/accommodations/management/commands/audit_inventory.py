"""Read-only reconciliation report: issue types and internal IDs, never contact data."""
from collections import Counter, defaultdict
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from apps.accommodations.holds import active_direct, active_items
from apps.accommodations.models import Accommodation, Booking, TripOrderItem
from apps.destinations.models import Destination, DestinationVisitBooking
from apps.events.models import Event, EventBooking
from apps.guides.models import GuiaTuristico


def peak(intervals):
    events = Counter()
    for start, end, units in intervals:
        if start and end and end > start:
            events[start] += units
            events[end] -= units
    occupancy = high = 0
    for date in sorted(events):
        occupancy += events[date]
        high = max(high, occupancy)
    return high


class Command(BaseCommand):
    help = 'Read-only, bounded catalogue and inventory reconciliation report (internal IDs only).'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=1000, help='Resources per category; maximum 5000.')

    def handle(self, *args, **opts):
        limit = opts['limit']
        if not 1 <= limit <= 5000:
            raise CommandError('Limit must be 1-5000.')
        now = timezone.now()
        today = timezone.localdate()
        issues = 0
        def issue(code, pk):
            nonlocal issues
            issues += 1
            self.stdout.write(f'{code}: id={pk}')
        def bounded(qs, kind):
            rows=list(qs.order_by('pk')[:limit+1])
            if len(rows)>limit:
                self.stdout.write(f'{kind}: partial scan (limit={limit})')
            return rows[:limit]
        items=active_items(TripOrderItem.objects.all(), now)
        for item in bounded(items.filter(inventory_managed=False, order__end_date__gt=today),'legacy'):
            issue('legacy_journey_requires_allocation',item.pk)
        for item in bounded(items.filter(inventory_managed=True,inventory_end__gt=today),'managed'):
            models={'accommodation':Accommodation,'event':Event,'destination':Destination,'guide':GuiaTuristico}
            model=models.get(item.item_type)
            if not model or not model.objects.filter(pk=item.item_id).exists():
                issue('missing_journey_resource',item.pk)
        for acc in bounded(Accommodation.objects.all(),'accommodation'):
            direct=active_direct(acc.bookings.filter(check_out__gt=today),now)
            allocated=items.filter(item_type='accommodation',item_id=acc.pk,inventory_managed=True,inventory_end__gt=today)
            rooms=list(acc.room_types.all())
            if rooms and (direct.filter(room_type__isnull=True).exists() or allocated.filter(inventory_room_type__isnull=True).exists()):
                issue('unallocated_room_type',acc.pk)
            for room in rooms or [None]:
                d=direct
                a=allocated
                if room:
                    d=d.filter(Q(room_type=room)|Q(room_type__isnull=True))
                    a=a.filter(Q(inventory_room_type=room)|Q(inventory_room_type__isnull=True))
                intervals=list(d.values_list('check_in','check_out','units_reserved'))+list(a.values_list('inventory_start','inventory_end','inventory_units'))
                if peak(intervals) > (room.total_units if room else acc.total_units):
                    issue('room_overcapacity' if room else 'property_overcapacity',room.pk if room else acc.pk)
        for event in bounded(Event.objects.filter(Q(end_date__gte=today)|Q(end_date__isnull=True,start_date__gte=today)),'event'):
            d=active_direct(event.tour_bookings.all(),now)
            a=items.filter(item_type='event',item_id=event.pk,inventory_managed=True)
            if sum(d.values_list('participants_count',flat=True))+sum(a.values_list('inventory_units',flat=True)) > event.max_participants:
                issue('event_overcapacity',event.pk)
            last=event.end_date or event.start_date
            if d.exclude(selected_date__range=(event.start_date,last)).exists() or a.exclude(inventory_start__range=(event.start_date,last)).exists():
                issue('event_date_mismatch',event.pk)
        for dest in bounded(Destination.objects.all(),'destination'):
            daily=Counter()
            for day,qty in active_direct(dest.visit_bookings.filter(visit_date__gte=today),now).values_list('visit_date','participants_count'):
                daily[day]+=qty
            for day,qty in items.filter(item_type='destination',item_id=dest.pk,inventory_managed=True,inventory_start__gte=today).values_list('inventory_start','inventory_units'):
                daily[day]+=qty
            if any(qty>dest.max_visitors for qty in daily.values()):
                issue('destination_overcapacity',dest.pk)
        for guide in bounded(GuiaTuristico.objects.all(),'guide'):
            if peak(items.filter(item_type='guide',item_id=guide.pk,inventory_managed=True,inventory_end__gt=today)
                    .values_list('inventory_start','inventory_end','inventory_units'))>1:
                issue('guide_overlap',guide.pk)
        for model in (Booking,DestinationVisitBooking,EventBooking,TripOrderItem):
            qs=model.objects.filter(status='pending',hold_expires_at__isnull=True,hold_expired_at__isnull=True)
            if model==TripOrderItem:
                qs=qs.filter(inventory_managed=True,order__payment_status='awaiting',order__payment_intent__isnull=True)
            self.stdout.write(f'{model._meta.label_lower} pending_without_deadline={qs.count()}')
        self.stdout.write(f'READ_ONLY issues={issues}; reconcile affected records manually before resuming sale.')
