import datetime
import hashlib
import hmac
import json
import threading
import time
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from apps.destinations.models import Category, Destination, DestinationVisitBooking
from apps.events.models import Event, EventBooking
from apps.guides.models import GuiaTuristico
from .inventory import InventoryError
from .models import Accommodation, Booking, RoomType, TripOrder, TripOrderItem, PaymentIntent, PaymentEvent
from .payments import register_intent, PaymentConflict


class SetupInventory:
    def make_data(self):
        self.start = timezone.localdate() + datetime.timedelta(days=2)
        self.end = self.start + datetime.timedelta(days=2)
        self.acc = Accommodation.objects.create(name='Alojamento de teste', province='huambo', city='Huambo',
            description='Teste', short_description='Teste', total_units=1, max_guests=2, price_per_night_aoa=Decimal('2000.25'))
        self.dest = Destination.objects.create(category=Category.objects.create(name='P1'), name='Destino P1',
            province='huambo', status='published', max_visitors=2, entry_fee_min_aoa=Decimal('100.25'))
        self.event = Event.objects.create(title='Evento P1', province='huambo', start_date=self.start,
            end_date=self.end, max_participants=2, price_aoa=Decimal('50.25'), organizer_name='Demonstração')
        self.guide = GuiaTuristico.objects.create(nome='Guia P1', provincia='huambo', activo=True,
            preco_dia_aoa=Decimal('50.25'))
        self.contact = dict(guest_name='Viajante de teste', guest_email='demo@example.invalid', guest_phone='DEMO')
        cache.clear()

    def order(self, travelers=2):
        return TripOrder.objects.create(**self.contact, province='huambo', start_date=self.start,
                                        end_date=self.end, travelers_count=travelers)

    def item(self, order, kind, product):
        item = TripOrderItem.objects.create(order=order, item_type=kind, item_id=product.pk,
                                            title='Serviço', inventory_managed=True)
        order.recalculate_state()
        return item

    def booking(self, **changes):
        return Booking.objects.create(**{**self.contact, 'accommodation':self.acc, 'check_in':self.start,
                                         'check_out':self.end, 'guests_count':2, **changes})

    def visit(self, **changes):
        return DestinationVisitBooking.objects.create(**{'destination':self.dest, 'visitor_name':'Demo',
            'visitor_email':'demo@example.invalid','visitor_phone':'DEMO','visit_date':self.start,
            'participants_count':2,'status':'pending',**changes})

    def event_booking(self, **changes):
        return EventBooking.objects.create(**{'event':self.event, 'participant_name':'Demo',
            'participant_email':'demo@example.invalid','participant_phone':'DEMO','selected_date':self.start,
            'participants_count':2,'status':'pending',**changes})


