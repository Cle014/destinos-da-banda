import datetime
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accommodations.models import Accommodation, AccommodationReview, Booking, TripOrder, TripOrderItem
from apps.destinations.models import Category, Destination
from apps.guides.models import GuiaTuristico, AvaliacaoGuia


class P0JourneySecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.category = Category.objects.create(name='Natureza')
        self.dest = Destination.objects.create(
            category=self.category, name='Destino real', province='huambo',
            short_description='Resumo', description='Descrição', status='published',
            entry_fee_min_aoa=Decimal('2000.25'), is_demo=False, is_verified=True,
        )
        self.alt = Destination.objects.create(
            category=self.category, name='Alternativa real', province='huambo',
            short_description='Resumo', description='Descrição', status='published',
            entry_fee_min_aoa=3000, is_demo=False, is_verified=True,
        )
        self.today = timezone.localdate()
        self.data = {
            'guest_name': 'Titular Teste',
            'guest_email': 'titular@example.test',
            'guest_phone': '+244923000000',
            'province': 'huambo',
            'start_date': (self.today + datetime.timedelta(days=2)).isoformat(),
            'end_date': (self.today + datetime.timedelta(days=4)).isoformat(),
            'travelers': '2',
            'item_keys': [f'destination:{self.dest.pk}'],
            'payment_method': 'mcx_express',
        }

    def checkout(self, client=None, **changes):
        return (client or self.client).post(reverse('routes:plan_checkout'), {**self.data, **changes})

    def order(self):
        self.assertEqual(self.checkout().status_code, 302)
        return TripOrder.objects.get()

    def detail(self, order):
        return reverse('routes:order_detail', args=[order.reference_code])

    def endpoint(self, name, order, item):
        return reverse(f'routes:{name}', args=[order.reference_code, item.pk])

    def test_pending_payment_for_both_methods_and_forged_state_ignored(self):
        for method in ('mcx_express', 'referencia_mcx'):
            res = self.checkout(payment_method=method, payment_status='paid', payment_reference='fake',
                                total_aoa='1', status='completed')
            self.assertEqual(res.status_code, 302)
            order = TripOrder.objects.latest('id')
            self.assertEqual(order.payment_status, 'awaiting')
            self.assertFalse(order.payment_reference)
            self.assertFalse(order.payment_entity)
            self.assertEqual(order.status, 'pending')
            self.assertEqual(order.items.get().status, 'pending')
            self.assertEqual(order.total_aoa, Decimal('4000.50'))
        self.assertEqual(TripOrder.objects.count(), 2)

    def test_guest_session_only_and_no_cache_noindex_no_referrer(self):
        order = self.order()
        owner = self.client.get(self.detail(order))
        self.assertContains(owner, 'titular@example.test')
        self.assertIn('no-store', owner['Cache-Control'])
        self.assertIn('noindex', owner['X-Robots-Tag'])
        self.assertEqual(owner['Referrer-Policy'], 'no-referrer')
        self.assertNotContains(owner, 'Simular Falha')
        self.assertNotContains(owner, 'Marcar Viagem como')
        self.assertNotContains(owner, 'Partilhar no WhatsApp')
        stranger = Client().get(self.detail(order))
        self.assertEqual(stranger.status_code, 404)
        self.assertNotContains(stranger, 'titular@example.test', status_code=404)

    def test_account_binding_across_sessions(self):
        user = User.objects.create_user(username='titular', password='Password!123')
        self.client.force_login(user)
        order = self.order()
        self.assertEqual(order.customer_id, user.pk)
        second = Client()
        second.force_login(user)
        self.assertEqual(second.get(self.detail(order)).status_code, 200)
        second.force_login(User.objects.create_user(username='outro'))
        self.assertEqual(second.get(self.detail(order)).status_code, 404)

    def test_staff_needs_specific_permission_to_read(self):
        order = self.order()
        staff = User.objects.create_user(username='staff', is_staff=True)
        client = Client()
        client.force_login(staff)
        self.assertEqual(client.get(self.detail(order)).status_code, 404)
        staff.user_permissions.add(Permission.objects.get(codename='view_triporder'))
        client.force_login(staff)
        self.assertEqual(client.get(self.detail(order)).status_code, 200)
        item = order.items.get()
        self.assertEqual(client.post(self.endpoint('order_cancel_item', order, item)).status_code, 404)

    @override_settings(DEBUG=True)
    def test_simulation_disabled_even_for_owner_in_debug(self):
        order = self.order()
        item = order.items.get()
        res = self.client.post(self.endpoint('order_simulate_item', order, item), {'status': 'complete_all'})
        self.assertEqual(res.status_code, 404)
        item.refresh_from_db()
        self.assertEqual(item.status, 'pending')
        self.assertEqual(order.payment_status, 'awaiting')

    def test_cross_customer_mutations_are_denied(self):
        order = self.order()
        item = order.items.get()
        stranger = Client()
        for endpoint in ('order_cancel_item', 'order_replace_item', 'order_simulate_item'):
            self.assertEqual(stranger.post(self.endpoint(endpoint, order, item), {
                'replacement_id': self.alt.pk, 'status': 'completed',
            }).status_code, 404)
        item.refresh_from_db()
        self.assertEqual(item.status, 'pending')
        self.assertEqual(item.item_id, self.dest.pk)

    def test_cancel_pending_adjusts_estimate_only(self):
        order = self.order()
        item = order.items.get()
        self.assertEqual(self.client.post(self.endpoint('order_cancel_item', order, item)).status_code, 302)
        order.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(item.status, 'cancelled')
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(order.payment_status, 'awaiting')
        self.assertEqual(order.total_aoa, 0)

    def test_cannot_cancel_or_replace_confirmed_item(self):
        order = self.order()
        item = order.items.get()
        item.status = 'confirmed'
        item.save()
        order.recalculate_state()
        self.assertEqual(self.client.post(self.endpoint('order_cancel_item', order, item)).status_code, 409)
        self.assertEqual(self.client.post(self.endpoint('order_replace_item', order, item), {'replacement_id': self.alt.pk}).status_code, 409)
        item.refresh_from_db()
        self.assertEqual(item.status, 'confirmed')

    def test_replacement_requires_decline_and_remains_pending(self):
        order = self.order()
        item = order.items.get()
        item.status = 'declined'
        item.save()
        order.recalculate_state()
        self.assertEqual(self.client.post(self.endpoint('order_replace_item', order, item), {'replacement_id': self.alt.pk}).status_code, 302)
        order.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(item.item_id, self.alt.pk)
        self.assertEqual(item.status, 'pending')
        self.assertEqual(order.payment_status, 'awaiting')
        self.assertEqual(order.total_aoa, Decimal('6000'))

    def test_invalid_checkout_creates_no_order(self):
        invalids = [
            {'item_keys': []},
            {'item_keys': [f'destination:{self.dest.pk}'] * 2},
            {'start_date': (self.today - datetime.timedelta(days=1)).isoformat()},
            {'province': 'invalid'},
            {'payment_method': 'fake'},
            {'travelers': '100'},
            {'item_keys': ['destination:999999']},
        ]
        for data in invalids:
            with self.subTest(data=data):
                cache.clear()
                self.assertEqual(self.checkout(**data).status_code, 302)
                self.assertFalse(TripOrder.objects.exists())

    def test_demo_unpublished_or_wrong_province_not_accepted(self):
        for fields in ({'is_demo': True}, {'status': 'draft'}, {'province': 'luanda'}):
            with self.subTest(fields=fields):
                Destination.objects.filter(pk=self.dest.pk).update(
                    **{'is_demo': False, 'status': 'published', 'province': 'huambo', **fields}
                )
                self.checkout()
                self.assertFalse(TripOrder.objects.exists())

    def test_open_redirect_rejected(self):
        for endpoint in ('plan_add', 'plan_remove'):
            res = self.client.post(reverse(f'routes:{endpoint}'), {
                'item_type': 'destination', 'item_id': self.dest.pk, 'next': 'https://example.test/',
            })
            self.assertRedirects(res, reverse('routes:planner'), fetch_redirect_response=False)

    def test_fake_paid_status_rejected_at_database_level(self):
        order = self.order()
        with self.assertRaises(IntegrityError), transaction.atomic():
            TripOrder.objects.filter(pk=order.pk).update(payment_status='paid')

    @override_settings(BOOKING_MAX_PER_IP=2, BOOKING_RATE_LIMIT_SECONDS=60)
    def test_checkout_rate_limited(self):
        self.assertEqual(self.checkout().status_code, 302)
        self.assertEqual(self.checkout().status_code, 302)
        self.assertEqual(self.checkout().status_code, 429)
        self.assertEqual(TripOrder.objects.count(), 2)

    def test_reviews_require_completed_item_and_owner(self):
        guide = GuiaTuristico.objects.create(nome='Guia real', provincia='huambo', biografia='Bio',
                                              activo=True, is_demo=False, verificado=True)
        order = self.order()
        item = TripOrderItem.objects.create(order=order, item_type='guide', item_id=guide.pk,
                                           item_slug=guide.slug, title=guide.nome, status='pending')
        order.status = 'completed'
        order.save(update_fields=['status'])
        url = reverse('guides:avaliar', args=[guide.slug])
        data = {'booking_reference': order.reference_code, 'classificacao': 4}
        self.client.post(url, data)
        self.assertFalse(AvaliacaoGuia.objects.exists())
        item.status = 'completed'
        item.save()
        Client().post(url, data)
        self.assertFalse(AvaliacaoGuia.objects.exists())
        self.client.post(url, data)
        self.assertEqual(AvaliacaoGuia.objects.count(), 1)
        self.client.post(url, data)
        self.assertEqual(AvaliacaoGuia.objects.count(), 1)
        html = Client().get(reverse('guides:detail', args=[guide.slug]))
        self.assertNotContains(html, order.reference_code)
        self.assertNotContains(html, 'Titular Teste')

    def test_dashboard_unprivileged_staff_cannot_read_or_mutate(self):
        order = self.order()
        staff = User.objects.create_user(username='staff2', is_staff=True)
        client = Client()
        client.force_login(staff)
        response = client.get(reverse('dashboard:home'), {'tab': 'bookings'})
        self.assertNotContains(response, order.guest_email)
        self.assertEqual(client.post(reverse('dashboard:trip_order_update_status', args=[order.pk]), {'status': 'completed'}).status_code, 403)
        self.assertEqual(client.get(reverse('dashboard:record_edit', args=['trip_order', order.pk])).status_code, 403)

    def test_checkout_requires_csrf(self):
        csrf_client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.checkout(client=csrf_client).status_code, 403)
        self.assertFalse(TripOrder.objects.exists())

    def test_direct_accommodation_review_requires_owner(self):
        acc = Accommodation.objects.create(
            name='Hotel real', province='huambo', city='Huambo', description='Real',
            short_description='Resumo', price_per_night_aoa=20000, is_demo=False,
            max_guests=2, is_active=True,
        )
        booking_data = {k: self.data[k] for k in ('guest_name', 'guest_email', 'guest_phone')}
        booking_data.update(check_in=self.data['start_date'], check_out=self.data['end_date'], guests_count=2)
        res = self.client.post(reverse('accommodations:book', args=[acc.slug]), booking_data)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Pedido de Reserva Registado')
        booking = Booking.objects.get()
        booking.status = 'completed'
        booking.save(update_fields=['status'])
        url = reverse('accommodations:review', args=[acc.slug])
        data = {'booking_reference': booking.reference_code, 'rating': 4, 'comment': 'Boa estadia'}
        Client().post(url, data)
        self.assertFalse(AccommodationReview.objects.exists())
        self.client.post(url, data)
        self.assertEqual(AccommodationReview.objects.count(), 1)
        response = Client().get(reverse('accommodations:detail', args=[acc.slug]))
        self.assertNotContains(response, booking.reference_code)
        self.assertNotContains(response, 'Titular Teste')

    def test_demo_direct_visit_not_bookable(self):
        self.dest.is_demo = True
        self.dest.save(update_fields=['is_demo'])
        response = self.client.post(reverse('destinations:visit_book', args=[self.dest.slug]), {
            'visitor_name': 'Titular Teste', 'visitor_email': 'titular@example.test',
            'visitor_phone': '+244923000000', 'visit_date': self.data['start_date'],
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.dest.visit_bookings.exists())
