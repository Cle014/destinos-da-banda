import datetime
from io import StringIO
from decimal import Decimal

from django.core.management import call_command
from django.db.models.deletion import ProtectedError
from django.test import TestCase, override_settings
from django.utils import timezone

from .inventory import InventoryError
from .models import Booking, PaymentIntent, RoomType, TripOrderItem
from .tests import SetupInventory


@override_settings(HOLD_TTL_HOURS=24)
class HoldLifecycleTests(SetupInventory, TestCase):
    def setUp(self):
        self.make_data()

    def expire(self, obj):
        type(obj).objects.filter(pk=obj.pk).update(hold_expires_at=timezone.now()-datetime.timedelta(seconds=1))
        obj.refresh_from_db()

    def test_new_direct_deadline_no_renewal_and_expired_capacity(self):
        before=timezone.now()
        booking=self.booking()
        self.assertGreaterEqual(booking.hold_expires_at,before+datetime.timedelta(hours=24))
        deadline=booking.hold_expires_at
        booking.special_requests='Ensaio';booking.save(update_fields=['special_requests'])
        booking.refresh_from_db();self.assertEqual(booking.hold_expires_at,deadline)
        self.expire(booking)
        self.assertEqual(self.acc.get_available_units_for_period(self.start,self.end),1)
        booking.status='confirmed'
        with self.assertRaises(InventoryError):
            booking.save(update_fields=['status'])
        self.booking()

    def test_management_command_preview_apply_idempotence_and_terminal(self):
        booking=self.booking()
        self.expire(booking)
        out=StringIO()
        call_command('expire_holds',stdout=out)
        booking.refresh_from_db();self.assertEqual(booking.status,'pending')
        self.assertIn('PREVIEW: 1 expired',out.getvalue())
        out=StringIO();call_command('expire_holds',apply=True,stdout=out)
        booking.refresh_from_db();self.assertEqual(booking.status,'cancelled')
        self.assertIsNotNone(booking.hold_expired_at)
        self.assertIn('APPLIED: 1 expired',out.getvalue())
        out=StringIO();call_command('expire_holds',apply=True,stdout=out)
        self.assertIn('APPLIED: 0 expired',out.getvalue())
        booking.status='pending'
        with self.assertRaises(InventoryError):
            booking.save(update_fields=['status'])

    def test_journey_cancel_and_recalculate_no_financial_action(self):
        order=self.order()
        item=self.item(order,'destination',self.dest)
        self.expire(item)
        self.assertEqual(self.dest.get_available_visit_spots(self.start),2)
        call_command('expire_holds',apply=True,stdout=StringIO())
        item.refresh_from_db();order.refresh_from_db()
        self.assertEqual(item.status,'cancelled')
        self.assertIsNotNone(item.hold_expired_at)
        self.assertEqual(order.status,'cancelled')
        self.assertEqual(order.total_aoa,Decimal('0.00'))
        self.assertEqual(order.payment_status,'awaiting')

    def test_event_visit_expire_but_confirmed_preserved(self):
        event=self.event_booking()
        visit=self.visit(status='confirmed')
        self.expire(event);self.expire(visit)
        call_command('expire_holds',apply=True,stdout=StringIO())
        event.refresh_from_db();visit.refresh_from_db()
        self.assertEqual(event.status,'cancelled');self.assertEqual(visit.status,'confirmed')
        self.assertEqual(self.event.available_spots,2)

    def test_protected_and_historical_items_unchanged(self):
        order=self.order();item=self.item(order,'destination',self.dest);self.expire(item)
        # Represents an inconsistent order with actual financial evidence; never release automatically.
        PaymentIntent.objects.create(order=order,provider='test',external_id='test-only',amount=Decimal('200.50'))
        self.assertEqual(self.dest.get_available_visit_spots(self.start),0)
        legacy=TripOrderItem.objects.create(order=self.order(),item_type='guide',item_id=self.guide.pk,title='Legacy')
        booking=self.booking()
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=None)
        call_command('expire_holds',apply=True,stdout=StringIO())
        item.refresh_from_db();legacy.refresh_from_db();booking.refresh_from_db()
        self.assertEqual(item.status,'pending')
        self.assertEqual(legacy.status,'pending');self.assertIsNone(legacy.hold_expires_at)
        self.assertIsNone(booking.hold_expires_at)
        call_command('expire_holds',apply=True,enroll_existing=True,stdout=StringIO())
        booking.refresh_from_db();legacy.refresh_from_db()
        self.assertIsNotNone(booking.hold_expires_at)
        self.assertIsNone(legacy.hold_expires_at)

    def test_stale_item_confirmation_rejected(self):
        item=self.item(self.order(),'destination',self.dest)
        stale=TripOrderItem.objects.get(pk=item.pk)
        self.expire(item)
        stale.status='confirmed'
        with self.assertRaises(InventoryError):
            stale.save(update_fields=['status'])