class UnifiedInventoryTests(SetupInventory, TestCase):
    def setUp(self):
        self.make_data()
        self.addCleanup(cache.clear)

    def test_direct_stay_blocks_journey_and_cancel_releases(self):
        direct = self.booking()
        with self.assertRaises(InventoryError):
            self.item(self.order(), 'accommodation', self.acc)
        direct.status='cancelled'; direct.save(update_fields=['status'])
        item=self.item(self.order(), 'accommodation', self.acc)
        self.assertEqual(item.inventory_units, 1)
        self.assertEqual(item.subtotal_aoa, Decimal('4000.50'))
        with self.assertRaises(InventoryError):
            self.booking()
        item.status='cancelled';item.save(update_fields=['status'])
        self.booking()

    def test_room_type_specific_units_and_exact_price(self):
        room = RoomType.objects.create(accommodation=self.acc, name='Duplo', total_units=2,
            capacity_guests=2, price_per_night_aoa=Decimal('1000.15'))
        item=self.item(self.order(travelers=3),'accommodation',self.acc)
        self.assertEqual(item.inventory_room_type_id, room.pk)
        self.assertEqual(item.inventory_units,2)
        self.assertEqual(item.subtotal_aoa,Decimal('4000.60'))
        with self.assertRaises(InventoryError):
            self.booking(room_type=room)
        with self.assertRaises(InventoryError):
            self.booking()  # unallocated hotel type

    def test_non_overlapping_stays_and_guest_capacity(self):
        self.booking()
        self.booking(check_in=self.end,check_out=self.end+datetime.timedelta(days=1))
        with self.assertRaises(InventoryError):
            self.booking(guests_count=3,check_in=self.end+datetime.timedelta(days=1),
                         check_out=self.end+datetime.timedelta(days=2))

    def test_visit_inventory_shared_and_reactivation_rechecked(self):
        visit=self.visit(status='cancelled')
        item=self.item(self.order(),'destination',self.dest)
        self.assertEqual(self.dest.get_available_visit_spots(self.start),0)
        with self.assertRaises(InventoryError):
            self.visit()
        visit.status='confirmed'
        with self.assertRaises(InventoryError):
            visit.save(update_fields=['status'])
        item.status='declined';item.save(update_fields=['status'])
        visit.save(update_fields=['status'])

    def test_event_capacity_shared_and_date_checked(self):
        with self.assertRaises(InventoryError):
            self.event_booking(selected_date=self.end+datetime.timedelta(days=1))
        direct=self.event_booking()
        with self.assertRaises(InventoryError):
            self.item(self.order(),'event',self.event)
        direct.status='cancelled';direct.save(update_fields=['status'])
        self.item(self.order(),'event',self.event)
        self.assertEqual(self.event.available_spots,0)
        with self.assertRaises(InventoryError):
            self.event_booking()

    def test_exclusive_guide_and_legacy_fails_closed(self):
        order=self.order(); item=self.item(order,'guide',self.guide)
        with self.assertRaises(InventoryError):
            self.item(self.order(),'guide',self.guide)
        item.status='cancelled';item.save(update_fields=['status'])
        TripOrderItem.objects.create(order=self.order(),item_type='guide',item_id=self.guide.pk,title='Legado')
        with self.assertRaises(InventoryError):
            self.item(self.order(),'guide',self.guide)

    def test_journey_checkout_rolls_back_all_items_when_one_unavailable(self):
        self.visit()
        response=self.client.post(reverse('routes:plan_checkout'),{
            'guest_name':'Demo','guest_email':'demo@example.invalid','guest_phone':'+244000000000',
            'start_date':self.start.isoformat(),'end_date':self.end.isoformat(),'province':'huambo',
            'travelers':'2','payment_method':'mcx_express',
            'item_keys':[f'accommodation:{self.acc.pk}', f'destination:{self.dest.pk}'],
        })
        self.assertEqual(response.status_code,302)
        self.assertEqual(TripOrder.objects.count(),0)
        self.assertEqual(self.acc.get_available_units_for_period(self.start,self.end),1)

    def test_operator_permission_and_managed_item_transition(self):
        order=self.order();item=self.item(order,'destination',self.dest)
        staff=User.objects.create_user(username='op',is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename='change_triporder'))
        self.client.force_login(staff)
        url=reverse('dashboard:trip_order_item_status',args=[order.pk,item.pk])
        self.assertEqual(self.client.post(url,{'status':'confirmed'}).status_code,403)
        staff.user_permissions.add(Permission.objects.get(codename='change_triporderitem'))
        self.client.force_login(staff)
        self.assertEqual(self.client.post(url,{'status':'confirmed'}).status_code,302)
        order.refresh_from_db(); self.assertEqual(order.status,'confirmed')
        self.client.post(url,{'status':'completed'})
        item.refresh_from_db();self.assertEqual(item.status,'confirmed')


@override_settings(PAYMENT_ADAPTER_ENABLED=True, PAYMENT_ADAPTER_PROVIDER='test-adapter',
                   PAYMENT_ADAPTER_SECRET='not-a-real-secret-this-is-only-a-test-value')