class CatalogGuardTests(SetupInventory, TestCase):
    def setUp(self):
        self.make_data()

    def test_capacity_reduction_blocks_and_increase_allowed(self):
        self.booking()
        self.acc.total_units=0
        with self.assertRaises(InventoryError):
            self.acc.save(update_fields=['total_units'])
        self.acc.total_units=2
        self.acc.save(update_fields=['total_units'])
        self.assertEqual(self.acc.total_units,2)
        with self.assertRaises(InventoryError):
            RoomType.objects.create(accommodation=self.acc,name='New type',total_units=1,price_per_night_aoa=10)

    def test_event_rescheduling_with_hold_blocked(self):
        self.event_booking()
        self.event.start_date+=datetime.timedelta(days=1)
        with self.assertRaises(InventoryError):
            self.event.save(update_fields=['start_date'])

    def test_deletion_with_direct_or_generic_history_blocked(self):
        direct=self.booking(status='cancelled')
        with self.assertRaises(ProtectedError):
            self.acc.delete()
        self.item(self.order(),'guide',self.guide)
        with self.assertRaises(ProtectedError):
            type(self.guide).objects.filter(pk=self.guide.pk).delete()

    def test_audit_is_read_only_and_detects_capacity_bypass(self):
        self.booking()
        type(self.acc).objects.filter(pk=self.acc.pk).update(total_units=0)
        out=StringIO()
        call_command('audit_inventory',stdout=out)
        self.assertIn(f'property_overcapacity: id={self.acc.pk}',out.getvalue())
        self.acc.refresh_from_db()
        self.assertEqual(self.acc.total_units,0)


    def test_public_event_and_visit_guest_ownership(self):
        from apps.accommodations.access import SESSION_KEY, reservation_key
        from apps.events.models import EventBooking
        from apps.destinations.models import DestinationVisitBooking
        from django.urls import reverse
        from django.contrib.auth import get_user_model
        event_data={'participant_name':'Demo','participant_email':'demo@example.invalid','participant_phone':'+244000000000',
                    'selected_date':self.start.isoformat(),'participants_count':1}
        visit_data={'visitor_name':'Demo','visitor_email':'demo@example.invalid','visitor_phone':'+244000000000',
                    'visit_date':self.start.isoformat(),'participants_count':1}
        self.assertEqual(self.client.post(reverse('events:book',args=[self.event.slug]),event_data).status_code,302)
        self.assertEqual(self.client.post(reverse('destinations:visit_book',args=[self.dest.slug]),visit_data).status_code,302)
        e=EventBooking.objects.get();v=DestinationVisitBooking.objects.get()
        self.assertIn(reservation_key(e),self.client.session[SESSION_KEY])
        self.assertIn(reservation_key(v),self.client.session[SESSION_KEY])
        user=get_user_model().objects.create_user(username='claim-demo')
        self.client.force_login(user)
        self.client.post(reverse('core:customer_claim'))
        e.refresh_from_db();v.refresh_from_db()
        self.assertEqual(e.customer_id,user.pk)
        self.assertEqual(v.customer_id,user.pk)