class SettlementTests(SetupInventory, TestCase):
    def setUp(self):
        self.make_data()
        self.order_obj=self.order()
        item=self.item(self.order_obj,'destination',self.dest)
        item.status='confirmed';item.save(update_fields=['status'])
        self.order_obj.recalculate_state()
        self.intent=register_intent(order_id=self.order_obj.pk,provider='test-adapter',external_id='demo-intent',
                                    amount=self.order_obj.total_aoa)
        self.url=reverse('accommodations:payment_webhook')
        self.payload={'event_id':'evt-1','external_id':'demo-intent','kind':'captured',
                      'amount':'200.50','currency':'AOA'}

    def send(self, payload=None, ts=None, signature=None):
        raw=json.dumps(payload or self.payload).encode()
        ts=str(int(time.time()) if ts is None else ts)
        sig=hmac.new(b'not-a-real-secret-this-is-only-a-test-value', ts.encode()+b'.'+raw, hashlib.sha256).hexdigest()
        return self.client.post(self.url,raw,content_type='application/json',
            HTTP_X_PAYMENT_TIMESTAMP=ts, HTTP_X_PAYMENT_SIGNATURE=sig if signature is None else signature)

    @override_settings(PAYMENT_ADAPTER_ENABLED=False)
    def test_disabled_route_not_found(self):
        self.assertEqual(self.send().status_code,404)
        self.assertEqual(PaymentEvent.objects.count(),0)

    def test_invalid_and_stale_signature(self):
        self.assertEqual(self.send(signature='0'*64).status_code,401)
        self.assertEqual(self.send(ts=int(time.time())-301).status_code,401)
        self.assertEqual(PaymentEvent.objects.count(),0)

    def test_mismatch_and_unknown_intent_no_state_change(self):
        self.assertEqual(self.send({**self.payload,'amount':'0.01'}).status_code,409)
        self.assertEqual(self.send({**self.payload,'currency':'USD'}).status_code,400)
        self.assertEqual(self.send({**self.payload,'external_id':'unknown'}).status_code,409)
        self.intent.refresh_from_db();self.assertEqual(self.intent.state,'pending')

    def test_idempotent_capture_and_refund_never_sets_public_paid(self):
        self.assertEqual(self.send().json()['status'],'recorded')
        self.assertEqual(self.send().json()['status'],'duplicate')
        self.assertEqual(PaymentEvent.objects.count(),1)
        self.assertEqual(self.send({**self.payload,'kind':'refunded'}).status_code,409)
        refund={**self.payload,'event_id':'evt-2','kind':'refunded'}
        self.assertEqual(self.send(refund).json()['status'],'recorded')
        self.assertEqual(self.send(refund).json()['status'],'duplicate')
        self.intent.refresh_from_db(); self.assertEqual(self.intent.state,'refunded')
        self.order_obj.refresh_from_db();self.assertEqual(self.order_obj.payment_status,'awaiting')

    def test_refund_before_capture_and_second_capture_rejected(self):
        self.assertEqual(self.send({**self.payload,'kind':'refunded'}).status_code,409)
        self.assertEqual(self.send().status_code,200)
        self.assertEqual(self.send({**self.payload,'event_id':'evt-2'}).status_code,409)

    def test_duplicate_json_keys_and_float_rejected(self):
        raw=b'{"event_id":"one","event_id":"two"}'
        ts=str(int(time.time()))
        sig=hmac.new(b'not-a-real-secret-this-is-only-a-test-value',ts.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        response=self.client.post(self.url,raw,content_type='application/json',HTTP_X_PAYMENT_TIMESTAMP=ts,HTTP_X_PAYMENT_SIGNATURE=sig)
        self.assertEqual(response.status_code,400)
        self.assertEqual(self.send({**self.payload,'amount':200.5}).status_code,400)

    def test_registration_requires_all_confirmed_managed_exact_amount(self):
        with self.assertRaises(PaymentConflict):
            register_intent(order_id=self.order().pk,provider='test-adapter',external_id='new',amount=Decimal('1.00'))
        self.assertEqual(register_intent(order_id=self.order_obj.pk,provider='test-adapter',
            external_id='demo-intent',amount=self.order_obj.total_aoa).pk,self.intent.pk)


class PostgreSQLConcurrencyTests(SetupInventory, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_two_threads_cannot_sell_last_unit(self):
        self.make_data()
        barrier=threading.Barrier(2)
        results=[]
        def reserve():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                self.booking()
                results.append('reserved')
            except InventoryError:
                results.append('unavailable')
            finally:
                close_old_connections()
        threads=[threading.Thread(target=reserve) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join(15)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertCountEqual(results,['reserved','unavailable'])
        self.assertEqual(Booking.objects.count(),1)
